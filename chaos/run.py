"""Break Book Finder on purpose, in Docker, and measure how it recovers.

Each experiment gets its own copy of the whole stack, with a fake Claude and a fake ntfy
(fake_services.py), so they can run side by side and cost nothing. An experiment does one bad
thing at an exact moment, waits, and then reports what was lost, paid twice or sent twice.

    docker build -t bookfinder:after .
    uv run python chaos/run.py --image bookfinder:after --out chaos/results/after.json

Waits are the real ones from the code, so the slowest experiment takes about 15 minutes.
Name experiments to run only those: `chaos/run.py killed_mid_run database_frozen`.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx
import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent.parent
ONE_RUN = 0.066  # dollars, the sum of fake_services.COSTS
Result = dict[str, Any]


class Stack:
    """One running copy of Book Finder, and the ways to hurt it."""

    def __init__(self, name: str, port: int, image: str) -> None:
        self.name = f"chaos{port}-{name.replace('_', '-')}"
        self.env = os.environ | {
            "CHAOS_IMAGE": image, "CHAOS_PORT": str(port),
            "CHAOS_FAKES_PORT": str(port + 1), "CHAOS_DB_PORT": str(port + 2),
        }  # fmt: skip
        self.db_url = f"postgresql://bookfinder:bookfinder@127.0.0.1:{port + 2}/bookfinder"
        self.web = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30, trust_env=False)
        self.fakes = httpx.Client(
            base_url=f"http://127.0.0.1:{port + 1}", timeout=30, trust_env=False
        )

    def compose(self, *args: str) -> str:
        cmd = ["docker", "compose", "-p", self.name, "-f", "docker-compose.yml",
               "-f", "chaos/docker-compose.yml", *args]  # fmt: skip
        done = subprocess.run(cmd, cwd=ROOT, env=self.env, capture_output=True, text=True)
        if done.returncode:
            raise RuntimeError(f"{' '.join(args)}: {done.stderr[-800:]}")
        return done.stdout

    def __enter__(self) -> Stack:
        self.compose("up", "-d", "--wait")
        until(lambda: answers(self.fakes, "/calls"), 30)
        return self

    def __exit__(self, *_: object) -> None:
        self.compose("down", "-v", "-t", "1")

    # ---- faults

    def kill(self, *services: str) -> None:
        """Like a crash or a power cut: no warning, nothing gets to finish."""
        self.compose("kill", "-s", "SIGKILL", *services)

    def start(self, *services: str) -> None:
        # Plain docker, not compose: like Docker's own restart, it doesn't wait for the others.
        names = [f"{self.name}-{s}-1" for s in services]
        subprocess.run(["docker", "start", *names], check=True, capture_output=True)

    def pause(self, service: str) -> None:
        """Frozen, not gone: connections open but nobody answers."""
        self.compose("pause", service)

    def unpause(self, service: str) -> None:
        self.compose("unpause", service)

    def faults(self, **faults: Any) -> None:
        self.fakes.put("/faults", json=faults).raise_for_status()

    # ---- what happened

    def calls(self, kind: str) -> list[dict[str, Any]]:
        return [c for c in self.fakes.get("/calls").json() if c["kind"] == kind]

    def paid(self) -> float:
        return round(sum(c["usd"] for c in self.calls("claude")), 3)

    def sql(self, query: str, *args: Any) -> list[dict[str, Any]]:
        with psycopg.connect(self.db_url, connect_timeout=5) as conn:
            cur = conn.cursor(row_factory=dict_row).execute(query, args or None)  # ty: ignore
            return cur.fetchall() if cur.description else []

    def ask(self) -> int:
        """Press the button. Returns the job's id."""
        return self.web.post("/recommend").raise_for_status().json()["id"]

    def job(self, job_id: int) -> dict[str, Any]:
        return self.sql("SELECT * FROM jobs WHERE id = %s", job_id)[0]

    def finished(self, job_id: int, within: float) -> dict[str, Any]:
        """Wait until the job is done or failed, or the time is up. Returns the job."""
        until(lambda: self.job(job_id)["status"] in ("done", "failed"), within, must=False)
        return self.job(job_id)

    def shelf(self) -> list[str]:
        return [p["title"] for p in self.web.get("/api/shelf").json()["picks"]]

    def during_request(self, turn: int) -> None:
        """Wait until Claude is working on this request of the run (0 to 3)."""
        until(lambda: any(c["turn"] == turn for c in self.calls("claude_start")), 60)


def answers(client: httpx.Client, path: str) -> bool:
    try:
        return client.get(path, timeout=3).status_code == 200
    except httpx.HTTPError:
        return False


def until(check: Callable[[], Any], within: float, every: float = 0.1, must: bool = True) -> bool:
    end = time.monotonic() + within
    while time.monotonic() < end:
        try:
            if check():
                return True
        except (psycopg.OperationalError, httpx.HTTPError):  # part of the stack is down
            pass
        time.sleep(every)
    if must:
        raise TimeoutError("the experiment never reached its starting point")
    return False


def outcome(s: Stack, job_id: int, since: float, within: float) -> Result:
    """The common ending: did the run finish, how long after the fault, and what did it cost?"""
    job = s.finished(job_id, within)
    took = round(time.monotonic() - since)
    time.sleep(8)  # let the notifier deliver
    paid = s.paid()
    return {
        "status": job["status"], "seconds_to_recover": took if job["status"] == "done" else None,
        "attempts": job["attempts"], "paid_usd": paid,
        "wasted_usd": round(max(0, paid - ONE_RUN), 3), "picks_on_shelf": len(s.shelf()),
        "pushes": [p["title"] for p in s.calls("push")],
    }  # fmt: skip


# ------------------------------------------------------------------ the experiments


def killed_mid_run(s: Stack) -> Result:
    """The recommender crashes while Claude writes its last answer, and restarts at once."""
    job = s.ask()
    s.during_request(3)
    s.kill("recommender")
    t = time.monotonic()
    s.start("recommender")
    return outcome(s, job, t, 420)


def killed_before_delivery(s: Stack) -> Result:
    """The recommender crashes after Claude's answer is saved, before the web app has it."""
    job = s.ask()
    s.during_request(1)
    s.pause("api")  # so the delivery can't slip through first
    until(lambda: s.job(job)["result"], 60)
    s.kill("recommender")
    t = time.monotonic()
    s.unpause("api")
    s.start("recommender")
    return outcome(s, job, t, 420)


def database_down_at_answer(s: Stack) -> Result:
    """The database restarts (20 s) just as Claude's paid answer arrives."""
    job = s.ask()
    s.during_request(3)
    s.kill("db")
    t = time.monotonic()
    time.sleep(20)
    s.start("db")
    return outcome(s, job, t, 480)


def old_picks_come_back(s: Stack) -> Result:
    """Crash after delivery but before the job is marked done; meanwhile a newer run delivers."""
    first = s.ask()
    s.during_request(1)
    s.pause("api")
    until(lambda: s.job(first)["result"], 60)
    with psycopg.connect(s.db_url) as lock:  # holds back "mark as done", nothing else
        lock.execute("SELECT 1 FROM jobs WHERE id = %s FOR UPDATE", (first,))
        s.unpause("api")
        until(lambda: s.shelf(), 60)
        s.kill("recommender")
    crashed = time.monotonic()
    s.start("recommender")
    book = {"title": "A new book", "author": "Someone", "finished_on": "2026-12-01"}
    s.web.post("/finished", json=book).raise_for_status()  # asks for new picks by itself
    second = first + 1
    until(lambda: s.sql("SELECT 1 FROM jobs WHERE kind = 'recommend' AND id > %s", first), 10)
    second = s.sql("SELECT max(id) AS id FROM jobs WHERE kind = 'recommend'")[0]["id"]
    s.finished(second, 300)
    newer = s.shelf()
    out = outcome(s, first, crashed, 420)
    after = s.shelf()
    return out | {
        "shelf_after_new_run": newer[0], "shelf_at_the_end": after[0],
        "new_picks_kept": after == newer, "wasted_usd": round(max(0, s.paid() - 2 * ONE_RUN), 3),
    }  # fmt: skip


def web_app_down_long(s: Stack) -> Result:
    """The web app is down for 13 minutes just when the picks are ready."""
    job = s.ask()
    s.during_request(1)
    s.kill("api")
    time.sleep(13 * 60)
    t = time.monotonic()
    s.start("api")
    return outcome(s, job, t, 660)


def claude_hangs(s: Stack) -> Result:
    """Claude accepts a request and never answers. Watched for 14 minutes."""
    s.faults(claude_hangs=True)
    job = s.ask()
    t = time.monotonic()
    s.during_request(0)
    ended = until(lambda: s.job(job)["status"] != "running", 14 * 60, every=1, must=False)
    noticed = round(time.monotonic() - t) if ended else None
    s.faults(claude_hangs=False)
    return {
        "gave_up_after_seconds": noticed, "status": s.job(job)["status"],
        "error": s.job(job)["error"], "requests_sent": len(s.calls("claude_start")),
    }  # fmt: skip


def notifier_killed_mid_send(s: Stack) -> Result:
    """The notifier crashes after ntfy took the message, before it hears back."""
    s.faults(ntfy_seconds=5)
    s.web.post("/api/suggestions", json={"title": "Piranesi"}).raise_for_status()
    until(lambda: s.calls("push"), 30)
    s.kill("notifier")
    t = time.monotonic()
    s.faults()
    s.start("notifier")
    until(lambda: s.sql("SELECT 1 FROM jobs WHERE kind='notify' AND status='done'"), 420)
    ids = [p["id"] for p in s.calls("push")]
    return {"seconds_to_recover": round(time.monotonic() - t), "sent": len(ids),
            "shown_on_phone": len(set(ids))}  # fmt: skip


def database_frozen(s: Stack) -> Result:
    """The database stops answering for 60 s while 60 visitors open the shelf."""
    s.pause("db")
    t = time.monotonic()
    port = s.env["CHAOS_PORT"]
    took: list[float] = []

    def visit() -> None:
        with httpx.Client(timeout=90, trust_env=False) as c:
            start = time.monotonic()
            with suppress(httpx.HTTPError):
                c.get(f"http://127.0.0.1:{port}/api/shelf")
            took.append(time.monotonic() - start)

    visitors = [threading.Thread(target=visit) for _ in range(60)]
    for v in visitors:
        v.start()
    time.sleep(3)
    health: list[bool] = []
    search: list[bool] = []
    while time.monotonic() - t < 60:
        health.append(answers(s.web, "/health"))
        search.append(answers(s.web, "/search?q=quiet"))
        time.sleep(1)
    s.unpause("db")
    thawed = time.monotonic()
    until(lambda: answers(s.web, "/api/shelf"), 90)
    recovered = round(time.monotonic() - thawed, 1)
    for v in visitors:
        v.join()
    return {
        "health_ok": f"{sum(health)}/{len(health)}", "search_ok": f"{sum(search)}/{len(search)}",
        "visitors_answered_within_10_s": f"{sum(t < 10 for t in took)}/{len(took)}",
        "median_wait_seconds": round(statistics.median(took), 1),
        "slowest_wait_seconds": round(max(took), 1), "seconds_to_recover": recovered,
    }  # fmt: skip


def random_kills(s: Stack) -> Result:
    """Three minutes of work while a random service (or the database) is killed every 10 s.

    The promise under test: once a visitor is told "received", the owner hears about it.
    """
    dice = random.Random(7)  # the same kills every time
    stop = threading.Event()
    kills: Counter[str] = Counter()

    def monkey() -> None:
        while not stop.wait(10):
            victim = dice.choice(["recommender", "notifier", "api", "db"])
            kills[victim] += 1
            s.kill(victim)
            time.sleep(dice.uniform(0, 3))
            s.start(victim)

    m = threading.Thread(target=monkey)
    m.start()
    accepted: list[str] = []
    refused = 0
    end = time.monotonic() + 180
    n = 0
    while time.monotonic() < end:
        n += 1
        title = f"Suggestion {n}"
        try:
            res = s.web.post("/api/suggestions", json={"title": title},
                             headers={"X-Forwarded-For": f"10.0.{n // 250}.{n % 250}"})  # fmt: skip
            if res.status_code == 201:
                accepted.append(title)
            else:
                refused += 1
            if n % 40 == 1:
                s.web.post("/recommend")
        except httpx.HTTPError:
            refused += 1
        time.sleep(0.3)
    stop.set()
    m.join()
    until(lambda: answers(s.web, "/health"), 60)
    t = time.monotonic()
    open_jobs = "SELECT 1 FROM jobs WHERE status IN ('waiting', 'running')"
    drained = until(lambda: not s.sql(open_jobs), 900, every=2, must=False)
    stored = {r["title"] for r in s.sql("SELECT title FROM suggestions")}
    pushes = [p for p in s.calls("push") if p["title"] == "New book suggestion"]
    heard = {p["text"].removeprefix("Someone suggests: ") for p in pushes}
    runs = s.sql("SELECT status, count(*) AS n FROM jobs WHERE kind='recommend' GROUP BY status")
    return {
        "kills": dict(kills), "accepted": len(accepted), "told_to_try_again": refused,
        "accepted_but_not_stored": len(set(accepted) - stored),
        "stored_but_owner_never_told": len(stored - heard),
        "sent_more_than_once": len(pushes) - len({p["id"] for p in pushes}),
        "drained": drained, "seconds_to_drain": round(time.monotonic() - t),
        "recommend_jobs": {r["status"]: r["n"] for r in runs}, "paid_usd": s.paid(),
    }  # fmt: skip


EXPERIMENTS: dict[str, Callable[[Stack], Result]] = {
    f.__name__: f
    for f in (
        killed_mid_run,
        killed_before_delivery,
        database_down_at_answer,
        old_picks_come_back,
        web_app_down_long,
        claude_hangs,
        notifier_killed_mid_send,
        database_frozen,
        random_kills,
    )  # fmt: skip
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="*", help=f"default: all of {', '.join(EXPERIMENTS)}")
    parser.add_argument("--image", default="bookfinder:after")
    parser.add_argument("--out", type=Path, help="JSON file to add the results to")
    parser.add_argument("--at-once", type=int, default=5, help="stacks running side by side")
    parser.add_argument("--port", type=int, default=18000, help="first of about 90 free ports")
    args = parser.parse_args()
    if unknown := set(args.names) - set(EXPERIMENTS):
        parser.error(f"unknown: {', '.join(sorted(unknown))}")
    results: dict[str, Result] = {}
    if args.out and args.out.exists():
        results = json.loads(args.out.read_text())
    write = threading.Lock()

    def run(name: str) -> None:
        port = args.port + 10 * list(EXPERIMENTS).index(name)
        try:
            with Stack(name, port, args.image) as stack:
                result = EXPERIMENTS[name](stack)
        except Exception as exc:  # one broken experiment shouldn't end the others
            result = {"experiment_error": f"{type(exc).__name__}: {exc}"}
        with write:
            results[name] = result
            print(f"\n{name}\n{json.dumps(result, indent=2)}", flush=True)
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")

    with ThreadPoolExecutor(args.at_once) as pool:
        list(pool.map(run, args.names or EXPERIMENTS))


if __name__ == "__main__":
    main()
