import io
import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from typing import ClassVar
from unittest.mock import Mock, patch

import chess
import chess.pgn
from chess.engine import Cp, Mate, MateGiven, PovScore

from chess_history import download, metrics, runner, storage
from chess_history.annotate import annotate
from chess_history.config import Config

RAW = (
    '[Event "Sample"]\n[Site "https://example.invalid/42"]\n[Result "0-1"]\n'
    '[WhiteElo "1350"]\n\n1. f3 {original [%clk 0:04:55.2]} e5 2. g4 Qh4# 0-1\n'
)


class FixedEngine:
    id: ClassVar = {"name": "test engine"}

    def analyse(self, board, limit, **kwargs):
        # After f3, White is down 400 cp. Recommend e4 at the starting position.
        if not board.move_stack:
            line = [chess.Move.from_uci("e2e4"), chess.Move.from_uci("c7c5")]
        else:
            line = [next(iter(board.legal_moves))]
        return {
            "score": PovScore(Cp(0 if not board.move_stack else -400), chess.WHITE),
            "pv": line,
            "depth": 10,
        }


def annotate_raw(raw=RAW, engine=None, site="chesscom", metadata=None, local=False):
    row = {"raw": raw, "site": site, "metadata": json.dumps(metadata or {})}
    return annotate(row, engine or FixedEngine(), Config(), local, threading.Event(), lambda: None)


class AnalysisTests(unittest.TestCase):
    def test_annotations_and_variation_import(self):
        source, _, annotated = annotate_raw()
        self.assertEqual(source, "local")
        g = storage.parse(annotated)
        raw = storage.parse(RAW)
        self.assertEqual(list(g.mainline_moves()), list(raw.mainline_moves()))
        self.assertEqual(g.headers["WhiteElo"], "1350")
        self.assertIn("original", g[0].comment)
        self.assertEqual(g[0].clock(), 295.2)
        self.assertIn(chess.pgn.NAG_BLUNDER, g[0].nags)
        self.assertEqual(g[1].san(), "e4")
        self.assertEqual(g[1][0].san(), "c5")
        self.assertEqual(g[0].eval().white(), Cp(-400))
        self.assertEqual(g.end().eval().white(), Mate(0))
        self.assertIsNotNone(g.eval())
        self.assertTrue(all("[%accuracy " in node.comment for node in g.mainline()))
        self.assertLess(float(g.headers["WhiteAccuracy"]), float(g.headers["BlackAccuracy"]))

    def test_white_checkmates(self):
        raw = '[Result "1-0"]\n\n1. e4 e5 2. Qh5 Nc6 3. Bc4 Nf6 4. Qxf7# 1-0\n'
        game = storage.parse(annotate_raw(raw)[2])
        self.assertIn("[%eval #0]", game.end().comment)
        self.assertEqual(game.end().eval().white(), MateGiven)

    def test_black_to_move_and_stalemate(self):
        raw = (
            '[SetUp "1"]\n[FEN "8/8/8/8/8/1q6/2k5/K7 b - - 0 27"]\n'
            '[Result "1/2-1/2"]\n\n27... Qc4 1/2-1/2'
        )
        board = storage.parse(raw).board()
        board.push_san("Qc4")
        self.assertTrue(board.is_stalemate())
        engine = Mock(id={"name": "test"})
        engine.analyse.return_value = {"score": PovScore(Mate(2), chess.BLACK), "pv": [], "depth": 5}
        game = storage.parse(annotate_raw(raw, engine)[2])
        self.assertIn("BlackAccuracy", game.headers)
        self.assertNotIn("WhiteAccuracy", game.headers)
        self.assertEqual(game.end().eval().white(), Cp(0))

    def test_thresholds_and_forced_mate_transitions(self):
        j = metrics.judgment
        self.assertIsNone(j(Cp(0), Cp(-45)))
        self.assertEqual(j(Cp(0), Cp(-60)), 6)
        self.assertEqual(j(Cp(0), Cp(-120)), 2)
        self.assertEqual(j(Cp(0), Cp(-180)), 4)
        self.assertEqual(j(Cp(-1000), Mate(-3)), 6)
        self.assertEqual(j(Cp(-701), Mate(-3)), 2)
        self.assertEqual(j(Mate(2), Cp(700)), 4)
        self.assertEqual(j(Mate(2), Cp(1000)), 6)
        self.assertIsNone(j(Mate(3), Mate(8)))
        self.assertEqual(metrics.win_percent(MateGiven), metrics.win_percent(Cp(1000)))
        self.assertEqual(metrics.win_percent(Mate(0)), metrics.win_percent(Cp(-1000)))
        self.assertAlmostEqual(metrics.move_accuracy(60, 50), 64.585, delta=0.03)
        self.assertEqual(metrics.move_accuracy(50, 60), 100)
        self.assertEqual(metrics.game_accuracies([50] * 41, True), {True: 100, False: 100})

    def test_weighted_and_harmonic_game_accuracy(self):
        # A decisive last move has a large volatility weight, despite twenty quiet plies.
        scores = [Cp(15)] * 21 + [Cp(-900)]
        actual = metrics.game_accuracies([metrics.win_percent(s) for s in scores], chess.WHITE)
        self.assertAlmostEqual(actual[chess.WHITE], 50, delta=5)
        self.assertEqual(actual[chess.BLACK], 100)

    def test_resource_guard(self):
        with patch("chess_history.config.resources", return_value=(4, 4096)):
            with self.assertRaisesRegex(ValueError, "logical CPUs"):
                Config(workers=3, threads=2).validate()
            with self.assertRaisesRegex(ValueError, "RAM"):
                Config(workers=2, hash_mb=1536).validate()
            Config(workers=2, threads=2, hash_mb=128).validate()

    def test_server_reuse_and_override(self):
        game = storage.parse(RAW)
        for n in game.mainline():
            n.set_eval(PovScore(Cp(15), chess.WHITE))
        records = [{"best": "e2e4", "variation": "e4 c5", "judgment": {"name": "Blunder"}}, {}, {}, {}]
        args = {"raw": str(game), "site": "lichess", "metadata": {"analysis": records}}
        engine = Mock(wraps=FixedEngine(), id=FixedEngine.id)
        source, _, text = annotate_raw(engine=engine, **args)
        self.assertEqual(source, "lichess")
        self.assertEqual(engine.analyse.call_count, 1)
        self.assertEqual(storage.parse(text)[1].san(), "e4")
        self.assertEqual(annotate_raw(local=True, **args)[0], "local")

    def test_reject_incomplete_illegal_and_multiple_games(self):
        for raw in (
            '[Result "*"]\n\n1. e4 *',
            RAW + "\n" + RAW,
            '[Result "0-1"]\n\n1. e4 e5 2. Bh6 0-1',
        ):
            with self.assertRaises(ValueError):
                storage.parse(raw)


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.db = storage.connect(self.directory)
        self.addCleanup(self.db.close)

    def ingest(self, key="42", raw=RAW):
        return storage.ingest(self.db, "chesscom", key, 1, {"pgn": raw})

    def test_dedup_revision_and_raw_export(self):
        self.assertTrue(self.ingest())
        self.assertFalse(self.ingest())
        self.assertTrue(self.ingest(raw=RAW.replace("1350", "1360")))
        self.assertEqual(self.db.execute("SELECT raw FROM revisions").fetchone()[0], RAW)
        storage.export(self.db, self.directory)
        text = (self.directory / "raw/combined.pgn").read_text()
        self.assertEqual(storage.parse(text).headers["WhiteElo"], "1360")
        self.assertEqual((self.directory / "annotated/combined.pgn").read_bytes(), b"")
        self.assertEqual(len(list(self.directory.rglob("*.pgn"))), 6)

    def test_resume_after_reopen_and_explicit_rerun(self):
        self.ingest()
        self.ingest("43")
        with (
            patch.object(runner.Engines, "get", return_value=FixedEngine()),
            patch.object(Config, "executable", return_value="fake"),
        ):
            runner.run(self.db, runner.jobs(self.db, limit=1), Config(workers=1))
            with closing(storage.connect(self.directory)) as resumed:
                pending = runner.jobs(resumed)
                self.assertEqual(len(pending), 1)
                runner.run(resumed, pending, Config(workers=1))
                self.assertEqual(runner.jobs(resumed), [])
                self.assertEqual(len(runner.jobs(resumed, force=True)), 2)
        self.ingest(raw=RAW.replace("1350", "1360"))
        self.assertEqual(len(runner.jobs(self.db)), 1)

    def test_writer_exclusion(self):
        with (
            storage.writer_lock(self.directory),
            self.assertRaises(ValueError),
            storage.writer_lock(self.directory),
        ):
            pass

    def test_partial_archive_never_skips_unvisited_games(self):
        url = "https://api.chess.com/pub/player/test/games/2026/01"
        records = [
            {"pgn": RAW, "url": url + "/" + str(i), "rules": "chess", "end_time": i} for i in (1, 2, 3)
        ]

        def request(_self, endpoint, consume, **kwargs):
            return {"archives": [url]} if endpoint.endswith("archives") else ('"version1"', records)

        with patch.object(download.Client, "request", request):
            self.assertEqual(download.chesscom(self.db, "test", 1), 1)
            self.assertEqual(self.db.execute("SELECT count(*) FROM archives").fetchone()[0], 0)
            self.assertEqual(download.chesscom(self.db, "test"), 2)
            self.assertEqual(download.chesscom(self.db, "test"), 0)

    def test_lichess_inventory_filters_and_repeat_download(self):
        old = {"id": "oldgame1", "variant": "standard", "status": "resign", "createdAt": 10, "pgn": RAW}
        inventory = [dict(old, variant="crazyhouse"), dict(old, status="started"), old]
        calls = []

        def request(_self, url, consume, *args):
            calls.append(url)
            records = inventory if "games/user" in url else [old]
            return consume(io.BytesIO(b"".join((json.dumps(r) + "\n").encode() for r in records)))

        with patch.object(download.Client, "request", request):
            self.assertEqual(download.lichess(self.db, "test"), 1)
            self.assertEqual(download.lichess(self.db, "test"), 0)
        self.assertEqual(sum("export/_ids" in url for url in calls), 1)

    def test_retry_after(self):
        self.assertEqual(download.retry_delay("130", 1, True), 130)
        self.assertEqual(download.retry_delay("5", 1, True), 60)


if __name__ == "__main__":
    unittest.main()
