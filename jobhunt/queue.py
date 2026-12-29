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
  5. Writes QUEUE.csv (full ranked list, rewritten each run) and adds new tier A roles to
     APPLICATIONS_TRACKER.csv as APPLY. Tier B stays in QUEUE.csv (`queue.tracker_tiers`).
  New grad list rows are classified on their posting text where the ATS is readable; the boards
  those lists point to are fetched too and remembered in state/discovered_boards.json.

Settings live in the private config under `queue:` (see search/config.yaml).

    python -m jobhunt.queue --dry-run     # rank and print counts, write nothing
    python -m jobhunt.queue
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import csv
import hashlib
import html as _html
import json
import logging
import re
import time
from datetime import date
from pathlib import Path

import yaml

from .http import get, get_once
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


def _recruitee(slug):
    d = get(f"https://{slug}.recruitee.com/api/offers/")
    if d is None:
        return None
    out = []
    for o in d.get("offers", []):
        if o.get("status", "published") != "published":
            continue
        loc = (o.get("location") or ", ".join(filter(None, [o.get("city"), o.get("country")])))
        out.append((o.get("title", ""), loc + (" (Remote)" if o.get("remote") is True else ""),
                    o.get("careers_url", ""), clean_text(f"{o.get('description', '')} {o.get('requirements', '')}", 8000)))
    return out


# Workday: big employers (many of them visa sponsors) post here. Only single postings named by the new
# grad lists are read, through the public JSON behind each career site. Workday limits requests per
# address across all employers (429), so its boards are not searched: hundreds of boards a night were
# mostly refused, and the lists already name the roles worth reading.
_WD = re.compile(r"https://([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)(/job/[^?#]+)?", re.I)


def _workday_text(url: str) -> tuple[int, str]:
    """(HTTP status, posting text). One attempt; status 0 means no answer."""
    m = _WD.match(url or "")
    if not m or not m.group(4):
        return 404, ""
    t, wd, site, path = m.groups()
    code, d = get_once(f"https://{t}.{wd}.myworkdayjobs.com/wday/cxs/{t}/{site}{path}")
    info = (d or {}).get("jobPostingInfo") or {}
    return code, clean_text(f"{info.get('location', '')} {info.get('jobDescription', '')}", 8000)


def read_workday(q: dict, rows: list[tuple], cache: dict, budget_s: float, today: str, rules: str,
                 sleep=time.sleep, clock=time.monotonic) -> collections.Counter:
    """Classify (posting id, title, location, url) rows on their text, best rows first, into `cache`.

    One request at a time, inside a time budget. Workday refuses (429) per data centre (wd1, wd5, ...),
    and refuses cloud servers far more than home connections: a refused posting goes to the back of the
    line, and eight refusals in a row end that data centre for this run. The rest waits for the next runs.
    """
    n, refused, end = collections.Counter(), collections.Counter(), clock() + budget_s
    line = collections.deque(r for r in rows if (cache.get(r[0]) or {}).get("r") != rules)
    while line:
        jid, title, loc, url = row = line.popleft()
        m = _WD.match(url)
        dc = m.group(2).lower() if m else ""
        if refused[dc] >= 8 or clock() >= end:
            n["left for later"] += 1
            continue
        code, text = _workday_text(url)
        if code == 429:
            refused[dc] += 1
            n["refusals"] += 1
            line.append(row)
            sleep(0.5)
            continue
        refused[dc] = 0
        if text.strip():
            c = classify(q, title, loc, text)
            cache[jid] = {"d": today, "r": rules, "t": c[0], "w": c[1]} if c else {"d": today, "r": rules, "t": "drop"}
            n["read"] += 1
        elif code:
            cache[jid] = {"d": today, "r": rules, "t": "?"}     # closed or private: ask again after a week
            n["unreadable"] += 1
        else:
            n["no answer"] += 1
    return n


def load_workday_cache(path: Path, rules: str, today: date) -> dict:
    """Remembered results that are still fresh. After a change to the config rules they are read again
    when possible; until then an old "drop" is forgotten, so no role stays hidden by a rule that is gone."""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in (d.get("postings") or {}).items()
            if (today - date.fromisoformat(v["d"])).days < (7 if v["t"] == "?" else 60)
            and (v["t"] != "drop" or v.get("r") == rules)}


FETCH = {"greenhouse": _greenhouse, "lever": _lever, "ashby": _ashby,
         "workable": _workable, "smartrecruiters": _smartrecruiters,
         "recruitee": _recruitee}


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


_US_SUFFIX = re.compile(r"\b(llc|l l c|inc|incorporated|corp|corporation|co|company|ltd|limited|lp|llp|plc|pc|"
                        r"usa|us|u s|america|north america|holdings|group|services|technologies|technology|"
                        r"com|the)\b|[^a-z0-9 ]", re.I)


def _norm_us(name: str) -> str:
    return re.sub(r"\s+", " ", _US_SUFFIX.sub(" ", (name or "").lower().replace(".", " "))).strip()


def us_sponsors(urls: list[str]) -> set[str]:
    """Normalised employers with at least one initial H-1B approval (USCIS H-1B Employer Data Hub).

    An initial approval is a new hire on H-1B, the route a new grad from abroad takes.
    Tries each export URL in order and uses the first one that answers with the CSV.
    """
    for url in urls or []:
        text = get(url, as_json=False, timeout=90) or ""
        if not text.startswith('"Fiscal Year"'):
            continue
        names = set()
        for row in csv.DictReader(text.splitlines()):
            try:
                if int(row.get("Initial Approval") or 0) < 1:
                    continue
            except ValueError:
                continue
            for part in re.split(r"\bd\s?b\s?a\b|\ba k a\b", row.get("Employer") or "", flags=re.I):
                n = _norm_us(part)
                if n:
                    names.add(n)
        log.info("US H-1B data: %s, %d employers with initial approvals", url.rsplit("/", 1)[-1], len(names))
        return names
    log.info("US H-1B data: no export readable")
    return set()


# --------------------------------------------------- posting text for community-list rows
# The new grad lists label sponsorship but carry no posting text. Where a listed role sits on an
# ATS this module can read, its board is fetched once and the posting text classified like any other.
_ATS_URL = [
    ("greenhouse", re.compile(r"(?:job-boards|boards)\.greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)", re.I)),
    ("lever", re.compile(r"jobs\.lever\.co/([\w.-]+)/", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)/", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/([\w-]+)/j/", re.I)),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([\w-]+)/", re.I)),
    ("recruitee", re.compile(r"([\w-]+)\.recruitee\.com/o/", re.I)),
]


def ats_board(url: str):
    """(ats, slug) for a posting URL on a readable ATS, else None."""
    m = _WD.match(url or "")
    if m and m.group(4):
        return "workday", f"{m.group(1)}|{m.group(2)}|{m.group(3)}"
    for ats, pat in _ATS_URL:
        m = pat.search(url or "")
        if m and m.group(1).lower() not in ("jobs", "j", "embed"):
            return ats, m.group(1)
    return None


def job_id(url: str) -> str:
    """Stable posting id from an ATS URL (Greenhouse number, Lever/Ashby UUID, Workable shortcode)."""
    u = url or ""
    m = re.search(r"myworkdayjobs\.com/.*/job/[^?#]*_([A-Za-z0-9-]+)/?(?:[?#]|$)", u)
    if m:
        return f"wd:{u.split('/')[2].split('.')[0].lower()}:{m.group(1)}"     # numbers repeat across employers
    m = re.search(r"([\w-]+)\.recruitee\.com/o/([\w-]+)", u)
    if m:
        return f"rt:{m.group(1).lower()}:{m.group(2)}"
    m = re.search(r"gh_jid=(\d+)", u) or re.search(r"/jobs/(\d{5,})", u)
    if m:
        return m.group(1)
    m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", u, re.I)
    if m:
        return m.group(0).lower()
    m = re.search(r"/j/([0-9A-Z]{6,12})", u)
    if m:
        return m.group(1)
    m = re.search(r"smartrecruiters\.com/[\w-]+/(\d{6,})", u)
    return m.group(1) if m else ""


def _md_cell(s: str) -> str:
    s = re.sub(r"<details>.*?<summary>.*?</summary>(.*?)</details>", r"\1", s)
    s = re.sub(r"</br>|<br/?>", "; ", s)
    return _html.unescape(re.sub(r"<[^>]+>|\*\*", "", s)).strip()


def markdown_list(text: str, now: float) -> list[dict]:
    """Rows of a SpeedyApply-style README table (Company | Position | Location | [Salary |] Posting | Age),
    shaped like Simplify listings so the same filters apply. Closed rows carry no link and are skipped."""
    items = []
    for line in (text or "").splitlines():
        if not (line.startswith("| <a") or line.startswith("| **")):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split(" | ")]
        if len(cells) < 5:
            continue
        link = next((m for m in (re.search(r'href="([^"]+)"', c) for c in cells[3:-1]) if m), None)
        if not link:
            continue
        age = re.match(r"(\d+)d", cells[-1].strip())
        items.append({"active": True, "company_name": _md_cell(cells[0]), "title": _md_cell(cells[1]),
                      "locations": [p.strip() for p in _md_cell(cells[2]).split(";") if p.strip()],
                      "url": link.group(1), "date_posted": now - 86400 * (int(age.group(1)) if age else 0),
                      "sponsorship": ""})
    return items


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
        "tracker_tiers": set(qc.get("tracker_tiers") or ["A"]),
        "workday_budget_s": float(qc.get("workday_budget_s", 300)),
        "max_discovered": int(qc.get("max_discovered_boards", 400)),
        "drop_companies": rx(qc.get("drop_companies")),
        "max_per_company": int(qc.get("tracker_max_per_company", 4)),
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

    # 1. Community-maintained new grad lists (config `queue.lists`). Read first: their ATS links
    #    name boards to fetch, and their postings get text from those boards below.
    listed = []          # (src, item, loc)
    for src in (cfg.get("queue") or {}).get("lists") or []:
        if src.get("format") == "markdown":
            items = markdown_list(get(src["url"], as_json=False, timeout=60) or "", __import__("time").time())
        else:
            items = get(src["url"], timeout=60) or []
        if not isinstance(items, list) or not items:
            log.info("List %s: unreadable", src.get("name"))
            continue
        log.info("List %s: %d rows read", src.get("name"), len(items))
        cats = {c.lower() for c in src.get("categories") or []}
        max_age = float(src.get("max_age_days", 60)) * 86400
        now = __import__("time").time()
        for it in items:
            if not (it.get("active") and it.get("is_visible", True)):
                continue
            if cats and str(it.get("category", "")).lower() not in cats:
                continue
            if now - float(it.get("date_posted") or 0) > max_age:
                continue
            title, url = it.get("title", ""), it.get("url", "")
            if not url or q["title_drop"].search(title) or q["lang"].search(title) or not q["title_tech"].search(title):
                continue
            if str(it.get("sponsorship", "")) in src.get("drop_sponsorship", []):
                continue
            loc = "; ".join(it.get("locations") or [])
            if q["dead_loc"].search(loc) and not q["region"].search(loc):
                continue
            listed.append((src, it, loc))

    # 2. Boards: config, extra file, boards found before (state), boards the lists point to.
    disc_path = HERE / "state" / "discovered_boards.json"
    try:
        saved = json.loads(disc_path.read_text(encoding="utf-8")) if disc_path.exists() else {}
    except ValueError:
        saved = {}
    found, known = {}, {f"{a_}:{b_}".lower() for a_, b_ in boards}
    names = list(saved.items())
    for _, it, _ in listed:
        b = ats_board(it.get("url", ""))
        if b:
            names.append((f"{b[0]}:{b[1]}", it.get("company_name") or b[1]))
    for k, name in names:
        ats = k.split(":", 1)[0]
        # SmartRecruiters and Workday list rows are read one posting at a time instead.
        if ats in FETCH and ats != "smartrecruiters" and k.lower() not in known:
            known.add(k.lower())
            found[k] = name
    for k, name in list(found.items())[: q["max_discovered"]]:
        ats, slug = k.split(":", 1)
        boards[(ats, slug)] = name
    log.info("Boards: %d discovered from lists (%d new this run)", len(found), len(set(found) - set(saved)))

    # Workday postings are read on the side while the boards load.
    today_d = date.today()
    wd_path = HERE / "state" / "workday_read.json"
    rules = hashlib.sha256(json.dumps([cfg.get("queue"), cfg.get("locations"), cfg.get("scoring")],
                                      sort_keys=True, default=str).encode()).hexdigest()[:12]
    wd_cache = load_workday_cache(wd_path, rules, today_d)
    wd_rows = {}
    for _, it, loc in sorted(listed, key=lambda x: (0 if q["newgrad"].search(x[1].get("title", "")) else 1,
                                                    -float(x[1].get("date_posted") or 0))):
        url = it.get("url", "")
        if (ats_board(url) or ("",))[0] == "workday" and job_id(url):
            wd_rows.setdefault(job_id(url), (job_id(url), it.get("title", ""), loc, url))
    known_before = sum(1 for k in wd_rows if k in wd_cache)
    side = cf.ThreadPoolExecutor(1)
    wd_job = side.submit(read_workday, q, list(wd_rows.values()), wd_cache, q["workday_budget_s"],
                         today_d.isoformat(), rules)

    t0 = time.monotonic()
    need = {job_id(it.get("url", "")) for _, it, _ in listed} - {""}
    texts: dict[str, str] = {}

    with cf.ThreadPoolExecutor(q["workers"]) as ex:
        results = list(ex.map(lambda kv: (kv, FETCH[kv[0][0]](kv[0][1])), boards.items()))

    log.info("Boards fetched in %.0f s", time.monotonic() - t0)

    dead, out, seen, seen_ids = [], [], set(), set()
    kept = []            # board rows past the title filters: (ats, name, title, loc, url, text, key, jid)
    for ((ats, slug), name), res in results:
        if res is None:
            dead.append(f"{ats}:{slug}")
            continue
        for title, loc, url, text in res:
            jid = job_id(url)
            if jid in need and text:
                texts[jid] = text
            if not (q["title_keep"].search(title) and q["title_tech"].search(title)) or q["title_drop"].search(title):
                continue
            key = url.strip().rstrip("/").lower()
            if not key or key in seen:
                continue
            seen.add(key)
            kept.append((ats, name, title, loc, url, text, key, jid))

    # SmartRecruiters boards list no text: read each kept posting, a few at a time.
    todo = [r[4] for r in kept if not r[5] and r[0] == "smartrecruiters"]
    with cf.ThreadPoolExecutor(min(6, q["workers"])) as ex:
        fetched = dict(zip(todo, ex.map(_sr_text, todo)))

    for ats, name, title, loc, url, text, key, jid in kept:
        text = text or fetched.get(url, "")
        c = classify(q, title, loc, text)
        if not c:
            continue
        if jid:
            seen_ids.add(jid)
        out.append({"Tier": c[0], "Why": c[1], "Company": name, "Role": title.strip(),
                    "Location": loc.strip(), "URL": url, "In_Tracker": "yes" if key in have else "",
                    "Note": "already applied at this company: check reapply rules" if name.lower() in applied else ""})

    # 3. List rows. With posting text, the text decides like any board row (a refusal, citizenship,
    #    clearance or ITAR requirement drops it; a sponsorship offer lifts it). Without, the label decides.
    #    SmartRecruiters rows are read one posting each; Workday rows use the remembered results.
    sr = {}
    for _, it, _ in listed:
        b, jid = ats_board(it.get("url", "")), job_id(it.get("url", ""))
        if b and b[0] == "smartrecruiters" and jid and not texts.get(jid):
            sr[jid] = f"https://jobs.smartrecruiters.com/{b[1]}/{jid}"
    with cf.ThreadPoolExecutor(min(6, q["workers"])) as ex:
        texts.update({k: t for k, t in zip(sr, ex.map(_sr_text, sr.values())) if t})
    n = wd_job.result()
    side.shutdown()
    log.info("Workday postings: %d listed, %d known from earlier runs, this run %s",
             len(wd_rows), known_before, dict(n) or "nothing to read")

    stats = collections.Counter()
    for src, it, loc in listed:
        title, url = it.get("title", ""), it.get("url", "")
        key, jid = url.strip().rstrip("/").lower(), job_id(url)
        if key in seen or (jid and jid in seen_ids):
            continue
        text = texts.get(jid, "")
        spons = str(it.get("sponsorship", ""))
        past = wd_cache.get(jid) or {"t": "?"}
        if text or past["t"] != "?":
            stats["read"] += 1
            c = classify(q, title, loc, text) if text else None if past["t"] == "drop" else (past["t"], past["w"])
            if not c:
                stats["dropped by text"] += 1
                continue
            tier, why = c
            if tier == "A":
                stats["lifted by text"] += 1
            elif spons in src.get("welcome_sponsorship", []):
                tier, why = "A", f"{src.get('name')} list: {spons.lower()}"
            else:
                why = f"{src.get('name')} list, posting read: sponsorship not stated: ask"
        elif q["region"].search(loc):
            tier, why = "A", "remote or office open to the candidate's region"
        elif spons in src.get("welcome_sponsorship", []):
            tier, why = "A", f"{src.get('name')} list: {spons.lower()}"
        else:
            tier, why = "B", f"{src.get('name')} list: sponsorship not stated: ask"
        seen.add(key)
        if jid:
            seen_ids.add(jid)
        stats["kept"] += 1
        name = it.get("company_name", "")
        out.append({"Tier": tier, "Why": why, "Company": name, "Role": title.strip(),
                    "Location": loc, "URL": url, "In_Tracker": "yes" if key in have else "",
                    "Note": "already applied at this company: check reapply rules" if name.lower() in applied else ""})
    log.info("Lists: %d roles passed filters, %d kept; posting text read for %d (%d dropped, %d lifted to A)",
             len(listed), stats["kept"], stats["read"], stats["dropped by text"], stats["lifted by text"])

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

    # US roles at employers that hired new people on H-1B move up to tier A, also as "ask".
    h1b = us_sponsors((cfg.get("queue") or {}).get("us_h1b_exports") or [])
    if h1b:
        us = q["preferred"]
        moved = 0
        for r in out:
            if r["Tier"] == "B" and us.search(r["Location"]) and _norm_us(r["Company"]) in h1b:
                r["Tier"], r["Why"] = "A", "US employer with H-1B new-hire approvals (USCIS data): ask about sponsorship"
                moved += 1
        log.info("US H-1B data: %d roles moved to tier A", moved)

    if not a.dry_run:
        disc_path.parent.mkdir(exist_ok=True)
        disc_path.write_text(json.dumps(dict(sorted(found.items())), indent=0), encoding="utf-8")
        wd_path.write_text(json.dumps({"postings": dict(sorted(wd_cache.items()))}, indent=0),
                           encoding="utf-8")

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
    # Employers the candidate cannot work for (defence work needing clearance or citizenship).
    blocked = [r for r in out if q["drop_companies"].search(r["Company"])]
    out = [r for r in out if not q["drop_companies"].search(r["Company"])]
    if blocked:
        log.info("Dropped %d roles at blocked employers (queue.drop_companies)", len(blocked))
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

    # Apply wide: at most `tracker_max_per_company` open rows per employer, best-ranked first.
    open_rows = collections.Counter(r["Company"].strip().lower() for r in rows_t
                                     if r.get("Status") in ("APPLY", "STRETCH", "APPLIED"))
    added, capped = 0, 0
    for i, r in enumerate(out, 1):
        if r["In_Tracker"] or r["Tier"] not in q["tracker_tiers"]:
            continue
        co = r["Company"].strip().lower()
        if open_rows[co] >= q["max_per_company"]:
            capped += 1
            continue
        open_rows[co] += 1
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
    log.info("Done. Queue written: %d roles, %d new tracker rows (%d held back by the per-company cap)",
             len(out), added, capped)


if __name__ == "__main__":
    main()
