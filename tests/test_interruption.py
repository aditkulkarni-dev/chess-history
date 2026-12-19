"""Exercise SIGTERM through the installed CLI and a real UCI engine, when available."""

import io
import os
import signal
import subprocess
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

import chess.pgn

from chess_history.config import Config
from chess_history.storage import connect, ingest


class InterruptionTests(unittest.TestCase):
    def test_sigterm_checkpoint_and_resume(self):
        try:
            engine = Config().executable()
        except ValueError:
            self.skipTest("Stockfish unavailable")
        root = Path(__file__).resolve().parents[1]
        # The first, very short game is committed while the second search is still running.
        recent = '[Result "0-1"]\n\n1. e4 0-1\n'
        older = '[Result "1-0"]\n\n1. e4 e5 2. Nf3 Nc6 3. Bb5 a6 4. Ba4 Nf6 5. O-O Be7 1-0\n'
        with tempfile.TemporaryDirectory() as temp, closing(connect(Path(temp))) as db:
            ingest(db, "chesscom", "a", 2, {"pgn": recent})
            ingest(db, "chesscom", "b", 1, {"pgn": older})
            command = [
                str(root / "chess-history"),
                "--data-dir",
                temp,
                "analyze",
                "--workers",
                "1",
                "--threads",
                "1",
                "--engine",
                engine,
            ]
            with subprocess.Popen(
                command + ["--depth", "0", "--seconds", "0.2"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            ) as proc:
                try:
                    deadline = time.monotonic() + 20
                    while not db.execute("SELECT 1 FROM analyses").fetchone():
                        if proc.poll() is not None or time.monotonic() >= deadline:
                            self.fail("CLI did not commit the first game")
                        time.sleep(0.02)
                    os.kill(proc.pid, signal.SIGTERM)
                    output, _ = proc.communicate(timeout=10)
                    self.assertEqual(proc.returncode, 130, output)
                finally:
                    if proc.poll() is None:
                        proc.kill()
            first = db.execute("SELECT * FROM analyses").fetchall()
            self.assertEqual(len(first), 1)
            exported = (Path(temp) / "annotated/combined.pgn").read_text()
            self.assertEqual(str(chess.pgn.read_game(io.StringIO(exported))), first[0]["annotated"])
            subprocess.run(command + ["--depth", "5"], capture_output=True, check=True, timeout=20)
            final = db.execute("SELECT * FROM analyses ORDER BY game_id").fetchall()
            self.assertEqual(len(final), 2)
            self.assertEqual(tuple(first[0]), tuple(final[0]))


if __name__ == "__main__":
    unittest.main()
