#!/bin/sh
set -eu
root=$(dirname "$(readlink -f "$0")")
cd "$root"

if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    echo 'Chess History requires Python 3.10 or newer.' >&2
    exit 1
fi
if [ ! -x .venv/bin/python ] || ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
    if ! python3 -m venv .venv; then
        echo 'On Ubuntu or Pop!_OS, install python3-venv and rerun ./setup.sh.' >&2
        exit 1
    fi
fi
.venv/bin/python -m pip install -e .

if [ "$#" -eq 0 ] && [ -t 0 ]; then
    printf 'Chess.com username (Enter to skip or keep existing): '
    IFS= read -r chesscom
    printf 'Lichess username (Enter to skip or keep existing): '
    IFS= read -r lichess
    if [ -n "$chesscom" ]; then set -- "$@" --chesscom "$chesscom"; fi
    if [ -n "$lichess" ]; then set -- "$@" --lichess "$lichess"; fi
fi

./chess-history config "$@"
echo 'Try a sample: ./chess-history run --download-limit 1 --limit 2'
echo 'For your full history: ./chess-history run'
