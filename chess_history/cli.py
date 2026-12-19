import argparse
import json
import logging
import re
import signal
import sqlite3
import sys
from contextlib import closing, nullcontext
from dataclasses import asdict, replace
from logging.handlers import RotatingFileHandler
from pathlib import Path

import chess.engine

from . import download, runner, storage
from .config import Config, resources

LOG = logging.getLogger(__name__)


def positive(value):
    n = int(value)
    if n <= 0:
        raise argparse.ArgumentTypeError("Use a positive integer")
    return n


def command_line():
    parser = argparse.ArgumentParser(description="Archive and analyze completed chess games locally.")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data"),
        help="database and export directory (default: ./data)",
    )
    subs = parser.add_subparsers(dest="command", required=True)
    for name, help_text in {
        "download": "Fetch new games and export PGNs",
        "update": "Incrementally download newly completed games",
        "analyze": "Analyze eligible downloaded games",
        "run": "Download, then analyze and export",
        "stats": "Show durable progress and statistics",
        "export": "Rebuild the six PGN files from SQLite",
        "config": "Inspect or save account and engine settings",
        "benchmark": "Time local searches on a small sample",
    }.items():
        sub = subs.add_parser(name, help=help_text, aliases=["progress"] if name == "stats" else [])
        if name in {"download", "update", "run", "analyze", "benchmark"}:
            sub.add_argument("--platform", choices=storage.SITES, help="restrict to one platform")
        if name in {"download", "update", "run", "config"}:
            for site in storage.SITES:
                sub.add_argument(
                    "--" + site, metavar="USERNAME", help="remember this account in this database"
                )
        if name in {"download", "update", "run"}:
            sub.add_argument(
                "--refresh", action="store_true", help="check full game payloads for source corrections"
            )
            sub.add_argument(
                "--download-limit", type=positive, help="inspect up to N recent eligible games per site"
            )
        if name in {"analyze", "run"}:
            sub.add_argument("--limit", type=positive, help="analyze at most N eligible games in total")
            sub.add_argument("--force", action="store_true", help="rebuild selected completed analyses")
            sub.add_argument(
                "--reanalyze-lichess",
                action="store_true",
                help="replace Lichess server scores with local searches",
            )
        if name in {"config", "analyze", "run", "benchmark"}:
            for opt, kind, desc in [
                ("workers", positive, "parallel games"),
                ("threads", positive, "threads per engine"),
                ("hash-mb", positive, "hash MiB per engine"),
                ("depth", int, "search depth (0 disables)"),
                ("seconds", float, "seconds per position (0 disables)"),
                ("engine", str, "Stockfish executable"),
            ]:
                sub.add_argument("--" + opt, type=kind, help=desc)
        if name == "benchmark":
            sub.add_argument("--games", type=positive, default=4, help="sample size (default 4)")
            sub.add_argument(
                "--candidates", type=positive, nargs="+", help="worker counts to test (default 1, 2, 4)"
            )
    return parser


def configure_accounts(db, args):
    for site in storage.SITES:
        user = getattr(args, site, None)
        if not user:
            continue
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", user):
            raise ValueError(f"Invalid {site} username")
        existing = storage.setting(db, site)
        if (
            existing
            and existing.lower() != user.lower()
            and db.execute("SELECT 1 FROM games WHERE site=? LIMIT 1", (site,)).fetchone()
        ):
            raise ValueError(
                f"This database contains {existing}'s {site} games. Use --data-dir for a different account."
            )
        storage.save_setting(db, site, user)


def stats(db):
    print("Platform   Account                   Raw   Local  Lichess   Pending")
    for site in storage.SITES:
        count, local, server = db.execute(
            """
            SELECT count(*), coalesce(sum(a.source='local'),0), coalesce(sum(a.source='lichess'),0)
            FROM games g LEFT JOIN analyses a ON g.id=a.game_id AND g.digest=a.digest WHERE site=?
        """,
            (site,),
        ).fetchone()
        print(
            f"{site:10} {storage.setting(db, site, '-'):<20} {count:5} {local:7} {server:8} {count - local - server:9}"
        )
    for row in db.execute("SELECT engine, source, count(*) FROM analyses GROUP BY engine,source"):
        print(f"{row[0]} ({row[1]}): {row[2]} games")


def execute(db, args):
    directory = args.data_dir
    cmd = args.command
    if cmd in {"stats", "progress"}:
        return stats(db)
    if cmd == "export":
        return storage.export(db, directory)
    configure_accounts(db, args)
    cfg = Config(**storage.setting(db, "engine_config", {}))
    overrides = {k: getattr(args, k) for k in asdict(cfg) if getattr(args, k, None) is not None}
    cfg = replace(cfg, **overrides)
    if cmd == "config":
        if overrides:
            cfg.validate()
            if "engine" in overrides:
                cfg = replace(cfg, engine=cfg.executable())
        print(json.dumps(asdict(cfg), indent=2))
        print("Accounts:", ", ".join(f"{s}={storage.setting(db, s, 'unset')}" for s in storage.SITES))
        cpu, ram = resources()
        print(f"{cpu} logical CPUs available, {ram} MiB available RAM")
        path = cfg.executable()
        with chess.engine.SimpleEngine.popen_uci(path) as engine:
            print(f"{engine.id['name']} at {path}")
        if overrides:
            storage.save_setting(db, "engine_config", asdict(cfg))
        return
    if cmd == "benchmark":
        sample = runner.jobs(db, args.platform, args.games, force=True)
        if not sample:
            raise ValueError("Download a sample before benchmarking")
        candidates = args.candidates or ([cfg.workers] if args.workers else [1, 2, 4])
        scores = []
        for workers in dict.fromkeys(min(w, len(sample)) for w in candidates):
            trial = replace(cfg, workers=workers)
            try:
                trial.validate()
            except ValueError as exc:
                print(f"Skipping {workers} workers: {exc}")
                continue
            speed = runner.run(db, sample, trial, local_only=True, benchmark=True)
            scores.append((speed, workers))
        if not scores:
            raise ValueError("No valid benchmark settings")
        for speed, workers in scores:
            print(f"{workers} worker(s): {speed:.2f} positions/s")
        print(
            f"Fastest on this sample: {max(scores)[1]} worker(s), "
            f"{cfg.threads} thread(s), {cfg.hash_mb} MiB hash, depth {cfg.depth}, {cfg.seconds}s cap."
        )
        return
    try:
        if cmd in {"download", "update", "run"}:
            sites = (
                [args.platform]
                if args.platform
                else [s for s in storage.SITES if storage.setting(db, s)]
            )
            if not sites:
                raise ValueError("Provide --chesscom USERNAME and/or --lichess USERNAME")
            errors = []
            for site in sites:
                user = storage.setting(db, site)
                if not user:
                    raise ValueError(f"Supply --{site} USERNAME")
                try:
                    changed = getattr(download, site)(db, user, args.download_limit, args.refresh)
                    print(f"{site}: {changed} new or changed games", flush=True)
                except (OSError, ValueError, KeyError) as exc:
                    LOG.exception("Download failed for %s", site)
                    errors.append(f"{site}: {exc}")
            if errors:
                raise ValueError("Download incomplete: " + " | ".join(errors))
        if cmd in {"analyze", "run"}:
            selected = runner.jobs(db, args.platform, args.limit, args.force, args.reanalyze_lichess)
            runner.run(db, selected, cfg, args.reanalyze_lichess)
    finally:
        storage.export(db, directory)


def main(argv=None):
    args = command_line().parse_args(argv)
    directory = args.data_dir.resolve()
    args.data_dir = directory
    directory.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            RotatingFileHandler(directory / "chess-history.log", maxBytes=2_000_000, backupCount=2),
        ],
    )

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    try:
        lock = (
            nullcontext() if args.command in {"stats", "progress"} else storage.writer_lock(directory)
        )
        with lock, closing(storage.connect(directory)) as db:
            execute(db, args)
    except KeyboardInterrupt:
        print("Interrupted. Completed games are saved in SQLite.", file=sys.stderr)
        return 130
    except (OSError, ValueError, sqlite3.Error, chess.engine.EngineError, TimeoutError) as exc:
        LOG.error("%s", exc)
        return 1
    return 0
