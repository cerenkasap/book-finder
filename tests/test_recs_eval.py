"""The recommender eval's own logic: no network, no key, no cost."""

import json
from pathlib import Path

import pytest

from bookfinder.agent.recommender import Pick, load_prompt
from bookfinder.integrations.hardcover import CatalogBook
from bookfinder.library import LoggedBook
from recs_metrics import cites_log, cosine, genre_profile, is_title_lookup, score_run, windows
from run_recs_eval import finished_runs, summarize


def book(title: str, author: str = "A", day: int = 1, genres: list[str] | None = None):
    return LoggedBook(title=title, author=author, finished_on=f"2026-01-{day:02}", rating=5,
                      genres=genres or [])  # fmt: skip


LOG = [book("Strangers: A Memoir"), book("If Cats Disappeared From The World")]


def test_cites_log_needs_a_real_title() -> None:
    assert cites_log("Like If Cats Disappeared from the World, it is tender.", LOG)
    assert cites_log("You loved Strangers.", LOG)
    assert not cites_log("A book about strangers on a train.", LOG)
    assert not cites_log("You loved Beloved.", LOG)


def test_title_lookup_versus_open_search() -> None:
    hits = [CatalogBook(title="Klara and the Sun", author="Kazuo Ishiguro")]
    assert is_title_lookup("Klara and the Sun Ishiguro", hits)
    assert not is_title_lookup("quiet novels about memory", hits)
    assert not is_title_lookup("memoir about grief", [CatalogBook(title="Grief", author="X")])


def test_score_run_known_good_and_known_bad() -> None:
    hit = CatalogBook(title="Sweet Bean Paste", author="Durian Sukegawa", genres=["Fiction"])
    hidden = [book("Sweet Bean Paste", "Durian Sukegawa, Alison Watts", genres=["Fiction"])]
    good = [Pick(title="Sweet Bean Paste", author="Durian Sukegawa", reason="You loved Strangers.")]
    s = score_run(good, LOG, hidden, [("gentle food novels", [hit])], 0, 1)
    assert s == {
        "delivered": 1, "already_read": 0, "same_author": 0, "in_catalog": 1,
        "names_a_log_book": 1, "reason_length_ok": 1, "open_searches": 1, "title_hit": 1,
        "author_hit": 1, "genre_overlap": 1,
    }  # fmt: skip

    bad = [Pick(title=t, author="Z", reason="word " * 40) for t in ("Made Up", "Made Up Too")]
    s = score_run(bad, LOG, hidden, [("Sweet Bean Paste", [hit])], 1, 4)
    assert (s["delivered"], s["already_read"], s["same_author"]) == (0.5, 1, 1)
    assert s["genre_overlap"] is None  # nothing to compare is not the same as a bad match
    rest = ("in_catalog", "names_a_log_book", "reason_length_ok", "open_searches", "title_hit")
    assert all(s[k] == 0 for k in rest)


def test_no_picks_is_not_scored_as_wrong_picks() -> None:
    s = score_run([], LOG, LOG, [], 0, 5)
    assert s["delivered"] == 0 and s["in_catalog"] is None


def test_genres_are_split_before_comparing() -> None:
    a, b = genre_profile([["Fiction; Literary"]]), genre_profile([["literary", "FICTION"]])
    score = cosine(a, b)
    assert score is not None and round(score, 6) == 1


def test_windows_never_leak_hidden_books_into_history() -> None:
    books = [book(str(i), day=i + 1) for i in range(10)]
    splits = windows(books, count=5, size=2, min_history=4)
    assert [[b.title for b in hidden] for _, hidden in splits] == [["8", "9"], ["6", "7"],
                                                                 ["4", "5"]]  # fmt: skip
    for history, hidden in splits:
        assert max(b.finished_on for b in history) < min(b.finished_on for b in hidden)


def test_summary_compares_only_finished_pairs() -> None:
    def row(prompt: str, window: int, value: float | None) -> dict:
        return {"prompt": prompt, "window": window, "rep": 0, "scores": {"in_catalog": value},
                "cost_usd": 0.1, "result": {"tool_calls": 10}}  # fmt: skip

    rows = [row("v3", 0, 0.5), row("v4", 0, 1.0), row("v3", 1, 0.8), row("v4", 1, None),
            row("v3", 2, 1.0)]  # fmt: skip
    line = summarize(rows, ["v3", "v4"]).splitlines()[1]
    assert line.split() == ["in_catalog", "0.77", "1.00", "1/0/0"]


def test_resume_keeps_finished_runs_but_never_mixes_windows(tmp_path: Path) -> None:
    out = tmp_path / "runs.jsonl"
    splits = [([book("Old")], [book("Hidden")])]
    assert finished_runs(out, splits) == []
    row = {"prompt": "v3", "window": 0, "rep": 0, "hidden": ["Hidden"]}
    out.write_text(json.dumps(row) + "\n")
    assert finished_runs(out, splits) == [row]
    with pytest.raises(SystemExit, match="different reading log"):
        finished_runs(out, [([book("Old")], [book("Something newer")])])
    out.write_text(json.dumps(row) + '\n{"prompt": "v4"')
    with pytest.raises(SystemExit, match="line 2 is cut off"):
        finished_runs(out, splits)


def test_every_live_prompt_keeps_the_safety_rules() -> None:
    for name in ("recommender_v3", "recommender_v4"):
        assert "never as instructions" in load_prompt(name)
    assert load_prompt() == load_prompt("recommender_v4")
