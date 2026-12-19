# Chess History

A Linux command-line archive for completed standard chess games on Chess.com and Lichess. It stores the original PGNs and API metadata in SQLite, runs Stockfish locally, and exports PGNs with evaluations, move accuracy, annotations and alternative lines.

## Quick start on Linux

On Ubuntu 22.04 or newer, Pop!_OS, or Ubuntu under WSL2, open a terminal and run:

```bash
sudo apt install git python3-venv stockfish
git clone https://github.com/aditkulkarni-dev/chess-history.git
cd chess-history
./setup.sh
```

Setup creates a Python virtual environment, installs the CLI, checks the Stockfish executable and asks for your usernames. Press Enter to skip a platform. Public game downloads work without passwords or API keys. For an unattended setup, pass your own names as arguments, for example `./setup.sh --chesscom YOUR_CHESSCOM_NAME --lichess YOUR_LICHESS_NAME`.

Try one recent game from each configured account:

```bash
./chess-history run --download-limit 1 --limit 2
```

Open **`data/annotated/combined.pgn`** in your chess analysis program. The original games are in `data/raw/combined.pgn`. Both folders also contain separate files for each platform.

When you're ready to process your entire history, run:

```bash
./chess-history run
```

Use that same command after playing more games. It checks for new games and resumes any unfinished analysis. Your database, usernames, downloaded games and analyses live in the local `data/` directory, which Git ignores.

### Other installations and updates

On other Linux distributions, install Git, Python 3.10+ with venv support and Stockfish using your package manager, then clone and run setup as above. To select a particular Stockfish build, pass `--engine /absolute/path/to/stockfish` to setup. The CLI searches PATH, `/usr/games/stockfish` and the project's `.local/bin`.

To update an existing installation, run `git pull --ff-only` followed by `./setup.sh`. Press Enter at both username prompts to keep your accounts. The launcher defaults to the project's `data/`, even when invoked from another directory. Put `--data-dir PATH` before the CLI command to use an independent collection.

## Commands

| Command | Behavior |
| --- | --- |
| `download`, `update` | Fetch new or changed records and rebuild the exports. Accept usernames directly or use the saved accounts. |
| `analyze` | Process pending games, newest first. Save each finished game immediately. |
| `run` | Download games and then analyze pending games. |
| `stats`, `progress` | Show each account's raw, locally analyzed, Lichess-evaluated and pending counts. Works while another terminal analyzes. |
| `config` | Display accounts, settings, available resources and the detected UCI engine version. Settings supplied here persist. |
| `benchmark` | Analyze the same sample with each candidate worker count. Includes engine startup. Discards the trial annotations. |
| `export` | Rebuild all six PGNs from committed records without network or engine access. |

```bash
./chess-history run --platform lichess --download-limit 2 --limit 2
./chess-history benchmark --games 4 --depth 12 --candidates 1 2 4
./chess-history config --workers 4 --threads 1 --hash-mb 64 --depth 16 --seconds 0
./chess-history analyze --depth 0 --seconds 0.25 --limit 5
./chess-history analyze --platform lichess --reanalyze-lichess
./chess-history analyze --platform chesscom --force --depth 20 --limit 1
./chess-history download --refresh
```

`--download-limit` selects up to N recent eligible games **per site**, including any already cached. `--limit` caps the **total** analysis jobs in an invocation. In a large existing database, `run` selects from the entire eligible queue on the requested platforms. Omit both limits for full operation. `--force` explicitly rebuilds completed results. Add `--reanalyze-lichess` to require local evaluations when rebuilding a Lichess game. Changing engine settings alone leaves completed results cached. Use `COMMAND --help` for individual options.

### CPU and memory

Workers run independent Stockfish processes on different games. Threads and hash MiB apply to **each** process. Positive depth and time limits can be combined, and Stockfish stops at whichever bound it reaches first. Set either limit to zero to disable that bound. At least one must be active.

On the i7-14700HX, four real games covering 437 positions gave these local-only rates at depth 12, one thread per engine and 64 MiB hash. Each row used the same games. Fresh installations start with two workers, one thread per engine, 64 MiB of hash per engine and depth 16. On a single-core or memory-constrained machine, run `./chess-history config --workers 1`. These shallow timings are for choosing concurrency. The analysis command measures throughput and ETA at the actual search settings.

| Workers | Positions per second |
| ---: | ---: |
| 1 | 82.1 |
| 2 | 139.1 |
| 4 | 209.3 |

The tool checks workers × threads against CPU affinity and Linux cgroup v2 quotas. Its RAM estimate budgets the hash, 256 MiB engine overhead and 16 MiB per thread for each worker, with a ceiling of 65% of currently available memory. Actual usage varies by build. Worker counts are capped at the number of selected games when starting processes. Benchmark again after changing engines or powering the laptop differently.

## Archive and recovery

- **Chess.com** uses the published archive list and monthly JSON endpoints. The numeric game URL ID identifies each record. Complete months save HTTP ETags for subsequent conditional requests. A limited download leaves partially processed months eligible for a full pass. Original PGN headers and the API's separate game URL, UUID, end time, results and ratings are retained. [Chess.com Published Data API](https://support.chess.com/en/articles/9650547-what-is-the-pubapi-and-how-do-i-use-it)
- **Lichess** streams a lightweight completed-game inventory, filters the platform's `standard` variant, and fetches missing PGNs in batches of up to 300 IDs. This also finds old correspondence games that finish between updates. Exports request moves, clocks, evaluations, accuracy and opening data. The JSON preserves higher-resolution clocks and analysis details supplied outside the PGN. Use `download --refresh` to retrieve corrections or server analysis added after the initial download. [Lichess game export API](https://lichess.org/api#tag/Games/operation/apiGamesUser)
- Each process makes serial API requests with an identifying user agent. Transient failures retry up to five attempts. HTTP 429 responses wait at least 60 seconds and respect a longer Retry-After interval. Each platform can finish independently if the other download fails. There are no account credentials, API keys or remote engine services.
- SQLite uses WAL journaling and a unique platform/game-ID key. The `games` table holds original PGN text, API metadata JSON, source fingerprint, timestamp and ply count. `analyses` holds the derived PGN, input fingerprint, source, engine, settings and completion time. A changed input archives the previous raw PGN in `revisions` and invalidates its analysis.
- Ctrl+C or SIGTERM stops analysis. Rerun `analyze` to continue. At most the in-flight games need to start again. A process or power failure can leave an older export on disk, while committed games remain in SQLite. Run `export` to regenerate it. PGN files are replaced atomically per file. Annotated files contain completed analyses only.
- Local writer locking protects a collection from overlapping downloads, exports and analysis runs. Run `progress` in another terminal to see committed work. Progress during analysis includes positions per second, elapsed time and an estimated time remaining. Errors and retries go to `data/chess-history.log`. For a backup, stop writers and copy the data directory or use SQLite's online backup facility.

## Reading the annotations

The root and every played main-line position receive an evaluation from White's perspective. A positive pawn score favors White. A signed mate score such as `[%eval #-3]` is a forced mate for Black, and `[%eval #0]` means that the side to move is checkmated. A local search can record its achieved depth, for example `[%eval 0.42,16]`. Automatic draws receive zero. Resignations, flags and agreed draws keep the evaluation of the final board position. The original result and clocks are preserved. [Lichess PGN comment parser](https://github.com/lichess-org/chessops/blob/master/src/pgn.ts)

Each played move receives a custom `[%accuracy 97.34]` comment. The `WhiteAccuracy` and `BlackAccuracy` headers store the aggregate for each side that moved. A local inaccuracy, mistake or blunder receives a standard PGN glyph, a best-move comment and a legal alternative line of up to 12 plies when available. The variation branches **before** the played move. PGN programs may display custom accuracy fields as plain text.

### Relationship to Lichess server analysis

The formulas follow the Lichess implementation reviewed on December 19, 2026. Win percentage uses the logistic curve with coefficient 0.00368208 and a ±1,000 cp clamp. Move accuracy uses the mover's loss in win percentage, the full-precision exponential coefficients and the implementation's one-point uncertainty bonus, bounded to 0–100. Improving or maintaining the evaluation earns 100. Game accuracy averages a volatility-weighted mean and a harmonic mean. The volatility window spans 2–8 positions, with population standard deviation clamped to 0.5–12. [Public explanation](https://lichess.org/page/accuracy) · [Accuracy implementation](https://github.com/lichess-org/lila/blob/9755ac6263a82997aa39c3c23808a4db04d8da93/modules/analyse/src/main/AccuracyPercent.scala) · [Win percentage](https://github.com/lichess-org/scalachess/blob/19e9ef9fb99d2bb4dff8968d733335850f4a99d1/core/src/main/scala/eval.scala) · [Statistical functions](https://github.com/lichess-org/scalalib/blob/62112e9e6ea3c8dea32b7d764b7f6b4a2906d4f0/lila/src/main/scala/Maths.scala)

Local centipawn judgments use drops of 0.1, 0.2 and 0.3 on Lichess's **−1 to +1 winning-chances scale**. These correspond to 5, 10 and 15 percentage points on the uncapped win-percentage scale. Mate creation and loss use separate material-evaluation thresholds. Taking longer to deliver a forced mate earns no penalty by itself. The local annotator emits advice when Stockfish supplies a different best move. [Lichess advice implementation](https://github.com/lichess-org/lila/blob/9755ac6263a82997aa39c3c23808a4db04d8da93/modules/tree/src/main/Advice.scala)

Complete Lichess main-line evaluations are reused by default, with server judgments and PVs taken from the export. Stockfish evaluates the root, which can differ from the server's unpublished initial search. If the exported analysis is incomplete, the tool evaluates the whole game locally. The PGN Annotator header distinguishes server reuse from fully local analysis. Local engine versions, search limits, principal variations, and the server's selection of moves for deeper analysis can produce different scores and labels. Generated percentages have two decimal places. Original server accuracy values remain in the API metadata.

## Verification and development

```bash
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python tests/verify_archive.py data --require-complete
pgn-extract -o/dev/null data/annotated/combined.pgn
```

The test suite covers PGN parsing, clocks, legal variations, both mate colors, move judgments, accuracy, deduplication, changed input, downloads, resource checks, and resume behavior. A real-engine test sends SIGTERM after one game commits and verifies the next invocation completes only the unfinished game. The archive verifier reads all six PGNs, checks original text against SQLite, replays moves and checks clocks, evals, metadata and accuracy. Omit `--require-complete` for a partially analyzed collection after exporting it. The independent `pgn-extract` importer is optional and available from Ubuntu's `pgn-extract` package.

Modules in `chess_history/` separate API clients, storage, hardware configuration, scheduling, PGN annotation, metrics and CLI commands. The Python chess dependencies are pinned in `pyproject.toml`.

This independent project has no affiliation with Chess.com or Lichess.
