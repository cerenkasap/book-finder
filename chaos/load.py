"""How many visitors at once can the shelf take, and what happens past that?

Starts the stack from docker-compose.yml with a full-size library (172 books), then opens the
shelf's data over and over with more and more visitors at once. Web app and database get one
core each, like the server's two. While that runs, it checks if /health still answers in time.

Needs `wrk` (brew install wrk, or apt install wrk). Takes about two minutes. Never point it at
the live site.

    uv run python chaos/load.py --image bookfinder:after --out chaos/results/load-after.json
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from run import Stack

LEVELS = (1, 10, 25, 50, 100, 200, 400)
SECONDS = 8
BLURB = "A quiet novel about memory, family and the sea, told over one long summer. " * 9


def seed(s: Stack) -> None:
    """172 books with blurbs of about 650 letters, the size of the real shelf."""
    s.sql(
        """
        INSERT INTO finished_books (title, author, finished_on, rating, isbn, description, genres)
        SELECT 'Book number ' || i, 'Author ' || i %% 90, DATE '2020-01-01' + i * 14, 1 + i %% 5,
               (9780000000000 + i)::text, %s, ARRAY['Fiction', 'Genre ' || i %% 20]
        FROM generate_series(1, 172) AS i
        """,
        BLURB,
    )


def millis(text: str) -> float:
    number, unit = re.fullmatch(r"([\d.]+)(us|ms|s|m)", text).groups()  # type: ignore[union-attr]
    return round(float(number) * {"us": 0.001, "ms": 1, "s": 1000, "m": 60000}[unit], 1)


def hit(url: str, visitors: int) -> dict[str, Any]:
    out = subprocess.run(
        ["wrk", "-t", str(min(2, visitors)), "-c", str(visitors), "-d", f"{SECONDS}s",
         "--timeout", "30s", "--latency", url],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    latency = dict(re.findall(r"^\s+(50|99)%\s+(\S+)\s*$", out, re.MULTILINE))
    errors = re.search(r"Non-2xx or 3xx responses: (\d+)", out)
    sockets = re.search(r"Socket errors: (.*)", out)
    broken = sum(map(int, re.findall(r"\d+", sockets[1]))) if sockets else 0
    done = re.search(r"(\d+) requests in", out)
    rate = re.search(r"Requests/sec:\s+([\d.]+)", out)
    assert done and rate, out
    return {
        "visitors": visitors, "per_second": round(float(rate[1])),
        "median_ms": millis(latency["50"]), "p99_ms": millis(latency["99"]),
        "requests": int(done[1]),
        "failed": int(errors[1] if errors else 0) + broken,
    }  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="bookfinder:after")
    parser.add_argument("--port", type=int, default=18600)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    rows = []
    with Stack("load", args.port, args.image) as s:
        seed(s)
        url = f"http://127.0.0.1:{args.port}"
        size = len(httpx.get(f"{url}/api/shelf", trust_env=False).content)
        print(f"{size // 1000} KB per page of data")
        for visitors in LEVELS:
            checks: list[float] = []
            stop = threading.Event()

            def probe(checks: list[float] = checks, stop: threading.Event = stop) -> None:
                with httpx.Client(timeout=30, trust_env=False) as c:
                    while not stop.wait(0.25):
                        start = time.monotonic()
                        try:
                            c.get(f"{url}/health").raise_for_status()
                            checks.append((time.monotonic() - start) * 1000)
                        except httpx.HTTPError:
                            checks.append(30_000)

            watcher = threading.Thread(target=probe, daemon=True)
            watcher.start()
            row = hit(f"{url}/api/shelf", visitors)
            stop.set()
            watcher.join()
            rows.append(row | {"health_slowest_ms": round(max(checks))})
            print(rows[-1], flush=True)
    if args.out:
        args.out.write_text(json.dumps(rows, indent=2) + "\n")


if __name__ == "__main__":
    main()
