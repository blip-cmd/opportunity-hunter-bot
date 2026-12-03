"""Wide entry-level queue: every welcoming early-career tech role, ranked by realistic odds.

The email digest (jobhunt.run) keeps its top 3. This module is the wide net next to it:
  1. Reads every career board in search/config.yaml `companies` plus search/queue_boards.yaml.
  2. Keeps new grad / graduate / junior / early-career tech titles (no AI calls, no quota).
  3. Reads each surviving posting's text for welcome signals: sponsorship, relocation,
     remote open to the candidate's region. Postings that refuse sponsorship or need
     another language are dropped.
  4. Ranks: welcoming first (any country), then visa-friendly markets and preferred
     countries with no stated policy. Within a tier: preferred direction, then new grad
     titles, then preferred country.
  5. Writes QUEUE.csv (full ranked list, rewritten each run) and adds new roles to
     APPLICATIONS_TRACKER.csv (tier A as APPLY, tier B as STRETCH).

Settings live in the private config under `queue:` (see search/config.yaml).

    python -m jobhunt.queue --dry-run     # rank and print counts, write nothing
    python -m jobhunt.queue
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import csv
import logging
import re
from datetime import date
from pathlib import Path

import yaml

from .http import get
from .models import clean_text

log = logging.getLogger("jobhunt")
HERE = Path.cwd()                 # run from the private search/ folder, like jobhunt.run
ROOT = HERE.parent
QUEUE_PATH = ROOT / "QUEUE.csv"


def rx(items) -> re.Pattern:
    items = [i for i in (items or []) if i]
    return re.compile("|".join(f"(?:{i})" for i in items) if items else r"(?!x)x", re.I)


# ---------------------------------------------------------------- fetch (title, loc, url, text)
def _greenhouse(slug):
    d = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"})
    if d is None:
        return None
    return [(j.get("title", ""), (j.get("location") or {}).get("name", ""), j.get("absolute_url", ""),
             clean_text(j.get("content"), 8000)) for j in d.get("jobs", [])]


def _lever(slug):
    d = get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
    if d is None:
        return None
    out = []
    for j in d:
        c = j.get("categories") or {}
        loc = ", ".join(filter(None, [c.get("location"), *(c.get("allLocations") or [])[:3]]))
        text = " ".join([j.get("descriptionPlain", ""), j.get("additionalPlain", "")]
                        + [clean_text(f"{l.get('text')}: {l.get('content')}") for l in j.get("lists", [])])
        out.append((j.get("text", ""), f"{loc} {j.get('workplaceType') or ''}".strip(), j.get("hostedUrl", ""), text[:8000]))
    return out


def _ashby(slug):
    d = get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    if d is None:
        return None
    out = []
    for j in d.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location", "")] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        loc = ", ".join(filter(None, locs[:4])) + (" (Remote)" if j.get("isRemote") else "")
        out.append((j.get("title", ""), loc, j.get("jobUrl", ""),
                    clean_text(j.get("descriptionPlain") or j.get("descriptionHtml"), 8000)))
    return out


def _workable(slug):
    d = get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}", params={"details": "true"})
    if d is None:
        return None
    return [(j.get("title", ""),
             ", ".join(filter(None, [j.get("city"), j.get("country")])) + (" (Remote)" if j.get("telecommuting") else ""),
             j.get("url") or j.get("shortlink", ""), clean_text(j.get("description"), 8000))
            for j in d.get("jobs", [])]


def _smartrecruiters(slug):
    out, off = [], 0
    while off < 600:
        d = get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings", params={"limit": 100, "offset": off})
        if d is None:
            return None if off == 0 else out
        content = d.get("content", [])
        if not content:
            break
        for j in content:
            l = j.get("location") or {}
            loc = ", ".join(filter(None, [l.get("city"), (l.get("country") or "").upper()])) + (" (Remote)" if l.get("remote") else "")
            out.append((j.get("name", ""), loc, f"https://jobs.smartrecruiters.com/{slug}/{j['id']}", ""))
        off += 100
    return out


FETCH = {"greenhouse": _greenhouse, "lever": _lever, "ashby": _ashby,
         "workable": _workable, "smartrecruiters": _smartrecruiters}


def _sr_text(url: str) -> str:
    """SmartRecruiters lists carry no text; read the detail only for kept titles."""
    m = re.search(r"smartrecruiters\.com/([^/]+)/([^/?#]+)", url)
    if not m:
        return ""
    d = get(f"https://api.smartrecruiters.com/v1/companies/{m.group(1)}/postings/{m.group(2)}") or {}
    secs = ((d.get("jobAd") or {}).get("sections")) or {}
    return " ".join(clean_text((s or {}).get("text")) for s in secs.values())[:8000]


_SUFFIX = re.compile(r"\b(t/a .*|ltd|limited|plc|llp|llc|inc|group|holdings|uk|u\.k\.|\(uk\)|europe|"
                     r"services|technologies|technology|the)\b|[^a-z0-9 ]", re.I)


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", _SUFFIX.sub(" ", (name or "").lower())).strip()


def uk_sponsors(page: str) -> set[str]:
    """Normalised organisation names from the latest Home Office Worker register CSV."""
    html = get(page, as_json=False) or ""
    m = re.search(r"https://assets\.publishing\.service\.gov\.uk/[^\"']+\.csv", html)
    if not m:
        log.info("UK sponsor register: CSV link not found")
        return set()
    text = get(m.group(0), as_json=False, timeout=90) or ""
    names = set()
    for row in csv.reader(text.splitlines()[1:]):
        if row and "Skilled Worker" in ",".join(row[3:]):
            for part in re.split(r"\bt/a\b", row[0], flags=re.I):   # "Roofoods Ltd T/A Deliveroo"
                n = _norm(part)
                if n:
                    names.add(n)
    return names


# ---------------------------------------------------------------- ranking
def classify(q: dict, title: str, loc: str, text: str):
    """Returns (tier, why) with tier 'A' (welcoming) or 'B' (no stated policy), or None to drop."""
    blob = f"{loc} {text}"
    if q["lang"].search(title) or q["lang_req"].search(text):
        return None
    if q["sponsor_no"].search(text):
        return None
    region_ok = q["region"].search(loc)
    if q["dead_loc"].search(loc) and not region_ok:
        return None
    remote = re.search(r"remote|home.?based|distributed", loc, re.I)
    if region_ok:
        return "A", "remote or office open to the candidate's region"
    if q["sponsor_yes"].search(blob):
        return "A", "posting offers visa sponsorship or relocation"
    if remote and q["remote_open"].search(text):
        return "A", "remote, open across countries"
    if q["friendly"].search(loc) or q["preferred"].search(loc):
        return "B", "visa-friendly or preferred market, sponsorship not stated: ask"
    if remote:
        return "B", "remote, region limits unclear: check"
    return "B", "location unclear: check"


def rank_key(q: dict, r: dict):
    title = r["Role"]
    direction = next((i for i, p in enumerate(q["directions"]) if p.search(title)), len(q["directions"]))
    newgrad = 0 if q["newgrad"].search(title) else 1
    preferred = 0 if q["preferred"].search(r["Location"]) else 1
    # Within tier A, open-from-Ghana (no visa at all) beats a sponsorship mention.
    no_visa = 0 if r["Why"].startswith("remote") else 1
    return ("AB".index(r["Tier"]), no_visa, direction, newgrad, preferred, r["Company"].lower())


def load_settings(cfg: dict) -> dict:
    qc = cfg.get("queue") or {}
    loc = cfg.get("locations") or {}
    sc = cfg.get("scoring") or {}
    return {
        "title_keep": rx(qc.get("title_level")),
        "title_tech": rx(qc.get("title_tech")),
        "title_drop": rx(qc.get("title_drop")),
        "lang": rx(qc.get("other_language_titles")),
        "lang_req": rx(qc.get("other_language_required")),
        "dead_loc": rx(qc.get("drop_locations")),
        "region": rx(qc.get("open_region")),
        "remote_open": rx(qc.get("remote_open_text")),
        "friendly": rx(loc.get("sponsor_countries")),
        "preferred": rx(qc.get("preferred_countries")),
        "sponsor_yes": rx(sc.get("sponsorship_positive")),
        "sponsor_no": rx(sc.get("sponsorship_negative")),
        "directions": [re.compile(p, re.I) for p in qc.get("directions", [])],
        "newgrad": rx(qc.get("newgrad_titles")),
        "extra_boards": qc.get("extra_boards_file", "queue_boards.yaml"),
        "workers": int(qc.get("workers", 12)),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cfg = yaml.safe_load(open(HERE / "config.yaml", encoding="utf-8"))
    q = load_settings(cfg)

    boards: dict[tuple[str, str], str] = {}
    for ats, d in (cfg.get("companies") or {}).items():
        if ats in FETCH:
            for slug, name in (d or {}).items():
                boards[(ats, str(slug))] = name
    extra = HERE / q["extra_boards"]
    if extra.exists():
        for ats, d in (yaml.safe_load(open(extra, encoding="utf-8")) or {}).items():
            if ats in FETCH:
                for slug, name in (d or {}).items():
                    boards.setdefault((ats, str(slug)), name)

    tracker = ROOT / "APPLICATIONS_TRACKER.csv"
    rows_t = list(csv.DictReader(open(tracker, encoding="utf-8"))) if tracker.exists() else []
    have = {(r.get("Job_URL") or "").strip().rstrip("/").lower() for r in rows_t}
    applied = {r["Company"].strip().lower() for r in rows_t if r.get("Status") == "APPLIED"}

    with cf.ThreadPoolExecutor(q["workers"]) as ex:
        results = list(ex.map(lambda kv: (kv, FETCH[kv[0][0]](kv[0][1])), boards.items()))

    dead, out, seen = [], [], set()
    for ((ats, slug), name), res in results:
        if res is None:
            dead.append(f"{ats}:{slug}")
            continue
        for title, loc, url, text in res:
            if not (q["title_keep"].search(title) and q["title_tech"].search(title)) or q["title_drop"].search(title):
                continue
            key = url.strip().rstrip("/").lower()
            if not key or key in seen:
                continue
            seen.add(key)
            if ats == "smartrecruiters" and not text:
                text = _sr_text(url)
            c = classify(q, title, loc, text)
            if not c:
                continue
            out.append({"Tier": c[0], "Why": c[1], "Company": name, "Role": title.strip(),
                        "Location": loc.strip(), "URL": url, "In_Tracker": "yes" if key in have else "",
                        "Note": "already applied at this company: check reapply rules" if name.lower() in applied else ""})

    # Community-maintained new grad lists (config `queue.lists`). They cover employers on Workday,
    # iCIMS and other boards the fetchers above cannot read, and label sponsorship per posting.
    for src in (cfg.get("queue") or {}).get("lists") or []:
        items = get(src["url"], timeout=60) or []
        if not isinstance(items, list):
            log.info("List %s: unreadable", src.get("name"))
            continue
        cats = {c.lower() for c in src.get("categories") or []}
        max_age = float(src.get("max_age_days", 60)) * 86400
        now = __import__("time").time()
        kept = 0
        for it in items:
            if not (it.get("active") and it.get("is_visible", True)):
                continue
            if cats and str(it.get("category", "")).lower() not in cats:
                continue
            if now - float(it.get("date_posted") or 0) > max_age:
                continue
            title, url = it.get("title", ""), it.get("url", "")
            loc = "; ".join(it.get("locations") or [])
            if q["title_drop"].search(title) or q["lang"].search(title) or not url:
                continue
            key = url.strip().rstrip("/").lower()
            if key in seen:
                continue
            spons = str(it.get("sponsorship", ""))
            if spons in src.get("drop_sponsorship", []):
                continue
            if q["dead_loc"].search(loc) and not q["region"].search(loc):
                continue
            if q["region"].search(loc):
                tier, why = "A", "remote or office open to the candidate's region"
            elif spons in src.get("welcome_sponsorship", []):
                tier, why = "A", f"{src.get('name')} list: {spons.lower()}"
            else:
                tier, why = "B", f"{src.get('name')} list: sponsorship not stated: ask"
            seen.add(key)
            kept += 1
            name = it.get("company_name", "")
            out.append({"Tier": tier, "Why": why, "Company": name, "Role": title.strip(),
                        "Location": loc, "URL": url, "In_Tracker": "yes" if key in have else "",
                        "Note": "already applied at this company: check reapply rules" if name.lower() in applied else ""})
        log.info("List %s: %d active roles kept", src.get("name"), kept)

    # UK roles at employers on the Home Office register of licensed sponsors move up to tier A.
    # A licence does not promise sponsorship for this role, so the reason says "ask".
    reg_page = (cfg.get("queue") or {}).get("uk_sponsor_register_page")
    if reg_page:
        names = uk_sponsors(reg_page)
        uk = re.compile(r"united kingdom|\buk\b|england|scotland|wales|london|manchester|edinburgh|glasgow|"
                        r"oxford, uk|bristol|belfast|leeds|newcastle upon|cambridge, (uk|england)", re.I)
        moved = 0
        for r in out:
            if r["Tier"] == "B" and uk.search(r["Location"]) and _norm(r["Company"]) in names:
                r["Tier"], r["Why"] = "A", "UK licensed visa sponsor (Home Office register): ask about sponsorship"
                moved += 1
        log.info("UK sponsor register: %d names, %d roles moved to tier A", len(names), moved)

    # One row per company and title: the same role posted in several cities is one application.
    merged: dict[tuple[str, str], dict] = {}
    for r in sorted(out, key=lambda r: rank_key(q, r)):
        k = (r["Company"].lower(), re.sub(r"\s+", " ", r["Role"].lower()))
        if k in merged:
            m = merged[k]
            if r["Location"] and r["Location"] not in m["Location"]:
                m["Location"] = f"{m['Location']} | {r['Location']}"[:200]
            m["In_Tracker"] = m["In_Tracker"] or r["In_Tracker"]
            continue
        merged[k] = r
    out = sorted(merged.values(), key=lambda r: rank_key(q, r))
    counts = collections.Counter(r["Tier"] for r in out)
    log.info("Queue: %d boards live, %d dead, %d roles (A %d, B %d)",
             len(boards) - len(dead), len(dead), len(out), counts["A"], counts["B"])
    if dead:
        log.info("Dead board slugs: %s", " ".join(sorted(dead)))
    if a.dry_run:
        for i, r in enumerate(out[:40], 1):
            log.info("%3d %s %s | %s | %s", i, r["Tier"], r["Company"], r["Role"], r["Location"][:40])
        return

    fields = ["Rank", "Tier", "Company", "Role", "Location", "Why", "URL", "In_Tracker", "Note", "Found"]
    today = date.today().isoformat()
    tmp = QUEUE_PATH.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for i, r in enumerate(out, 1):
            w.writerow({**{k: r.get(k, "") for k in fields}, "Rank": i, "Found": today})
    tmp.replace(QUEUE_PATH)

    import sys
    sys.path.insert(0, str(ROOT / "tools"))
    from add_application import add_row  # noqa: E402

    added = 0
    for i, r in enumerate(out, 1):
        if r["In_Tracker"]:
            continue
        t = r["Role"].lower()
        cv = ("ai / ml" if re.search(r"\bai\b|machine|\bml\b|deep learning|agent|llm", t)
              else "robotics" if re.search(r"robot|embedded|firmware|autonom", t)
              else "data" if "data" in t else "software")
        add_row(
            company=r["Company"], role=r["Role"], location=r["Location"],
            status="APPLY" if r["Tier"] == "A" else "STRETCH",
            score="7/10" if r["Tier"] == "A" else "6/10",
            gates=f"Level [pass], Location [{'pass' if r['Tier'] == 'A' else 'flag'}]",
            prereqs="None" if r["Tier"] == "A" else "Visa sponsorship needed: not stated",
            gaps=r["Why"], cv_profile=cv, deadline="Rolling", job_url=r["URL"],
            next_action=f"Queue rank {i} ({today}): verify live, then pre-fill. {r['Note']}".strip(),
            work_type="remote" if re.search(r"remote|home.?based", r["Location"], re.I) else
                      ("sponsored" if r["Tier"] == "A" else "new grad"),
            date_str=today,
        )
        added += 1
    log.info("Done. Queue written: %d roles, %d new tracker rows", len(out), added)


if __name__ == "__main__":
    main()
