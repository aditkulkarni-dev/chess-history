"""One persistent UCI subprocess per worker. Only the coordinator writes SQLite."""

import json
import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, CancelledError, ThreadPoolExecutor, wait
from dataclasses import asdict

import chess.engine

from .annotate import annotate

LOG = logging.getLogger(__name__)


def jobs(db, site=None, limit=None, force=False, reanalyze_lichess=False):
    rows = db.execute(
        """
        SELECT id,plies FROM games g LEFT JOIN analyses a ON a.game_id=g.id AND a.digest=g.digest
        WHERE (? IS NULL OR site=?) AND
              (? OR a.game_id IS NULL OR (? AND a.source='lichess'))
        ORDER BY played_ms DESC,site,remote_id LIMIT ?
    """,
        (site, site, force, reanalyze_lichess, limit or -1),
    )
    return [(r["id"], r["plies"] + 1) for r in rows]


class Engines:
    def __init__(self, cfg):
        self.path = cfg.executable()
        self.cfg = cfg
        self.local = threading.local()
        self.engines = []
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def get(self):
        if self.stop.is_set():
            raise CancelledError()
        if getattr(self.local, "engine", None) is None:
            engine = chess.engine.SimpleEngine.popen_uci(self.path, timeout=60, setpgrp=True)
            with self.lock:
                if self.stop.is_set():
                    engine.close()
                    raise CancelledError()
                self.engines.append(engine)
            engine.configure({"Threads": self.cfg.threads, "Hash": self.cfg.hash_mb})
            self.local.engine = engine
        return self.local.engine

    def run(self, row, local_only, tick):
        furthest = 0

        def advance():
            nonlocal processed, furthest
            processed += 1
            if processed > furthest:
                tick()
                furthest = processed

        for attempt in range(2):
            processed = 0
            try:
                return annotate(row, self.get(), self.cfg, local_only, self.stop, advance)
            except chess.engine.EngineTerminatedError:
                if self.stop.is_set() or attempt:
                    raise
                LOG.warning("Stockfish exited during game %s; retrying once", row["remote_id"])
                self.local.engine = None

    def close(self, abort=False):
        self.stop.set()
        with self.lock:
            for engine in self.engines:
                try:
                    if not abort:
                        engine.quit()
                except chess.engine.EngineError:
                    pass
                finally:
                    engine.close()


def duration(seconds):
    return (
        time.strftime("%H:%M:%S", time.gmtime(seconds))
        if seconds < 86400
        else f"{seconds / 86400:.1f}d"
    )


def run(db, selected, cfg, local_only=False, benchmark=False):
    if not selected:
        print("No eligible games.")
        return 0.0
    cfg.validate()
    total = sum(n for _, n in selected)
    completed = failed = positions = 0
    started = last_report = time.monotonic()
    counter_lock = threading.Lock()
    engines = Engines(cfg)
    iterator = iter(selected)
    pending = {}
    pool = ThreadPoolExecutor(max_workers=min(cfg.workers, len(selected)))

    def tick():
        nonlocal positions
        with counter_lock:
            positions += 1

    def submit():
        job = next(iterator, None)
        if job:
            row = db.execute("SELECT * FROM games WHERE id=?", (job[0],)).fetchone()
            pending[pool.submit(engines.run, dict(row), local_only, tick)] = (
                row["id"],
                row["digest"],
                row["remote_id"],
            )

    def report():
        elapsed = max(time.monotonic() - started, 0.001)
        speed = positions / elapsed
        eta = duration(max(0, total - positions) / speed) if speed else "pending"
        print(
            f"{completed}/{len(selected)} games | {positions}/{total} positions | "
            f"{speed:.1f} pos/s | elapsed {duration(elapsed)} | ETA {eta} | errors {failed}",
            flush=True,
        )

    print(
        f"{'Benchmarking' if benchmark else 'Analyzing'} {len(selected)} games, {total} positions, "
        f"{min(cfg.workers, len(selected))} worker(s)",
        flush=True,
    )
    try:
        for _ in range(min(cfg.workers, len(selected))):
            submit()
        while pending:
            done, _ = wait(pending, timeout=2, return_when=FIRST_COMPLETED)
            for future in done:
                game_id, digest, remote_id = pending.pop(future)
                try:
                    source, engine_name, pgn = future.result()
                except Exception:
                    failed += 1
                    LOG.exception("Analysis failed for game %s; it can be retried", remote_id)
                else:
                    if not benchmark:
                        with db:
                            db.execute(
                                """INSERT OR REPLACE INTO analyses
                                (game_id,digest,source,engine,settings,annotated) VALUES (?,?,?,?,?,?)""",
                                (game_id, digest, source, engine_name, json.dumps(asdict(cfg)), pgn),
                            )
                    completed += 1
                submit()
            if time.monotonic() - last_report >= 3:
                report()
                last_report = time.monotonic()
    except BaseException:
        engines.close(abort=True)
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        if not engines.stop.is_set():
            engines.close()
    report()
    if failed:
        raise ValueError(f"{failed} game(s) failed. See the log and rerun analysis.")
    return total / max(0.001, time.monotonic() - started)
