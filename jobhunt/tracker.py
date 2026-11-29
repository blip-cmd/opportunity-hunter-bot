"""Writes picks into the root APPLICATIONS_TRACKER.csv using the existing schema."""
from __future__ import annotations

import csv
import sys
from datetime import date
from pathlib import Path

from . import verify
from .models import Job

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from add_application import FIELDNAMES, TRACKER_PATH, add_row, cv_file  # noqa: E402

CV_PROFILE = {"data": "data", "software": "software", "ml": "ai / ml", "robotics": "robotics"}


def existing_urls() -> set[str]:
    if not TRACKER_PATH.exists():
        return set()
    with open(TRACKER_PATH, newline="", encoding="utf-8") as f:
        return {(r.get("Job_URL") or "").strip().rstrip("/").lower() for r in csv.DictReader(f)}


def gates_text(g: dict) -> str:
    return ", ".join(f"{k.title()} [{g.get(k, '?')}]" for k in ("location", "timeline", "level", "direction"))


def add_job(job: Job, next_action: str) -> bool:
    """Append one job; returns False if its URL is already tracked."""
    if job.url.strip().rstrip("/").lower() in existing_urls():
        return False
    l = job.llm or {}
    add_row(
        company=job.company,
        role=job.title,
        location=job.location,
        status=l.get("status", "STRETCH"),
        score=f"{l.get('score', '?')}/10",
        gates=gates_text(l.get("gates") or {}),
        prereqs=l.get("prerequisites_blockers", "Unknown") + (
            f' | Eligible from home: {verify.summary(job)}' if l.get("eligibility") else ""),
        gaps=l.get("gaps", ""),
        cv_profile=CV_PROFILE.get(l.get("cv_profile", ""), l.get("cv_profile", "software")),
        work_type="contract" if job.kind == "contract" else l.get("work_type", ""),
        deadline=l.get("deadline") or job.deadline or "Rolling",
        job_url=job.url,
        next_action=next_action,
        cover_note=l.get("cover_note", ""),
        date_str=date.today().isoformat(),
    )
    return True


def add_watch(name: str, url: str, opens: str, cv_profile: str, note: str,
              status: str = "WATCH", work_type: str = "") -> bool:
    if url.strip().rstrip("/").lower() in existing_urls():
        return False
    add_row(
        company=name.split(":")[0],
        role=name,
        location="See programme page",
        status=status,
        score="?/10",
        cv_profile=cv_profile,
        work_type=work_type,
        deadline=f"Expected to open {opens}",
        job_url=url,
        next_action=f"Watchlist: emailed when the page shows applications open (expected {opens})",
        cover_note=note,
        date_str=date.today().isoformat(),
    )
    return True


def add_platform(name: str, url: str, how: str, note: str) -> bool:
    """One tracker row per gig platform (Mercor, micro1): sign up once, matches arrive by email."""
    if not url or url.strip().rstrip("/").lower() in existing_urls():
        return False
    add_row(
        company=name,
        role=f"{name}: talent platform (assessments, matches emailed)",
        location="Remote (contract)",
        status="PLATFORM",
        score="?/10",
        cv_profile="ai / ml / software",
        work_type="contract",
        deadline="Rolling",
        job_url=url,
        next_action=how or "Sign up and take the assessments, then set signed_up: true in search/config.yaml",
        cover_note=note,
        date_str=date.today().isoformat(),
    )
    return True


def flip_to_apply(name: str, url: str, next_action: str) -> bool:
    """Set the programme's tracker row to APPLY, keeping Work_Type and CV_File filled in.

    Returns True when a row changed. A row that is already APPLY is left alone."""
    if not TRACKER_PATH.exists():
        return False
    with open(TRACKER_PATH, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    target = url.strip().rstrip("/").lower()
    row = next((r for r in rows if (r.get("Job_URL") or "").strip().rstrip("/").lower() == target), None)
    if row is None:
        add_row(company=name.split(":")[0], role=name, location="See programme page", status="APPLY",
                score="?/10", job_url=url, next_action=next_action, work_type="home",
                deadline="Open now", date_str=date.today().isoformat())
        return True
    if row.get("Status") == "APPLY":
        return False
    row.update(Status="APPLY", Next_Action=next_action, Deadline="Open now")
    row["Work_Type"] = row.get("Work_Type") or "home"
    row["CV_File"] = row.get("CV_File") or cv_file(row.get("CV_Profile") or "software")
    with open(TRACKER_PATH, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES)
        w.writeheader()
        w.writerows(rows)
    return True
