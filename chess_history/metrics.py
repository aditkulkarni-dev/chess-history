"""Lichess WinPercent, AccuracyPercent, Maths and Advice, evaluated from mover POV."""

import itertools
import math
from statistics import pstdev

import chess.engine
import chess.pgn


def winning_chances(cp):
    # Stable form of 2 / (1 + exp(-0.00368208 * cp)) - 1.
    return math.tanh(0.00368208 * cp / 2)


def win_percent(score):
    cp = score.score(mate_score=100000)
    return 50 + 50 * winning_chances(max(-1000, min(1000, cp)))


def move_accuracy(before, after):
    if after >= before:
        return 100.0
    raw = 103.1668100711649 * math.exp(-0.04354415386753951 * (before - after)) - 3.166924740191411
    return max(0.0, min(100.0, raw + 1.0))


def judgment(before, after):
    """Return the NAG for a pair of chess.engine.Score values in mover POV."""
    if not before.is_mate() and not after.is_mate():
        drop = winning_chances(before.score()) - winning_chances(after.score())
        for threshold, nag in (
            (0.3, chess.pgn.NAG_BLUNDER),
            (0.2, chess.pgn.NAG_MISTAKE),
            (0.1, chess.pgn.NAG_DUBIOUS_MOVE),
        ):
            if drop >= threshold:
                return nag
        return None
    if not before.is_mate() and after < chess.engine.Cp(0):
        margin = -before.score()
    elif (
        before.is_mate()
        and before > chess.engine.Cp(0)
        and (not after.is_mate() or after < chess.engine.Cp(0))
    ):
        margin = after.score() if not after.is_mate() else 0
    else:
        return None
    if margin > 999:
        return chess.pgn.NAG_DUBIOUS_MOVE
    if margin > 700:
        return chess.pgn.NAG_MISTAKE
    return chess.pgn.NAG_BLUNDER


def game_accuracies(white_wins, start_color):
    plies = len(white_wins) - 1
    window = min(8, max(2, plies // 10))
    by_color = {True: [], False: []}
    for i, (before, after) in enumerate(itertools.pairwise(white_wins)):
        start = max(0, i + 2 - window)
        weight = min(12.0, max(0.5, pstdev(white_wins[start : start + window])))
        color = start_color if i % 2 == 0 else not start_color
        accuracy = move_accuracy(before, after) if color else move_accuracy(after, before)
        by_color[color].append((accuracy, weight))
    result = {}
    for color, values in by_color.items():
        if values:
            weighted = sum(a * w for a, w in values) / sum(w for _, w in values)
            harmonic = len(values) / sum(1 / max(1, a) for a, _ in values)
            result[color] = (weighted + harmonic) / 2
    return result
