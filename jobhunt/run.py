"""Entry point: python -m jobhunt.run  (run from the search/ folder).

Pipeline: fetch every source -> dedupe -> hard filters -> heuristic score ->
free LLM review of the shortlist -> rank -> tracker + email top 2-3.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import logging
import os
import re
from collections import Counter, defaultdict
from datetime import date
from itertools import zip_longest
from pathlib import Path

import yaml

from . import emailer, tracker, verify, watchlist
from .filters import Filters
from .llm import Scorer
from .models import Job
from .sources import ats, boards, feeds, gigs, jobspy_src
from .store import Store

HERE = Path(__file__).resolve().parents[1]
log = logging.getLogger("jobhunt")


def collect(cfg: dict, f: Filters, use_jobspy: bool) -> list[Job]:
    keep = f.keep
    tasks = []
    for board, companies in cfg["companies"].items():
        fetch = ats.FETCHERS[board]
        for slug, name in companies.items():
            tasks.append((f"{board}:{slug}", lambda fetch=fetch, slug=slug, name=name: list(fetch(slug, name, keep))))
    tasks.append(("amazon", lambda: list(ats.amazon(cfg["amazon_queries"], keep))))
    for name, fn in boards.BOARDS.items():
        if name in cfg["boards"]["enabled"]:
            args = cfg["boards"].get(boards.ARG_KEYS.get(name, "searches"), [])
            tasks.append((name, lambda fn=fn, args=args: list(fn(args, keep))))
    tasks.append(("opportunity-rss", lambda: list(feeds.rss(cfg["opportunity_feeds"]["feeds"], f.keep_feed))))
    tasks.append(("hackernews", lambda: list(feeds.hackernews(keep))))

    for name, opts in ((cfg.get("gigs") or {}).get("platforms") or {}).items():
        fn, code = gigs.PLATFORMS[name], cfg["gigs"]["home_code"]
        tasks.append((name, lambda fn=fn, code=code, note=(opts or {}).get("note", ""): list(fn(f.keep_gig, code, note))))

    jobs: list[Job] = []
    per_source: Counter = Counter()
    with cf.ThreadPoolExecutor(max_workers=cfg["run"]["workers"]) as ex:
        futs = {ex.submit(fn): name for name, fn in tasks}
        for fut in cf.as_completed(futs):
            name = futs[fut]
            try:
                got = fut.result()
            except Exception as e:
                log.warning("  %s failed: %s", name, str(e)[:150])
                continue
            per_source[name.split(":")[0]] += len(got)
            jobs.extend(got)
    if use_jobspy:
        js = cfg["jobspy"]
        got = list(jobspy_src.jobspy(js["queries"], keep, js["hours_old"],
                                     js.get("pause_seconds", 30), js.get("max_blocked_in_a_row", 3)))
        per_source["jobspy"] += len(got)
        jobs.extend(got)
    log.info("Fetched %d candidate postings: %s", len(jobs), dict(per_source))
    return jobs


CV_GUESS = [("robotics", r"robot|embedded|firmware|\biot\b|edge"),
            ("ml", r"\bai\b|\bml\b|machine learning|\bllm|genai|generative|nlp|deep learning|computer vision|data scien"),
            ("data", r"\bdata\b|analytics|\betl\b|\bbi\b")]


def guess_cv(title: str) -> str:
    """CV choice from the title alone, used when no AI review was possible."""
    return next((cv for cv, rx in CV_GUESS if re.search(rx, title, re.I)), "software")


def heuristic_llm(job: Job, small: bool = False) -> dict:
    """Fallback verdict when no free LLM quota is left."""
    # Capped at 6 so keyword-only matches never outrank AI-reviewed ones.
    s = max(0, min(6, round(2 + job.pre_score / 2)))
    return {
        "score": s, "status": "STRETCH" if s >= 5 else "SKIP", "gates": {}, "cv_profile": guess_cv(job.title),
        "work_type": "contract" if job.kind == "contract" else "unclear",
        "org_size": "small" if small else "unknown",
        "role_summary": job.title, "why_fit": "Keyword match only: no AI review this run (add a free GEMINI_API_KEY secret, see HUMAN_TASKS.md).",
        "prerequisites_blockers": "Check listing", "gaps": "Not assessed", "cover_note": "",
        "deadline": job.deadline or "Rolling", "model": "heuristic",
    }


def rank_value(job: Job, bonus: dict | None = None, size_bonus: dict | None = None) -> float:
    l = job.llm or {}
    status_bonus = {"APPLY": 6, "STRETCH": 0, "WATCH": -8, "SKIP": -40}.get(l.get("status"), -40)
    fails = sum(1 for v in (l.get("gates") or {}).values() if v == "fail")
    age = job.age_days()
    fresh = 2 if age is not None and age <= 3 else (1 if age is not None and age <= 10 else 0)
    # Startups and small firms are less contested: a small nudge that only breaks near-ties.
    size = (size_bonus or {}).get(str(l.get("org_size", "unknown")).lower(), 0)
    return (l.get("score", 0) * 10 + status_bonus - 8 * fails + job.pre_score + fresh
            + (bonus or {}).get(l.get("work_type"), 0) + size)


def reserve(pool: list[Job], n: int, want: int, pred) -> list[Job]:
    """The best n of pool (already sorted best first), holding at least `want` seats for jobs
    that satisfy pred when the pool has that many. The lowest-ranked other jobs make room."""
    top = pool[:n]
    short = min(want, n) - sum(1 for j in top if pred(j))
    extra = [j for j in pool[n:] if pred(j)][: max(0, short)]
    if not extra:
        return top
    drop: set[int] = set()
    for j in reversed(top):
        if len(drop) == len(extra):
            break
        if not pred(j):
            drop.add(id(j))
    return sorted([j for j in top if id(j) not in drop] + extra, key=lambda j: j.pre_score, reverse=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="no email, no tracker/state writes")
    ap.add_argument("--no-jobspy", action="store_true")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--max-llm", type=int, default=None)
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(message)s")
    for noisy in ("urllib3", "JobSpy", "jobspy"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    cfg = yaml.safe_load((HERE / "config.yaml").read_text(encoding="utf-8"))
    profile = (HERE / "profile.md").read_text(encoding="utf-8")
    emailer.set_cv_files(cfg.get("email", {}).get("cv_files"))
    emailer.set_cv_base(cfg.get("email", {}).get("cv_base_url"))
    home = cfg["run"].get("home_country", "home country")
    emailer.set_home(home)
    f = Filters(cfg)
    store = Store(HERE / "state" / "seen.json")
    run = cfg["run"]

    # 1. Fetch and dedupe
    raw = collect(cfg, f, use_jobspy=cfg["jobspy"]["enabled"] and not a.no_jobspy)
    # Gig platforms get one card each (see gigs.summarize), not a review per listing: Ryan signs
    # up and takes their assessments once, and they email him when a project matches.
    plat_cfg = (cfg.get("gigs") or {}).get("platforms") or {}
    plat_jobs = [j for j in raw if j.source in plat_cfg and not f.hard_reject(j)]
    for j in plat_jobs:
        j.kind = "contract"
        j.pre_score = f.pre_score(j)
    raw = [j for j in raw if j.source not in plat_cfg]
    platforms = [gigs.summarize(n, o or {}, plat_jobs, lambda j: j.pre_score)
                 for n, o in plat_cfg.items() if not (o or {}).get("signed_up")]
    fresh, keys, fps = [], set(), set()
    for j in raw:
        if j.key in keys or j.fingerprint in fps or store.seen(j):
            continue
        keys.add(j.key)
        fps.add(j.fingerprint)
        fresh.append(j)

    # 2. Hard filters + heuristic score
    survivors, archived, rejected = [], [], Counter()
    for j in fresh:
        j.kind = "contract" if f.is_gig(j) else ""
        why = f.hard_reject(j)
        if why:
            rejected[why] += 1
            if not a.dry_run:
                store.record(j, rejected=why)
            continue
        j.pre_score = f.pre_score(j)
        if f.archive_only(j):
            archived.append(j)
            if not a.dry_run:
                store.record(j, rejected="archived: home country")
            continue
        survivors.append(j)
    survivors.sort(key=lambda j: j.pre_score, reverse=True)

    # 3. Shortlist (diverse: max N per company), then LLM review
    per_co: defaultdict = defaultdict(int)
    lanes: dict[str, list[Job]] = {"": [], "contract": []}
    for j in survivors:
        if j.pre_score < run["min_pre_score"]:
            break
        cap = run.get("max_per_gig_platform", 8) if j.kind == "contract" else run["max_per_company"]
        if per_co[j.company.lower()] >= cap:
            continue
        per_co[j.company.lower()] += 1
        lanes[j.kind].append(j)
    max_calls = a.max_llm if a.max_llm is not None else run["max_llm_calls"]
    room = max(max_calls, run["min_shortlist"])
    n_gigs = min(len(lanes["contract"]), max(run.get("gig_llm_calls", 0), room - len(lanes[""])), room)
    # Alternate the lanes so that running out of AI quota cannot starve one of them.
    gig_q = lanes["contract"][:n_gigs]
    # Famous companies post many roles with long, keyword-rich descriptions; keep seats for small ones.
    job_q = reserve(lanes[""], room - n_gigs, run.get("small_org_slots", 0), f.small_org)
    shortlist = [j for pair in zip_longest(job_q, gig_q) for j in pair if j]
    log.info("New: %d | rejected: %s | survivors: %d | shortlist: %d (startup or small company: %d)", len(fresh),
             dict(rejected), len(survivors), len(shortlist), sum(1 for j in shortlist if f.small_org(j)))

    scorer = None if a.no_llm else Scorer(profile, max_calls)
    scored = []
    for i, j in enumerate(shortlist, 1):
        verdict = scorer.score(j) if scorer and scorer.available else None
        j.llm = verdict or heuristic_llm(j, f.small_org(j))
        log.info("  [%d/%d] %s/10 %-8s %s | %s", i, len(shortlist), j.llm["score"], j.llm["status"], j.company[:24], j.title[:60])
        scored.append(j)
        if not a.dry_run:
            store.record(j, rejected="llm-skip" if j.llm["status"] == "SKIP" else None)

    # 4. Rank new + backlog (good jobs from earlier runs not yet emailed)
    pool = {j.key: j for j in scored}
    for j in store.backlog(run["backlog_days"]):
        if not f.blocked(j) and not f.archive_only(j):
            pool.setdefault(j.key, j)
    ranked = sorted(
        (j for j in pool.values() if (j.llm or {}).get("status") in {"APPLY", "STRETCH"}),
        key=lambda j: rank_value(j, run.get("work_type_bonus"), run.get("org_size_bonus")), reverse=True,
    )
    def gig(j: Job) -> bool:
        return f.is_gig(j) or (j.llm or {}).get("work_type") == "contract"

    excluded: list[Job] = []
    # 4b. Open the real posting of the best matches and drop any the candidate cannot apply to
    if scorer and scorer.providers:
        able = [j for j in ranked if j.llm["score"] >= run["pick_floor_score"]]
        top = ([j for j in able if not gig(j)][: run.get("verify_max", 10)]
               + [j for j in able if gig(j)][: run.get("verify_max_gigs", 6)])
        verify.check(top, scorer, candidate=profile.strip().splitlines()[0], home=home)
        for j in top:
            if j.key in store.jobs and not a.dry_run:
                store.mark(j.key, llm=j.llm, **({"rejected": "not eligible from home country"} if verify.excluded(j) else {}))
        excluded = [j for j in top if verify.excluded(j)]
        ranked = [j for j in ranked if not verify.excluded(j)]
    ng_rx = re.compile("|".join(f"(?:{p})" for p in (cfg.get("queue") or {}).get("newgrad_titles") or []) or r"(?!x)x", re.I)

    def choose(pool: list[Job], most: int, least: int, newgrad_slots: int = 0) -> list[Job]:
        able = [j for j in pool if j.llm["score"] >= run["pick_min_score"]]
        # New grad season: hold seats for new grad / graduate titles, in rank order, when enough qualify.
        held = [j for j in able if ng_rx.search(j.title)][: min(newgrad_slots, most)]
        rest = [j for j in able if j not in held][: most - len(held)]
        out = sorted(held + rest, key=able.index)
        if len(out) < least:  # never send fewer than this if anything decent exists
            extra = [j for j in pool if j not in out and j.llm["score"] >= run["pick_floor_score"]]
            out += extra[: least - len(out)]
        return out

    job_picks = choose([j for j in ranked if not gig(j)], run["picks_max"], run["picks_min"], run.get("newgrad_slots", 0))
    gig_picks = choose([j for j in ranked if gig(j)], run.get("gig_picks_max", 3), run.get("gig_picks_min", 0))
    picks = job_picks + gig_picks
    runners = [j for j in ranked if j not in picks and j.llm["score"] >= run["tracker_min_score"]][: run["runners_up_max"]]
    watch_found = [j for j in scored if j.llm.get("status") == "WATCH" and j.llm["score"] >= run["tracker_min_score"]]

    # 5. Watchlist programmes
    watched = [w for w in cfg["watchlist"] if not w.get("archive")]
    alerts = watchlist.check(watched, store.data["watch"], raw)
    programmes = [a for a in alerts if a.get("silent")]  # results from the silent Ghana programmes
    alerts = [a for a in alerts if not a.get("silent")]
    log.info("Silent programmes checked: %d | results: %d", sum(1 for w in watched if w.get("silent")), len(programmes))

    stats = {
        "fetched": len(raw), "new": len(fresh), "reviewed": len(scored), "archived": len(archived),
        "LLM": ",".join(sorted({(j.llm or {}).get("model", "?") for j in scored})) or "none",
    }
    subject, html_body, md = emailer.build(job_picks, runners, alerts, stats, excluded, gig_picks, programmes, platforms)
    print("\n" + md)
    if a.dry_run:
        log.info("Dry run: nothing written or sent.")
        return

    # 6. Tracker, digest file, email, state
    today = date.today().isoformat()
    sent = False
    if picks or alerts or excluded or programmes:
        try:
            sent = emailer.send(subject, html_body, md, os.environ.get("ALERT_TO") or cfg["email"]["to"])
        except Exception as e:
            log.error("Email failed: %s", e)
        if programmes and not sent:
            for a in programmes:  # a result must not be lost: report it again next run
                watchlist.rearm(store.data["watch"], a)
    for i, j in enumerate(picks, 1):
        tracker.add_job(j, f"TOP PICK #{i} ({'emailed' if sent else 'found'} {today}): tailor CV and apply")
        # Only an actually-sent email retires a pick; otherwise it stays in the backlog.
        store.mark(j.key, tracked=True, **({"emailed": today} if sent else {}))
    for j in runners + watch_found:
        if tracker.add_job(j, "Auto-found: review and apply" if j not in watch_found else "Talent pool / future intake: register"):
            store.mark(j.key, tracked=True)
    for p in platforms:
        tracker.add_platform(p["name"], p["signup_url"], p["how"], p["note"])
    reported = {a["posting_key"] for a in programmes if a.get("posting_key")}
    for j in archived:
        if j.pre_score >= run["min_pre_score"] and j.key not in reported:
            j.llm = {**heuristic_llm(j), "status": "ARCHIVED", "work_type": "home"}
            tracker.add_job(j, "Archived: home country role, not a priority now")
    for w in watched:
        silent = w.get("silent")
        tracker.add_watch(w["name"], w["url"], w.get("expected_open", "TBD"), w.get("cv_profile", "software"), w.get("note", ""),
                          "ARCHIVED" if silent else "WATCH", "home" if silent else "")
    for a in programmes:
        what = "applications open" if a["kind"] == "open" else f"posting {a['link']}"
        tracker.flip_to_apply(a["name"], a["url"], f"Result {today}: {what}. Apply with the CV in CV_File")

    digest_dir = HERE / "digests"
    digest_dir.mkdir(exist_ok=True)
    (digest_dir / f"{today}.md").write_text(md, encoding="utf-8")
    store.save()
    log.info("Done. Picks: %d | runners-up: %d | watch alerts: %d", len(picks), len(runners), len(alerts))


if __name__ == "__main__":
    main()
