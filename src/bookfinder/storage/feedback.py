"""My 👍/👎 on the recommender's picks: the human signal the offline evals can't give.

Picks are replaced on every run, so votes live in their own table, keyed by the run and
the title. Each vote keeps the model that made the pick, so models can be compared on
what I actually liked, not just on cost.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Protocol

import psycopg
from pydantic import BaseModel, computed_field

Vote = Literal["up", "down"]
_SCORE: dict[Vote, int] = {"up": 1, "down": -1}
_VOTE: dict[int, Vote] = {1: "up", -1: "down"}


class FeedbackSummary(BaseModel):
    up: int = 0
    down: int = 0

    @computed_field
    @property
    def liked_rate(self) -> float | None:
        """Share of rated picks I liked. None until there is a vote."""
        rated = self.up + self.down
        return round(self.up / rated, 3) if rated else None


class FeedbackStore(Protocol):
    def set_vote(
        self, run_at: datetime, title: str, author: str, model: str | None, vote: Vote | None
    ) -> None:
        """vote=None takes a vote back."""
        ...

    def votes(self, run_at: datetime) -> dict[str, Vote]:
        """Votes on one run's picks, by title."""
        ...

    def summary(self) -> FeedbackSummary: ...

    def by_model(self) -> dict[str, FeedbackSummary]: ...


class InMemoryFeedbackStore:
    def __init__(self) -> None:
        # (run_at, title) -> (model, vote): one dict lookup per vote, O(1)
        self._votes: dict[tuple[datetime, str], tuple[str | None, Vote]] = {}

    def set_vote(
        self, run_at: datetime, title: str, author: str, model: str | None, vote: Vote | None
    ) -> None:
        if vote is None:
            self._votes.pop((run_at, title), None)
        else:
            self._votes[(run_at, title)] = (model, vote)

    def votes(self, run_at: datetime) -> dict[str, Vote]:
        return {t: v for (r, t), (_, v) in self._votes.items() if r == run_at}

    def summary(self) -> FeedbackSummary:
        vs = [v for _, v in self._votes.values()]
        return FeedbackSummary(up=vs.count("up"), down=vs.count("down"))

    def by_model(self) -> dict[str, FeedbackSummary]:
        out: dict[str, FeedbackSummary] = {}
        for model, vote in self._votes.values():
            s = out.setdefault(model or "unknown", FeedbackSummary())
            s.up, s.down = s.up + (vote == "up"), s.down + (vote == "down")
        return out


class PostgresFeedbackStore:
    def __init__(self, url: str) -> None:
        self.url = url  # schema is created by PostgresReadingLog.init_schema

    def set_vote(
        self, run_at: datetime, title: str, author: str, model: str | None, vote: Vote | None
    ) -> None:
        with psycopg.connect(self.url) as conn:
            if vote is None:
                conn.execute(
                    "DELETE FROM pick_feedback WHERE run_at = %s AND title = %s", (run_at, title)
                )
                return
            conn.execute(
                """
                INSERT INTO pick_feedback (run_at, title, author, model, vote)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (run_at, title)
                DO UPDATE SET vote = EXCLUDED.vote, voted_at = now()
                """,
                (run_at, title, author, model, _SCORE[vote]),
            )

    def votes(self, run_at: datetime) -> dict[str, Vote]:
        with psycopg.connect(self.url) as conn:
            rows = conn.execute(
                "SELECT title, vote FROM pick_feedback WHERE run_at = %s", (run_at,)
            ).fetchall()
        return {title: _VOTE[vote] for title, vote in rows}

    def summary(self) -> FeedbackSummary:
        with psycopg.connect(self.url) as conn:
            row = conn.execute(
                "SELECT count(*) FILTER (WHERE vote = 1), count(*) FILTER (WHERE vote = -1) "
                "FROM pick_feedback"
            ).fetchone()
        return FeedbackSummary(up=row[0], down=row[1]) if row else FeedbackSummary()

    def by_model(self) -> dict[str, FeedbackSummary]:
        with psycopg.connect(self.url) as conn:
            rows = conn.execute(
                "SELECT coalesce(model, 'unknown'), count(*) FILTER (WHERE vote = 1), "
                "count(*) FILTER (WHERE vote = -1) FROM pick_feedback GROUP BY 1"
            ).fetchall()
        return {m: FeedbackSummary(up=u, down=d) for m, u, d in rows}
