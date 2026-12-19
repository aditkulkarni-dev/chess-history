"""SQLite is authoritative. PGN files are reproducible snapshots."""

import fcntl
import hashlib
import io
import json
import os
import sqlite3
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

import chess.pgn

SITES = ("chesscom", "lichess")


def parse(raw):
    stream = io.StringIO(raw)
    game = chess.pgn.read_game(stream)
    if game is None or game.errors or chess.pgn.read_game(stream) is not None:
        raise ValueError("Expected one parseable PGN game")
    if game.headers["Result"] not in {"1-0", "0-1", "1/2-1/2"}:
        raise ValueError("Missing completed PGN result")
    board = game.board()
    if type(board) is not chess.Board or board.chess960 or not board.is_valid():
        raise ValueError("Invalid or non-standard starting position")
    return game


@contextmanager
def writer_lock(directory):
    with (directory / "writer.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(
                "Another command is writing this database. Use stats to monitor it."
            ) from exc
        yield


def connect(directory):
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "games.sqlite3", timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS archives (url TEXT PRIMARY KEY, etag TEXT);
        CREATE TABLE IF NOT EXISTS games (
            id INTEGER PRIMARY KEY, site TEXT NOT NULL, remote_id TEXT NOT NULL,
            played_ms INTEGER NOT NULL, raw TEXT NOT NULL, metadata TEXT NOT NULL,
            digest TEXT NOT NULL, plies INTEGER NOT NULL, UNIQUE(site, remote_id)
        );
        CREATE INDEX IF NOT EXISTS chronological ON games(played_ms,site,remote_id);
        CREATE TABLE IF NOT EXISTS revisions (
            game_id INTEGER REFERENCES games, digest TEXT, raw TEXT NOT NULL, metadata TEXT NOT NULL,
            saved_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(game_id,digest)
        );
        CREATE TABLE IF NOT EXISTS analyses (
            game_id INTEGER PRIMARY KEY REFERENCES games, digest TEXT NOT NULL,
            source TEXT NOT NULL, engine TEXT NOT NULL, settings TEXT NOT NULL,
            annotated TEXT NOT NULL, finished_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
    """)
    return db


def setting(db, name, default=None):
    row = db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
    return json.loads(row[0]) if row else default


def save_setting(db, name, value):
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (name, json.dumps(value)))


def ingest(db, site, remote_id, played_ms, record):
    raw = record["pgn"]
    metadata = json.dumps(
        {k: v for k, v in record.items() if k != "pgn"},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    # Server PVs and judgments arrive separately from the Lichess PGN.
    h = hashlib.sha256(raw.encode())
    h.update(json.dumps(record.get("analysis"), sort_keys=True).encode())
    digest = h.hexdigest()
    old = db.execute(
        "SELECT id,digest FROM games WHERE site=? AND remote_id=?", (site, remote_id)
    ).fetchone()
    if old and old["digest"] == digest:
        with db:
            db.execute(
                "UPDATE games SET metadata=?,played_ms=? WHERE id=? AND metadata!=?",
                (metadata, played_ms, old["id"], metadata),
            )
        return False
    game = parse(raw)
    plies = sum(1 for _ in game.mainline_moves())
    with db:
        if old:
            db.execute(
                """INSERT OR IGNORE INTO revisions(game_id,digest,raw,metadata)
                          SELECT id,digest,raw,metadata FROM games WHERE id=?""",
                (old["id"],),
            )
            db.execute("DELETE FROM analyses WHERE game_id=?", (old["id"],))
        db.execute(
            """INSERT INTO games(site,remote_id,played_ms,raw,metadata,digest,plies)
                      VALUES (?,?,?,?,?,?,?) ON CONFLICT(site,remote_id) DO UPDATE SET
                      played_ms=excluded.played_ms,raw=excluded.raw,metadata=excluded.metadata,
                      digest=excluded.digest,plies=excluded.plies""",
            (site, remote_id, played_ms, raw, metadata, digest, plies),
        )
    return True


@contextmanager
def atomic_file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", dir=path.parent, delete=False, encoding="utf-8", newline=""
    ) as stream:
        tmp = Path(stream.name)
        try:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def export(db, directory):
    for group, query in [
        ("raw", "SELECT site, raw FROM games"),
        (
            "annotated",
            "SELECT site, annotated FROM games JOIN analyses ON game_id=id AND analyses.digest=games.digest",
        ),
    ]:
        with ExitStack() as stack:
            files = {
                name: stack.enter_context(atomic_file(directory / group / (name + ".pgn")))
                for name in (*SITES, "combined")
            }
            for site, pgn in db.execute(query + " ORDER BY played_ms,site,remote_id"):
                separator = "\n\n" if not pgn.endswith("\n") else ("" if pgn.endswith("\n\n") else "\n")
                for stream in (files[site], files["combined"]):
                    stream.write(pgn)
                    stream.write(separator)
