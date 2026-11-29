"""Remote / international job boards with free public feeds.

Attribution: Remotive, RemoteOK, Himalayas, Jobicy, Arbeitnow, Working Nomads
and We Work Remotely publish these feeds for public use and ask for a link
back. Every job keeps its original board URL so attribution is preserved.

Startup and small-company boards (added 2026-11-28, see "Lessons for every
hunt" in the private OPPORTUNITY_SCOPE.md): Y Combinator's public job pages,
the job ads YC startups post on Hacker News, the Python Software Foundation job
board and Berlin Startup Jobs. Famous names are the most contested openings;
these boards are where small teams post.
"""
from __future__ import annotations

import html
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

import feedparser

from ..http import get
from ..models import Job, clean_text, parse_date

log = logging.getLogger("jobhunt")
Keep = Callable[[str, str], bool]
DESC_LIMIT = 12000


def remotive(searches: list[str], keep: Keep) -> Iterable[Job]:
    seen = set()
    for q in searches:
        data = get("https://remotive.com/api/remote-jobs", params={"search": q, "limit": 100})
        for j in (data or {}).get("jobs", []):
            if j.get("id") in seen:
                continue
            seen.add(j.get("id"))
            title, loc = j.get("title", ""), j.get("candidate_required_location", "") + " (Remote)"
            if keep(title, loc):
                yield Job("remotive", j.get("company_name", ""), title, loc, j.get("url", ""),
                          clean_text(j.get("description"), DESC_LIMIT),
                          parse_date(j.get("publication_date")), True)


def remoteok(_: list[str], keep: Keep) -> Iterable[Job]:
    data = get("https://remoteok.com/api")
    for j in (data or [])[1:]:  # element 0 is the legal notice
        title, loc = j.get("position", ""), (j.get("location") or "Worldwide") + " (Remote)"
        if keep(title, loc):
            yield Job("remoteok", j.get("company", ""), title, loc, j.get("url", ""),
                      clean_text(j.get("description"), DESC_LIMIT), parse_date(j.get("epoch")), True)


def himalayas(searches: list[str], keep: Keep) -> Iterable[Job]:
    seen = set()
    for q in searches:
        data = get("https://himalayas.app/jobs/api/search", params={"q": q, "sort": "recent"})
        for j in (data or {}).get("jobs", []):
            url = j.get("applicationLink") or j.get("guid", "")
            if url in seen:
                continue
            seen.add(url)
            restr = j.get("locationRestrictions") or []
            loc = (", ".join(restr) if restr else "Worldwide") + " (Remote)"
            title = j.get("title", "")
            if keep(title, loc):
                yield Job("himalayas", j.get("companyName", ""), title, loc, url,
                          clean_text(j.get("description") or j.get("excerpt"), DESC_LIMIT),
                          parse_date(j.get("pubDate")), True)


def jobicy(tags: list[str], keep: Keep) -> Iterable[Job]:
    seen = set()
    for tag in tags:
        data = get("https://jobicy.com/api/v2/remote-jobs", params={"count": 50, "tag": tag})
        for j in (data or {}).get("jobs", []):
            if j.get("id") in seen:
                continue
            seen.add(j.get("id"))
            title, loc = j.get("jobTitle", ""), f"{j.get('jobGeo', '')} (Remote)"
            if keep(title, loc):
                yield Job("jobicy", j.get("companyName", ""), title, loc, j.get("url", ""),
                          clean_text(j.get("jobDescription"), DESC_LIMIT), parse_date(j.get("pubDate")), True)


def arbeitnow(_: list[str], keep: Keep, pages: int = 4) -> Iterable[Job]:
    """German board; many listings state visa sponsorship / English-speaking teams."""
    for page in range(1, pages + 1):
        data = get("https://www.arbeitnow.com/api/job-board-api", params={"page": page})
        for j in (data or {}).get("data", []):
            title = j.get("title", "")
            loc = j.get("location", "") + (" (Remote)" if j.get("remote") else "")
            if keep(title, loc):
                yield Job("arbeitnow", j.get("company_name", ""), title, loc, j.get("url", ""),
                          clean_text(j.get("description"), DESC_LIMIT), parse_date(j.get("created_at")),
                          bool(j.get("remote")))


def workingnomads(_: list[str], keep: Keep) -> Iterable[Job]:
    data = get("https://www.workingnomads.com/api/exposed_jobs/")
    for j in data or []:
        title, loc = j.get("title", ""), (j.get("location") or "Anywhere") + " (Remote)"
        if keep(title, loc):
            yield Job("workingnomads", j.get("company_name", ""), title, loc, j.get("url", ""),
                      clean_text(j.get("description"), DESC_LIMIT), parse_date(j.get("pub_date")), True)


WWR_FEEDS = [
    "https://weworkremotely.com/categories/remote-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss",
]


def weworkremotely(_: list[str], keep: Keep) -> Iterable[Job]:
    for feed_url in WWR_FEEDS:
        text = get(feed_url, as_json=False)
        if not text:
            continue
        for e in feedparser.parse(text).entries:
            # WWR titles look like "Company: Role"
            company, _, title = (e.get("title", "")).partition(": ")
            if not title:
                company, title = "", company
            loc = (e.get("region") or "Anywhere") + " (Remote)"
            if keep(title, loc):
                yield Job("weworkremotely", company, title, loc, e.get("link", ""),
                          clean_text(e.get("summary"), DESC_LIMIT), parse_date(e.get("published")), True)


# ------------------------------------------------ startup and small-company boards

def _entries(url: str) -> list:
    text = get(url, as_json=False)
    return feedparser.parse(text).entries if text else []


_SUFFIX = re.compile(r"^(inc|llc|ltd|gmbh|corp|co|plc|s\.?a|b\.?v)\.?$", re.I)


def pythonjobs(_: list[str], keep: Keep) -> Iterable[Job]:
    """Python Software Foundation job board: small firms, labs and non-profits, many remote worldwide.

    Titles read "Role, Company"; the first line of each description is the location.
    """
    for e in _entries("https://www.python.org/jobs/feed/rss/"):
        parts = [p.strip() for p in e.get("title", "").split(", ")]
        while len(parts) > 2 and _SUFFIX.match(parts[-1]):
            parts[-2:] = [f"{parts[-2]}, {parts[-1]}"]
        title, company = (", ".join(parts[:-1]), parts[-1]) if len(parts) > 1 else (parts[0], "")
        raw = e.get("summary", "")
        loc = clean_text(raw.split("\n", 1)[0])[:160]
        if keep(title, loc):
            yield Job("pythonjobs", company, title, loc, e.get("link", ""), clean_text(raw, DESC_LIMIT),
                      parse_date(e.get("published")), bool(re.search(r"remote", loc, re.I)) or None)


BSJ_FEEDS = ["https://berlinstartupjobs.com/engineering/feed/"]


def berlinstartupjobs(_: list[str], keep: Keep) -> Iterable[Job]:
    """Berlin Startup Jobs: early-stage startups, mostly English-speaking teams, EU Blue Card market.

    Titles read "Role // Company". The feed text is a short teaser; the posting check
    before email opens the full page.
    """
    for feed_url in BSJ_FEEDS:
        for e in _entries(feed_url):
            title, _, company = e.get("title", "").partition(" // ")
            loc = "Berlin, Germany"
            if keep(title, loc):
                yield Job("berlinstartupjobs", company.strip(), title.strip(), loc, e.get("link", ""),
                          clean_text(e.get("summary"), DESC_LIMIT), parse_date(e.get("published")))


_HN_COMPANY = re.compile(r"^(.*?)\s*\((?:YC\s*)?[A-Z]\d{2}\)", re.I)
_HN_WHERE = re.compile(r"\b(?:in|from)\s+((?:[A-Z][\w.'-]*[ ,/&]*){1,4})\s*$")
_HN_GENERIC = re.compile(r"\bis hiring\.?\s*$", re.I)


def hnjobs(_: list[str], keep: Keep, days: int = 30) -> Iterable[Job]:
    """Job ads that YC startups post on Hacker News (news.ycombinator.com/jobs), last `days` days.

    One small Algolia request. Titles look like "Acme (YC W24) is hiring ML engineers in London";
    when a title only says "is hiring", the start of the ad text decides relevance.
    """
    since = int(time.time()) - days * 86400
    data = get("https://hn.algolia.com/api/v1/search_by_date",
               params={"tags": "job", "hitsPerPage": 100, "numericFilters": f"created_at_i>{since}"})
    for h in (data or {}).get("hits", []):
        title = clean_text(h.get("title"))
        text = clean_text(h.get("job_text") or h.get("story_text"))
        m = _HN_COMPANY.match(title)
        where = _HN_WHERE.search(title)
        loc = where.group(1).strip(" ,/&") if where else ""
        if re.search(r"\bremote\b", f"{title} {text}", re.I):
            loc = f"{loc} (Remote)".strip()
        probe = f"{title} {text[:200]}" if _HN_GENERIC.search(title) else title
        if not keep(probe, loc):
            continue
        yield Job("hnjobs", m.group(1).strip() if m else "HN startup", title[:160], loc or "See listing",
                  h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}",
                  text[:DESC_LIMIT], parse_date(h.get("created_at_i")))


_AGO = re.compile(r"(\d+)?\s*(minute|hour|day|week|month|year)", re.I)
_AGO_DAYS = {"minute": 0, "hour": 0, "day": 1, "week": 7, "month": 30, "year": 365}
YC_VISA = {
    "Will sponsor": "Visa sponsorship: the company will sponsor a visa.",
    "US citizenship/visa not required": "US citizenship or a US visa is not required.",
}


def _ago(text: str | None) -> datetime | None:
    """'about 2 months', '11 days', 'over 1 year' -> an approximate datetime."""
    m = _AGO.search(text or "")
    if not m:
        return None
    return datetime.now(timezone.utc) - timedelta(days=int(m.group(1) or 1) * _AGO_DAYS[m.group(2).lower()])


def ycombinator(paths: list[str], keep: Keep) -> Iterable[Job]:
    """Y Combinator startup jobs: the public, no-login pages behind Work at a Startup.

    Each page (ycombinator.com/jobs/role/<path>) embeds its job list as JSON, about 35 KB
    compressed. YC states each company's visa stance; "US citizen/visa only" roles are
    dropped here because the candidate needs sponsorship or remote work open to him.
    """
    seen = set()
    for path in paths:
        page = get(f"https://www.ycombinator.com/jobs/role/{path.strip('/')}", as_json=False)
        m = re.search(r'data-page="([^"]+)"', page or "")
        rows = []
        if m:
            try:
                rows = json.loads(html.unescape(m.group(1)))["props"].get("jobPostings") or []
            except (ValueError, KeyError, TypeError):
                pass
        if not rows:
            log.info("  ycombinator %s: no job data", path)
        for j in rows:
            if j.get("id") in seen or j.get("visa") == "US citizen/visa only":
                continue
            seen.add(j.get("id"))
            title, loc = (j.get("title") or "").strip(), j.get("location") or "See listing"
            if not keep(title, loc):
                continue
            co = j.get("companyName") or ""
            batch = f" (YC {j['companyBatchName']})" if j.get("companyBatchName") else ""
            exp = j.get("minExperience")
            desc = " ".join(filter(None, [
                f"{co}{batch}: {j.get('companyOneLiner') or ''}.",
                f"{j.get('type') or ''} {j.get('roleSpecificType') or j.get('prettyRole') or ''} role at a Y Combinator startup.",
                (f"Minimum experience: {exp} of experience." if exp[:1].isdigit() else f"Experience: {exp}.") if exp else "",
                YC_VISA.get(j.get("visa") or "", f"Visa: {j.get('visa')}." if j.get("visa") else ""),
                f"Salary: {j['salaryRange']}." if j.get("salaryRange") else "",
                f"Equity: {j['equityRange']}." if j.get("equityRange") else "",
                f"Skills: {', '.join(s.get('name', '') if isinstance(s, dict) else str(s) for s in j.get('skills') or [])}." if j.get("skills") else "",
                f"Posted {j.get('createdAt')} ago; company last active {j.get('lastActive')} ago." if j.get("createdAt") else "",
            ]))
            # Many YC roles stay open for months: the company's last activity is the freshness signal.
            posted = max(filter(None, [_ago(j.get("createdAt")), _ago(j.get("lastActive"))]), default=None)
            yield Job("ycombinator", co, title, loc, "https://www.ycombinator.com" + (j.get("url") or ""),
                      clean_text(desc, DESC_LIMIT), posted, bool(re.search(r"remote", loc, re.I)) or None)


# The config.yaml key under `boards` that holds each board's argument list (default "searches").
ARG_KEYS = {"jobicy": "tags", "ycombinator": "yc_paths"}


BOARDS = {
    "remotive": remotive,
    "remoteok": remoteok,
    "himalayas": himalayas,
    "jobicy": jobicy,
    "arbeitnow": arbeitnow,
    "workingnomads": workingnomads,
    "weworkremotely": weworkremotely,
    "ycombinator": ycombinator,
    "hnjobs": hnjobs,
    "pythonjobs": pythonjobs,
    "berlinstartupjobs": berlinstartupjobs,
}
