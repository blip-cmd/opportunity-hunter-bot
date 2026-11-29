"""Contract and AI-training platforms: the public listing feeds behind their job pages.

One listing request per platform per run (a few pages at most), and descriptions
are only opened for titles that pass the gig filter. Listings that name eligible
countries are checked against the home country code before anything else.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Callable, Iterable

from ..http import get, post
from ..models import Job, clean_text, parse_date

log = logging.getLogger("jobhunt")
KeepGig = Callable[[str, str], bool]
DESC_LIMIT = 12000


def open_to(listing: dict, code: str) -> bool:
    """Country lists are ISO-3 codes; an empty or missing list means no restriction stated."""
    for field in ("eligibleLocation", "eligibleResidenceLocation"):
        if listing.get(field) and code not in listing[field]:
            return False
    return not any(code in (listing.get(f) or []) for f in ("ineligibleLocation", "ineligibleResidenceLocation"))


def pay_text(lo, hi, per: str) -> str:
    return f"Pay: ${lo:g} to ${hi:g} ({per}). " if lo and hi else ""


_MICRO1_DESC = re.compile(r'\\\\"description\\\\":\\\\"(.*?)(?<!\\\\)\\\\",', re.S)


def micro1_description(page: str | None) -> str:
    """The posting text sits in an escaped JSON string inside the page's script data."""
    m = _MICRO1_DESC.search(page or "")
    if not m:
        return ""
    raw = m.group(1)
    for _ in range(2):  # script string inside a JSON string
        try:
            raw = json.loads(f'"{raw}"')
        except json.JSONDecodeError:
            break
    return clean_text(raw, DESC_LIMIT)


def mercor(keep: KeepGig, code: str, note: str = "") -> Iterable[Job]:
    data = get("https://aws.api.mercor.com/work/listings-explore-page", timeout=60)
    if not data:
        log.info("  mercor: listing feed unreachable")
    for x in (data or {}).get("listings", []):
        title, loc = x.get("title", "").strip(), x.get("location") or "Remote"
        if x.get("status") != "active" or x.get("isPrivate") or x.get("disableApplications"):
            continue
        # Salaried and office roles are jobs, not side gigs; they are left out of this lane.
        if x.get("commitment") == "full-time" or x.get("workArrangement") != "remote":
            continue
        if not open_to(x, code) or not keep(title, loc):
            continue
        yield Job("mercor", "Mercor", title, f"{loc} (contract, {x.get('commitment')})",
                  f"https://work.mercor.com/jobs/{x['listingId']}",
                  pay_text(x.get("rateMin"), x.get("rateMax"), x.get("payRateFrequency") or "hourly")
                  + (note + " " if note else "") + clean_text(x.get("description"), DESC_LIMIT),
                  parse_date(x.get("postedAt")), True, kind="contract")


def micro1(keep: KeepGig, code: str, note: str = "", max_pages: int = 6) -> Iterable[Job]:
    for page in range(1, max_pages + 1):
        data = post(f"https://prod-api.micro1.ai/api/v1/job/portal?page={page}&limit=100&keyword=",
                    {"action": "get_all_jobs", "filters": {"type": ["EXPERT"]}})
        rows = (data or {}).get("data") or []
        if not rows and page == 1:
            log.info("  micro1: listing feed unreachable")
        for x in rows:
            title = (x.get("job_name") or "").strip()
            if not keep(title, "Remote"):
                continue
            url = (x.get("apply_url") or "").split("?")[0]
            page_html = get(url, as_json=False, timeout=20, retries=1) if url else None
            rate = x.get("ideal_hourly_rate") or {}
            yield Job("micro1", "micro1", title, "Remote (contract)", url,
                      pay_text(rate.get("min"), rate.get("max"), "hourly") + (note + " " if note else "")
                      + f"Skills: {', '.join(x.get('skills') or [])}. " + micro1_description(page_html),
                      parse_date(x.get("date_posted")), True, kind="contract")
        if page * 100 >= int((data or {}).get("total") or 0):
            return


_PAY = re.compile(r"^Pay: ([^.]*\))\.")


def pay_of(job: Job) -> str:
    m = _PAY.match(job.description or "")
    return m.group(1) if m else ""


def summarize(name: str, opts: dict, jobs: list[Job], score) -> dict:
    """One card per gig platform: the platform matters more than any single listing."""
    mine = sorted((j for j in jobs if j.source == name), key=score, reverse=True)
    return {"name": opts.get("label") or name.title(), "key": name, "signup_url": opts.get("signup_url", ""),
            "how": opts.get("how", ""), "note": opts.get("note", ""), "open_now": len(mine),
            "examples": [(j.title, pay_of(j), j.url) for j in mine[:3]]}


PLATFORMS = {"mercor": mercor, "micro1": micro1}
