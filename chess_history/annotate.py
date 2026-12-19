"""Annotate the played main line, keeping all source comments and clocks."""

import json
from concurrent.futures import CancelledError

import chess
import chess.engine
import chess.pgn

from .metrics import game_accuracies, judgment, move_accuracy, win_percent
from .storage import parse

NAMES = {
    chess.pgn.NAG_BLUNDER: "Blunder",
    chess.pgn.NAG_MISTAKE: "Mistake",
    chess.pgn.NAG_DUBIOUS_MOVE: "Inaccuracy",
}
SERVER_NAGS = {name: nag for nag, name in NAMES.items()}


def terminal(board):
    result = board.outcome(claim_draw=False)
    if result is None:
        return None
    relative = chess.engine.Cp(0) if result.winner is None else chess.engine.Mate(0)
    return chess.engine.PovScore(relative, board.turn)


def set_score(node, score, depth=None):
    node.set_eval(score, depth)
    # python-chess parses #0 but its setter omits it (the integer 0 is falsy).
    if score.is_mate() and score.white().mate() == 0:
        node.comment = (node.comment + " [%eval #0]").strip()


def variation(parent, moves):
    # Keep the original main line first and share prefixes with existing variations.
    for move in moves:
        parent = parent.variation(move) if parent.has_variation(move) else parent.add_variation(move)


def server_line(board, item):
    moves = []
    scratch = board.copy(stack=False)
    for san in (item.get("variation") or "").split()[:12]:
        move = scratch.parse_san(san)
        moves.append(move)
        scratch.push(move)
    if not moves and item.get("best"):
        moves.append(board.parse_uci(item["best"]))
    return moves


def annotate(row, engine, cfg, local_only, stop, tick):
    game = parse(row["raw"])
    board = game.board()
    start = board.turn
    nodes = list(game.mainline())
    server = json.loads(row["metadata"]).get("analysis", []) if row["site"] == "lichess" else []
    reuse = bool(
        server
        and not local_only
        and len(server) >= len(nodes)
        and all(
            node.eval() is not None or (index == len(nodes) - 1 and terminal(node.board()) is not None)
            for index, node in enumerate(nodes)
        )
    )
    limit = chess.engine.Limit(depth=cfg.depth or None, time=cfg.seconds or None)
    token = object()  # UCI new game at this boundary; preserve move history within it.

    def evaluate():
        if stop.is_set():
            raise CancelledError()
        final = terminal(board)
        if final is not None:
            return final, [], None
        info = engine.analyse(
            board, limit, game=token, info=chess.engine.INFO_SCORE | chess.engine.INFO_PV
        )
        return info["score"], info.get("pv", [])[:12], info.get("depth")

    before, pv, depth = evaluate()
    set_score(game, before, depth)
    wins = [win_percent(before.white())]
    tick()
    for i, node in enumerate(nodes):
        if stop.is_set():
            raise CancelledError()
        mover = board.turn
        if reuse:
            pv = server_line(board, server[i])
        best = board.san(pv[0]) if pv else None
        board.push(node.move)
        if reuse:
            after = terminal(board) or node.eval()
            next_pv, depth = [], node.eval_depth()
            nag = SERVER_NAGS.get(server[i].get("judgment", {}).get("name"))
        else:
            after, next_pv, depth = evaluate()
            nag = judgment(before.pov(mover), after.pov(mover)) if pv and pv[0] != node.move else None
        set_score(node, after, depth)
        accuracy = move_accuracy(win_percent(before.pov(mover)), win_percent(after.pov(mover)))
        parts = [node.comment, f"[%accuracy {accuracy:.2f}]"]
        if nag:
            node.nags.add(nag)
            parts.append(NAMES[nag] + ".")
        if best and pv[0] != node.move and (nag or reuse):
            parts.append(f"Best move was {best}.")
            variation(node.parent, pv)
        node.comment = " ".join(filter(None, parts))
        wins.append(win_percent(after.white()))
        before, pv = after, next_pv
        tick()
    for color, value in game_accuracies(wins, start).items():
        game.headers["WhiteAccuracy" if color else "BlackAccuracy"] = f"{value:.2f}"
    source = "lichess" if reuse else "local"
    engine_name = engine.id["name"]
    game.headers["Annotator"] = f"Lichess (root: {engine_name})" if reuse else engine_name
    game.headers["LocalSearchDepth"] = str(cfg.depth)
    game.headers["LocalSearchSeconds"] = str(cfg.seconds)
    game.headers["LocalEngineThreads"] = str(cfg.threads)
    game.headers["LocalEngineHashMiB"] = str(cfg.hash_mb)
    return source, engine_name, str(game)
