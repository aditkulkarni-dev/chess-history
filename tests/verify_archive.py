"""Read every exported game and compare it with the SQLite archive. Run after export."""

import argparse
import itertools
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import chess.pgn

from chess_history.storage import SITES, parse


def verify(directory, require_complete=False):
    uri = (directory / "games.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("SQLite integrity check failed")
        if (
            require_complete
            and db.execute("""
            SELECT 1 FROM games g WHERE NOT EXISTS
            (SELECT 1 FROM analyses a WHERE a.game_id=g.id AND a.digest=g.digest) LIMIT 1
        """).fetchone()
        ):
            raise ValueError("Some games are pending analysis")
        for group, site in itertools.product(("raw", "annotated"), (*SITES, "combined")):
            path = directory / group / (site + ".pgn")
            sql = "SELECT remote_id,raw FROM games"
            if group == "annotated":
                sql += " JOIN analyses ON game_id=id AND games.digest=analyses.digest"
            sql += " WHERE (?='combined' OR site=?) ORDER BY played_ms,site,remote_id"
            with path.open(encoding="utf-8", newline="") as stream:
                count = 0
                for remote_id, raw in db.execute(sql, (site, site)):
                    start = stream.tell()
                    actual = chess.pgn.read_game(stream)
                    if actual is None or actual.errors:
                        raise ValueError(f"{path}: missing or malformed game {remote_id}")
                    if group == "raw":
                        # Compare the exact original characters, including CRLF and trailing blanks.
                        stream.seek(start)
                        if stream.read(len(raw)) != raw:
                            raise ValueError(f"{path}: original PGN changed for {remote_id}")
                        while True:
                            boundary = stream.tell()
                            if stream.readline().strip() or stream.tell() == boundary:
                                stream.seek(boundary)
                                break
                    else:
                        expected = parse(raw)
                        check_annotations(expected, actual, remote_id)
                    count += 1
                if chess.pgn.read_game(stream) is not None:
                    raise ValueError(f"{path}: unexpected extra game")
                print(f"{path}: {count} games verified")


def check_annotations(raw, annotated, game_id):
    for tag, value in raw.headers.items():
        if (
            tag not in {"Annotator", "WhiteAccuracy", "BlackAccuracy"}
            and annotated.headers.get(tag) != value
        ):
            raise ValueError(f"{game_id}: changed {tag} header")
    if list(raw.mainline_moves()) != list(annotated.mainline_moves()):
        raise ValueError(f"{game_id}: main line changed")
    if annotated.eval() is None:
        raise ValueError(f"{game_id}: missing root evaluation")
    players = set()
    for original, node in zip(raw.mainline(), annotated.mainline()):
        if original.clock() != node.clock() or node.eval() is None:
            raise ValueError(f"{game_id}, ply {node.ply()}: missing evaluation or changed clock")
        score = re.search(r"\[%accuracy ([\d.]+)\]", node.comment)
        if not score or not 0 <= float(score[1]) <= 100:
            raise ValueError(f"{game_id}, ply {node.ply()}: invalid move accuracy")
        players.add("BlackAccuracy" if node.turn() else "WhiteAccuracy")
    if any(not 0 <= float(annotated.headers[key]) <= 100 for key in players):
        raise ValueError(f"{game_id}: invalid game accuracy")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?", default=Path("data"))
    parser.add_argument("--require-complete", action="store_true")
    args = parser.parse_args()
    verify(args.directory, args.require_complete)
