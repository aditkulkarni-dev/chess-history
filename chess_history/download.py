"""Serial official API clients. A retried stream can safely replay its records."""

import http.client
import io
import json
import logging
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import chess.pgn

from .storage import ingest

LOG = logging.getLogger(__name__)
LICHESS = "https://lichess.org"
PGN_FLAGS = {
    "pgnInJson": "true",
    "moves": "true",
    "tags": "true",
    "clocks": "true",
    "evals": "true",
    "accuracy": "true",
    "opening": "true",
    "literate": "false",
}
INCOMPLETE = {"created", "started", "aborted", "noStart"}


def retry_delay(value, attempt, limited):
    floor = 60 if limited else 2**attempt
    if value:
        try:
            return max(floor, int(value))
        except ValueError:
            try:
                return max(
                    floor, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
                )
            except (TypeError, ValueError):
                pass
    return floor


class Client:
    def __init__(self, username):
        self.agent = f"chess-history/1.0 (personal game archive; account: {username})"

    def request(self, url, consume, accept="application/json", headers=None, body=None):
        request = Request(
            url, data=body, headers={"User-Agent": self.agent, "Accept": accept, **(headers or {})}
        )
        for attempt in range(5):
            try:
                with urlopen(request, timeout=90) as response:
                    return consume(response)
            except HTTPError as exc:
                if exc.code == 304:
                    return None
                if exc.code not in {408, 429, 500, 502, 503, 504} or attempt == 4:
                    raise
                wait = retry_delay(exc.headers.get("Retry-After"), attempt, exc.code == 429)
            except (
                URLError,
                TimeoutError,
                ConnectionError,
                http.client.IncompleteRead,
                json.JSONDecodeError,
            ):
                if attempt == 4:
                    raise
                wait = 2**attempt
            LOG.warning("Retrying %s in %.0fs (attempt %s/5)", url.split("?")[0], wait, attempt + 2)
            time.sleep(wait)


def chesscom(db, username, limit=None, refresh=False):
    client = Client(username)
    base = "https://api.chess.com/pub/player/" + quote(username.lower(), safe="") + "/games/"
    archives = client.request(base + "archives", json.load)["archives"]
    processed = 0
    changed = 0
    for url in sorted(archives, reverse=True):
        if not url.startswith(base):
            raise ValueError(f"Unexpected Chess.com archive URL: {url}")
        row = db.execute("SELECT etag FROM archives WHERE url=?", (url,)).fetchone()
        headers = {"If-None-Match": row[0]} if row and row[0] and not refresh and not limit else {}
        result = client.request(
            url, lambda r: (r.headers.get("ETag"), json.load(r)["games"]), headers=headers
        )
        if result is None:
            continue
        etag, records = result
        for record in sorted(records, key=lambda g: g.get("end_time", 0), reverse=True):
            if record["rules"] != "chess" or not record.get("end_time"):
                continue
            if not record.get("pgn"):
                if any(
                    record.get(c, {}).get("result") in {"aborted", "unplayed"}
                    for c in ("white", "black")
                ):
                    continue
                raise ValueError(f"Missing PGN for finished Chess.com game {record.get('url')}")
            headers = chess.pgn.read_headers(io.StringIO(record["pgn"]))
            if headers is not None and headers.get("Result") == "*":
                continue
            changed += ingest(
                db,
                "chesscom",
                record["url"].rstrip("/").split("/")[-1],
                record["end_time"] * 1000,
                record,
            )
            processed += 1
            if limit and processed >= limit:
                return changed  # A partially visited month must never acquire a validator.
        with db:
            db.execute("INSERT OR REPLACE INTO archives VALUES (?,?)", (url, etag))
        LOG.info("Chess.com %s: %d records inspected", url[-7:], len(records))
    return changed


def lichess(db, username, limit=None, refresh=False):
    client = Client(username)
    # "since" filters creation time. An ID inventory also finds old correspondence
    # games that finished today. Only missing games need a full second-stage export.
    url = (
        LICHESS
        + "/api/games/user/"
        + quote(username, safe="")
        + "?"
        + urlencode(
            {
                "moves": "false",
                "clocks": "false",
                "evals": "false",
                "opening": "false",
                "finished": "true",
                "ongoing": "false",
            }
        )
    )

    def inventory(response):
        missing = []
        seen = 0
        for line in response:
            if not line.strip():
                continue
            item = json.loads(line)
            if item["variant"] != "standard" or item["status"] in INCOMPLETE:
                continue
            if (
                refresh
                or not db.execute(
                    "SELECT 1 FROM games WHERE site='lichess' AND remote_id=?", (item["id"],)
                ).fetchone()
            ):
                missing.append(item["id"])
            seen += 1
            if limit and seen >= limit:
                break
        return missing

    ids = client.request(url, inventory, "application/x-ndjson")
    LOG.info("Lichess: %d game exports requested", len(ids))
    url = LICHESS + "/api/games/export/_ids?" + urlencode(PGN_FLAGS)
    changed = 0
    for offset in range(0, len(ids), 300):
        batch = ids[offset : offset + 300]

        def consume(response, expected=batch):
            nonlocal changed
            pending = set(expected)
            for line in response:
                if line.strip():
                    item = json.loads(line)
                    pending.remove(item["id"])
                    if item["variant"] != "standard" or item["status"] in INCOMPLETE:
                        continue
                    changed += ingest(db, "lichess", item["id"], item["createdAt"], item)
            if pending:
                raise ConnectionError(f"Incomplete Lichess batch: missing {len(pending)} games")

        client.request(
            url,
            consume,
            "application/x-ndjson",
            {"Content-Type": "text/plain"},
            ",".join(batch).encode("ascii"),
        )
    return changed
