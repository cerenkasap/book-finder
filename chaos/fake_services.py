"""A fake Claude and a fake ntfy in one small server, with faults you can switch on.

The recommender and the notifier talk to it over HTTP exactly as they talk to the real ones,
so everything on our side of the wire is the real code. It writes down each call, so a test
can count what a crash cost and which notifications arrived.
"""

from __future__ import annotations

import json
import time
from threading import Lock
from typing import Any

from fastapi import FastAPI, Request, Response
from pydantic import BaseModel

# What each request of one agent run costs with prompt caching: docs/PROFILING.md, $0.066 a run.
COSTS = (0.007, 0.028, 0.020, 0.011)
TOOLS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("reading_stats", {}),
    ("reading_history", {}),
    ("friends_suggestions", {}),
)


class Faults(BaseModel):
    claude_seconds: float = 4  # per request: 4 requests make a run of about 16 s, like the live one
    claude_hangs: bool = False  # accepts the request and never answers
    ntfy_seconds: float = 0
    ntfy_status: int = 200


app = FastAPI()
faults = Faults()
calls: list[dict[str, Any]] = []
_lock = Lock()


def _record(**call: Any) -> None:
    with _lock:
        calls.append({"at": time.time(), **call})


@app.get("/calls")
def get_calls() -> list[dict[str, Any]]:
    return calls


@app.put("/faults")
def set_faults(new: Faults) -> Faults:
    global faults
    faults = new
    return faults


def _run_and_turn(body: dict[str, Any]) -> tuple[int, int]:
    """Which run this request belongs to, and how far along it is (0 to 3).

    The SDK sends only what is new and names the answer it continues from. Our message ids
    carry the run and the turn, so the fake doesn't have to remember conversations.
    """
    previous = (body.get("thread") or {}).get("previous_message_id")
    if previous:
        _, run, turn = previous.split("_")
        return int(run), int(turn) + 1
    with _lock:
        return 1 + sum(c["kind"] == "claude_start" and c["turn"] == 0 for c in calls), 0


@app.post("/v1/messages")
def claude(body: dict[str, Any]) -> dict[str, Any]:
    run, turn = _run_and_turn(body)
    _record(kind="claude_start", run=run, turn=turn)
    if faults.claude_hangs:
        time.sleep(3600)
    time.sleep(faults.claude_seconds)
    # Charged even if the caller has crashed by now: the work was done.
    _record(kind="claude", run=run, turn=turn, usd=COSTS[turn])
    if turn < len(TOOLS):
        name, args = TOOLS[turn]
        content = [{"type": "tool_use", "id": f"run_{run}_{turn}", "name": name, "input": args}]
        stop = "tool_use"
    else:
        picks = [
            {"title": f"Run {run} pick {i}", "author": f"Author {i}", "reason": "You will like it."}
            for i in range(1, 6)
        ]
        content = [{"type": "text", "text": json.dumps({"picks": picks})}]
        stop = "end_turn"
    return {
        "id": f"msg_{run}_{turn}", "type": "message", "role": "assistant", "model": body["model"],
        "content": content, "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 200},
    }  # fmt: skip


@app.post("/")
async def ntfy(request: Request) -> Response:
    push = await request.json()
    status = faults.ntfy_status
    if status == 200:
        _record(kind="push", id=push["sequence_id"], title=push["title"], text=push["message"])
    if faults.ntfy_seconds:
        import asyncio

        await asyncio.sleep(faults.ntfy_seconds)
    return Response(status_code=status, content="{}")
