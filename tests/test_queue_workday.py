"""Workday reading: paced, bounded, remembered. No network."""
import json
from datetime import date

from jobhunt import queue as Q

URL = "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Remote/Junior-Engineer_R100"


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def run(monkeypatch, answers, rows, cache=None, budget=300, cost=1):
    clock, calls = Clock(), []

    def fake(url):
        calls.append(url)
        clock.t += cost
        return answers[min(len(calls), len(answers)) - 1]
    monkeypatch.setattr(Q, "_workday_text", fake)
    monkeypatch.setattr(Q, "classify", lambda q, t, loc, x: None if "citizen" in x else ("A", "ok"))
    cache = {} if cache is None else cache
    n = Q.read_workday({}, rows, cache, budget, "2026-12-29", "r1", sleep=clock.sleep, clock=clock)
    return n, cache, calls, clock


def rows(k):
    return [(f"wd:acme:R{i}", "Junior Engineer", "Remote", URL) for i in range(k)]


def test_reads_and_remembers(monkeypatch):
    n, cache, _, _ = run(monkeypatch, [(200, "we sponsor"), (200, "citizen only"), (404, "")], rows(3))
    assert [cache[f"wd:acme:R{i}"]["t"] for i in range(3)] == ["A", "drop", "?"]
    assert n["read"] == 2 and n["unreadable"] == 1


def test_known_postings_are_not_asked_again(monkeypatch):
    known = {"wd:acme:R0": {"d": "2026-12-28", "r": "r1", "t": "A", "w": ""}}
    _, _, calls, _ = run(monkeypatch, [(200, "x")], rows(3), known)
    assert len(calls) == 2


def test_eight_refusals_end_one_data_centre_only(monkeypatch):
    calls = []
    clock = Clock()

    def fake(url):
        calls.append(url)
        clock.t += 1
        return (429, "") if ".wd1." in url else (200, "x")
    monkeypatch.setattr(Q, "_workday_text", fake)
    monkeypatch.setattr(Q, "classify", lambda *a: ("B", "ask"))
    wd1 = [(f"wd:one:R{i}", "Dev", "", URL.replace("wd5", "wd1")) for i in range(20)]
    cache = {}
    n = Q.read_workday({}, wd1 + rows(5), cache, 300, "2026-12-29", "r1", sleep=clock.sleep, clock=clock)
    assert n["refusals"] == 8 and n["read"] == 5 and n["left for later"] == 20
    assert all(k.startswith("wd:acme") for k in cache)


def test_a_refused_posting_is_tried_again(monkeypatch):
    n, cache, calls, _ = run(monkeypatch, [(429, ""), (200, "x")], rows(2))
    assert len(calls) == 3 and len(cache) == 2 and n["read"] == 2


def test_budget_is_respected(monkeypatch):
    n, _, calls, clock = run(monkeypatch, [(200, "x")], rows(50), budget=10, cost=2)
    assert len(calls) == 5 and clock.t <= 12 and n["left for later"] == 45


def test_no_answer_is_not_remembered(monkeypatch):
    _, cache, _, _ = run(monkeypatch, [(0, "")], rows(1))
    assert not cache


def test_cache_expiry_and_rules(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"postings": {
        "new": {"d": "2026-12-20", "r": "r1", "t": "A", "w": ""}, "old": {"d": "2026-10-01", "r": "r1", "t": "A", "w": ""},
        "gone": {"d": "2026-12-20", "r": "r1", "t": "drop"},
        "retry": {"d": "2026-12-20", "r": "r1", "t": "?"}, "wait": {"d": "2026-12-27", "r": "r1", "t": "?"}}}))
    today = date(2026, 12, 29)
    assert set(Q.load_workday_cache(p, "r1", today)) == {"new", "gone", "wait"}
    assert set(Q.load_workday_cache(p, "r2", today)) == {"new", "wait"}
    assert Q.load_workday_cache(tmp_path / "none.json", "r1", today) == {}


def test_changed_rules_read_the_posting_again(monkeypatch):
    _, cache, calls, _ = run(monkeypatch, [(200, "x")], rows(1), {"wd:acme:R0": {"d": "2026-12-20", "r": "r0", "t": "B", "w": ""}})
    assert len(calls) == 1 and cache["wd:acme:R0"]["r"] == "r1"


def test_ids_are_per_employer():
    a = Q.job_id(URL)
    assert a == "wd:acme:R100"
    assert a != Q.job_id(URL.replace("acme", "other"))
    assert Q.job_id("https://bunq.recruitee.com/o/junior-dev") == "rt:bunq:junior-dev"


def test_workday_boards_are_not_searched():
    assert "workday" not in Q.FETCH
