"""Watches named programmes (graduate schemes, fellowships) that have no job feed.

Each run fetches the programme page, looks for 'applications open' wording,
and flags programmes whose expected opening month is close.

Entries marked `silent: true` are checked on every run but never send a calendar
reminder or a "page changed" alert. They produce a result only when the page newly
shows applications open, or when a real posting from that organisation (a source
the hunt already reads) has an early-career title in Ghana or Africa.
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import date
from urllib.parse import urljoin

from .http import get
from .models import clean_text

log = logging.getLogger("jobhunt")

OPEN_RE = re.compile(
    r"applications? (?:are |is )?(?:now )?open|apply now|now accepting|accepting applications|"
    r"application (?:portal|window) (?:is )?open|submit your application",
    re.I,
)
CLOSED_RE = re.compile(
    r"applications? (?:are |have |has )?(?:now )?closed|not (?:currently )?accepting|"
    r"(?:will|to) open (?:in|on)|opens? (?:in|on) |register your interest|join our talent",
    re.I,
)


# A posting counts for a silent programme when its title reads as an early-career role.
EARLY_RE = re.compile(
    r"graduate|new.?grad|trainee|early.?career|entry.?level|junior|apprentice|future leaders|campus|school leaver",
    re.I,
)
WATCH_LOC_RE = re.compile(r"ghana|\baccra\b|kumasi|\btema\b|takoradi|west africa|\bafrica\b", re.I)
# Industry employers (gold, oil) also count for technical roles, since the aim is a tech job in those industries.
TECH_RE = re.compile(
    r"software|developer|programmer|\bdata\b|\bit\b|\bict\b|digital|analytics|automation|cyber|machine learning|\bai\b|"
    r"scada|information (?:system|technology)|systems? analyst",
    re.I,
)
LINK_RE = re.compile(r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
SEEN_POSTINGS_KEPT = 200
COUNT_RE = re.compile(r"^(.*?)\s*\((\d+)\)\s*$")


def months_until(ym: str) -> int | None:
    m = re.match(r"(\d{4})-(\d{1,2})", ym or "")
    if not m:
        return None
    t = date.today()
    return (int(m.group(1)) - t.year) * 12 + int(m.group(2)) - t.month


def open_quote(text: str, width: int = 160) -> str:
    """The sentence around the first 'applications open' wording, as the page words it."""
    m = OPEN_RE.search(text)
    if not m:
        return ""
    lo = max([text.rfind(c, 0, m.start()) for c in ".!?|"] + [m.start() - width]) + 1
    ends = [e for e in (text.find(c, m.end()) for c in ".!?|") if e != -1]
    hi = min(ends + [m.end() + width]) if ends else m.end() + width
    return text[lo:hi + 1].strip()


def company_rx(it: dict) -> re.Pattern:
    """Matches the organisation as a posting names it: `company_match`, else the name before the colon."""
    return re.compile(it.get("company_match") or rf"\b{re.escape(it['name'].split(':')[0].strip())}\b", re.I)


def role_ok(it: dict, title: str) -> bool:
    """Early-career title, or a technical one when the entry is an industry employer (`match_tech: true`)."""
    return bool(EARLY_RE.search(title) or (it.get("match_tech") and TECH_RE.search(title)))


def posting_results(it: dict, prev: dict, jobs: list) -> list[dict]:
    """Early-career postings from this organisation that were not reported before."""
    rx, seen, out = company_rx(it), prev.setdefault("posting_alerted", []), []
    for j in jobs:
        if j.key in seen or not rx.search(j.company or "") or not role_ok(it, j.title)                 or not WATCH_LOC_RE.search(j.location or ""):
            continue
        seen.append(j.key)
        out.append({**it, "kind": "posting", "silent": True, "link": j.url, "posting_key": j.key,
                    "quote": f"{j.title} ({j.location})",
                    "detail": f"New early-career posting from {j.company}: {j.title}."})
    del seen[:-SEEN_POSTINGS_KEPT]
    return out


def listing_results(it: dict, prev: dict, html: str, first: bool) -> list[dict]:
    """New jobs on an employer's own job-list page (a portal no source reads). The first read only
    records what is already listed, so an existing backlog is not sent as a result."""
    page, seen, out = it["url"], prev.setdefault("posting_alerted", []), []
    link_rx = re.compile(it.get("link_match", "/jobs?/"), re.I)
    for href, label in LINK_RE.findall(html):
        title, link = clean_text(label), urljoin(page, clean_text(href))
        key = link.split("?")[0]
        if not title or key in seen or not link_rx.search(link) or not role_ok(it, title):
            continue
        seen.append(key)
        if not first:
            out.append({**it, "kind": "posting", "silent": True, "link": link, "posting_key": key,
                        "quote": title, "detail": f"New listing on the {it['name'].split(':')[0]} job list: {title}."})
    del seen[:-SEEN_POSTINGS_KEPT]
    return out


def count_results(it: dict, prev: dict, html: str) -> list[dict]:
    """E-recruitment portals list categories as 'Name (N)'. A result is a count above what was last seen."""
    page, counts, out = it["url"], prev.setdefault("counts", {}), []
    link_rx = re.compile(it.get("link_match", "/categor"), re.I)
    for href, label in LINK_RE.findall(html):
        m, link = COUNT_RE.match(clean_text(label)), urljoin(page, clean_text(href))
        if not m or not link_rx.search(link):
            continue
        name, n = m.group(1), int(m.group(2))
        was, counts[name] = counts.get(name, 0), n
        if n > was:
            out.append({**it, "kind": "posting", "silent": True, "link": link, "count_name": name, "count_prev": was,
                        "quote": f"{name} ({n})", "detail": f"Portal now lists {n} in {name}."})
    return out


def rearm(state: dict, alert: dict) -> None:
    """Forget that an alert was sent, so the next run sends it again (used when the email failed)."""
    prev = state.get(alert["url"], {})
    if "count_name" in alert:
        prev.setdefault("counts", {})[alert["count_name"]] = alert["count_prev"]
    elif alert["kind"] == "open":
        prev.pop("open_alerted", None)
    elif alert["kind"] == "posting" and alert["posting_key"] in prev.get("posting_alerted", []):
        prev["posting_alerted"].remove(alert["posting_key"])


def check_silent(it: dict, state: dict, jobs: list) -> list[dict]:
    """Result-only check: no reminders, no 'changed' alerts, nothing said about an unreadable page."""
    name, url = it["name"], it["url"]
    prev = state.get(url, {})
    first = "posting_alerted" not in prev
    alerts = posting_results(it, prev, jobs)
    html = None if it.get("no_page") else get(url, as_json=False, timeout=40)
    if it.get("no_page"):
        log.info("  watch %s: postings only", name)
    elif not html:
        log.info("  watch %s: unreachable", name)
    elif it.get("counts"):
        found = count_results(it, prev, html)
        log.info("  watch %s: portal read, %d categories with openings", name,
                 sum(1 for n in prev["counts"].values() if n))
        alerts += found
        prev["open"] = False
    elif it.get("listing"):
        found = listing_results(it, prev, html, first)
        log.info("  watch %s: job list read, %d new matching", name, len(found))
        alerts += found
        prev["open"] = False
    else:
        text = clean_text(html)
        opened = bool(OPEN_RE.search(text)) and not CLOSED_RE.search(text)
        log.info("  watch %s: page read, applications %s", name, "OPEN" if opened else "not open")
        if opened and not prev.get("open_alerted"):
            alerts.append({**it, "kind": "open", "silent": True, "link": url, "quote": open_quote(text),
                           "detail": "Page now shows applications open."})
            prev["open_alerted"] = date.today().isoformat()
        elif not opened:
            prev.pop("open_alerted", None)  # closed again: the next opening is a new result
        prev.update(hash=hashlib.sha1(text.encode()).hexdigest(), open=opened)
    prev["checked"] = date.today().isoformat()
    state[url] = prev
    return alerts


def check(items: list[dict], state: dict, jobs: list | None = None) -> list[dict]:
    """Returns alerts: [{name, url, kind: 'open'|'soon'|'changed'|'posting', detail, ...}].

    `jobs` are the postings fetched this run; silent entries look through them for their organisation."""
    alerts = []
    for it in items:
        if it.get("silent"):
            alerts += check_silent(it, state, jobs or [])
            continue
        name, url = it["name"], it["url"]
        prev = state.get(url, {})
        mu = months_until(it.get("expected_open", ""))
        html = get(url, as_json=False, timeout=40)
        if not html:
            # Many corporate sites block bots; still send the calendar reminder.
            log.info("  watch %s: unreachable (date reminder only)", name)
            if mu is not None and 0 <= mu <= 1 and prev.get("soon_alerted") != it.get("expected_open"):
                alerts.append({**it, "kind": "soon",
                               "detail": f"Usually opens {it['expected_open']}. Check the page and prepare now."})
                prev["soon_alerted"] = it.get("expected_open")
            prev["checked"] = date.today().isoformat()
            state[url] = prev
            continue
        text = clean_text(html)
        digest = hashlib.sha1(text.encode()).hexdigest()
        opened = bool(OPEN_RE.search(text)) and not CLOSED_RE.search(text)
        if opened and not prev.get("open_alerted"):
            alerts.append({**it, "kind": "open", "detail": "Page now shows applications open."})
            prev["open_alerted"] = date.today().isoformat()
        elif not opened:
            prev.pop("open_alerted", None)
            if mu is not None and 0 <= mu <= 1 and prev.get("soon_alerted") != it.get("expected_open"):
                alerts.append({**it, "kind": "soon", "detail": f"Usually opens {it['expected_open']}. Prepare now."})
                prev["soon_alerted"] = it.get("expected_open")
            elif prev.get("hash") and prev["hash"] != digest and mu is not None and mu <= 2:
                alerts.append({**it, "kind": "changed", "detail": "Programme page changed. Check for news."})
        prev.update(hash=digest, checked=date.today().isoformat(), open=opened)
        state[url] = prev
    return alerts
