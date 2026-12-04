"""Free-tier LLM scoring with provider fallback.

Order (all OpenAI-compatible chat endpoints, all free with no credit card):
  1. Google Gemini - GEMINI_API_KEY from aistudio.google.com/apikey
  2. Groq          - GROQ_API_KEY from console.groq.com/keys
  3. OpenRouter    - OPENROUTER_API_KEY from openrouter.ai/keys (":free" models)
Set at least one. Each variable may hold several comma-separated keys: they are
used in turn, a key that hits a per-minute limit is rested while the next one
works, and a key whose daily quota is gone is retired for the run.
If none is set or all are exhausted, jobs keep their
keyword score only (capped so they never outrank AI-reviewed jobs).
GitHub Models was the original first choice but GitHub retired it on 2026-07-30.

Model names can be overridden without code changes via GEMINI_MODEL,
GROQ_MODEL and OPENROUTER_MODEL, in case a provider renames its models.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time

import requests

from .models import Job

log = logging.getLogger("jobhunt")

PROVIDERS = [
    {
        "name": "gemini",
        "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "key_env": "GEMINI_API_KEY",
        # A "latest" alias survives model retirements (gemini-2.5-flash closed to new keys in Nov 2026).
        "model": os.environ.get("GEMINI_MODEL") or "gemini-flash-lite-latest",
        "min_interval": 6.5,  # free tier: ~10 requests/minute
    },
    {
        "name": "groq",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key_env": "GROQ_API_KEY",
        "model": os.environ.get("GROQ_MODEL") or "llama-3.3-70b-versatile",
        "min_interval": 2.5,  # free tier: ~30 requests/minute
    },
    {
        "name": "openrouter",
        "url": "https://openrouter.ai/api/v1/chat/completions",
        "key_env": "OPENROUTER_API_KEY",
        "model": os.environ.get("OPENROUTER_MODEL") or "meta-llama/llama-3.3-70b-instruct:free",
        "min_interval": 4.0,  # free models: ~20 requests/minute
    },
]

SYSTEM = """You are a blunt, accurate career advisor screening job postings for one specific candidate.
You judge fit honestly: never inflate scores, never invent facts about the candidate.
Reply with ONE JSON object only, no markdown."""

USER_TMPL = """CANDIDATE PROFILE
{profile}

JOB POSTING
Company: {company}
Title: {title}
Location: {location}
Source: {source}
Posted: {posted}
Description:
{description}

Evaluate this posting for the candidate. Return JSON with exactly these keys:
{{
 "score": integer 0-10 (10 = near-certain strong fit he can realistically get; 7 = good shot; 5 = long shot; <=3 = not worth time),
 "status": "APPLY" (open now and realistic) | "STRETCH" (open now, long shot but worth it) | "WATCH" (programme not open yet / talent pool / future intake) | "SKIP",
 "gates": {{"location": "pass|flag|fail", "timeline": "pass|flag|fail", "level": "pass|flag|fail", "direction": "pass|flag|fail"}},
 "work_type": "contract" (freelance, part-time or per-task work, AI training gigs) | "remote" (remote job open to his country) | "sponsored" (visa sponsorship or relocation stated) | "onsite" (office or hybrid abroad, sponsorship not stated) | "home" (on-site in his own country) | "region" (on-site in another country of his home region, as the profile names it) | "unclear",
 "cv_profile": "data" | "software" | "ml" | "robotics",
 "org_size": "startup" (early stage or under about 50 people) | "small" (about 50 to 250) | "mid" | "large" (famous or over a few thousand people) | "unknown",
 "role_summary": "one short sentence on what the job actually is",
 "why_fit": "one sentence citing his concrete matching evidence",
 "prerequisites_blockers": "work authorization, NSS, degree or other hard requirements; 'None' if none",
 "gaps": "main gaps vs requirements, short",
 "cover_note": "one sentence: which of his projects/experience to lead with",
 "deadline": "deadline or opening date if stated, else 'Rolling'"
}}
Rules: location gate FAILS if the role requires existing work authorization he lacks (e.g. US-only, EU citizens only) and offers no sponsorship or worldwide remote.
A paid contract or AI-training gig is as valuable as a job: judge it on fit, pay and whether he meets the stated requirements, not on career ladder.
Level gate FAILS if it needs 3+ years of professional experience. Senior/staff/lead roles are SKIP.
Company size and fame never move the score: no points for a famous name, none taken off because a company is small, young or unfamiliar. Famous names are the most contested openings, so a startup or small firm where he fits is at least as realistic a shot. A short or plain posting is missing detail, not a bad sign. Only concrete red flags count against a small company (no verifiable website or product, unpaid work presented as a job, fees charged to applicants); name them in prerequisites_blockers.
If it is a fellowship, scholarship or programme rather than a job, judge it the same way."""


class Scorer:
    def __init__(self, profile: str, max_calls: int):
        self.profile = profile
        self.max_calls = max_calls
        self.calls = 0
        self.last_call = 0.0
        self.providers = []
        for p in PROVIDERS:
            keys = [k.strip() for k in (os.environ.get(p["key_env"]) or "").split(",") if k.strip()]
            for i, key in enumerate(dict.fromkeys(keys)):
                name = p["name"] if i == 0 else f'{p["name"]}#{i + 1}'
                self.providers.append({**p, "provider": p["name"], "name": name, "key": key})
        self.dead: set[str] = set()
        self.resting: dict[str, float] = {}  # key slot -> time it may be used again
        if self.providers:
            log.info("LLM providers available: %s", [p["name"] for p in self.providers])
        else:
            log.warning("No AI key set (GEMINI_API_KEY, GROQ_API_KEY or OPENROUTER_API_KEY). "
                        "Using keyword scores only. See search/HUMAN_TASKS.md.")

    @property
    def available(self) -> bool:
        return self.calls < self.max_calls and any(p["name"] not in self.dead for p in self.providers)

    def usable(self) -> list[dict]:
        """Live key slots in preference order. Rested slots go last, so a run never stalls."""
        now = time.time()
        live = [p for p in self.providers if p["name"] not in self.dead]
        return [p for p in live if self.resting.get(p["name"], 0) <= now] +                [p for p in live if self.resting.get(p["name"], 0) > now]

    def _has_spare(self, p: dict) -> bool:
        now = time.time()
        return any(q is not p and q["name"] not in self.dead and self.resting.get(q["name"], 0) <= now
                   for q in self.providers)

    def _chat(self, p: dict, messages: list[dict]) -> str | None:
        wait = p["min_interval"] - (time.time() - self.last_call)
        if wait > 0:
            time.sleep(wait)
        for attempt in range(3):
            self.last_call = time.time()
            try:
                r = requests.post(
                    p["url"],
                    headers={"Authorization": f"Bearer {p['key']}", "Content-Type": "application/json"},
                    json={"model": p["model"], "messages": messages, "temperature": 0.1, "max_tokens": 1500},
                    timeout=60,
                )
            except requests.RequestException as e:
                log.info("%s network error or timeout: %s", p["name"], type(e).__name__)
                time.sleep(5)
                continue
            if r.status_code in (500, 502, 503, 504) and self._has_spare(p):
                # Overloaded: rest this slot and let the next key or provider answer.
                self.resting[p["name"]] = time.time() + 60
                log.info("%s overloaded (%s); trying next key", p["name"], r.status_code)
                return None
            if r.status_code == 429:
                retry = r.headers.get("retry-after")
                # Short waits are per-minute limits; long ones mean the daily quota is gone.
                if retry and retry.isdigit() and int(retry) <= 65 and attempt < 2:
                    if self._has_spare(p):
                        # Another key or provider is free: rest this one instead of waiting.
                        self.resting[p["name"]] = time.time() + int(retry) + 1
                        log.info("%s per-minute limit hit; trying next key", p["name"])
                        return None
                    time.sleep(int(retry) + 1)
                    continue
                log.warning("%s rate-limited (daily quota likely used); switching provider", p["name"])
                self.dead.add(p["name"])
                return None
            if r.status_code in (401, 403, 404):
                log.warning("%s unavailable (%s): %s", p["name"], r.status_code, r.text[:150])
                self.dead.add(p["name"])
                return None
            if r.status_code >= 400:
                log.debug("%s error %s: %s", p["name"], r.status_code, r.text[:200])
                time.sleep(3)
                continue
            try:
                return r.json()["choices"][0]["message"]["content"]
            except (KeyError, IndexError, ValueError):
                # Non-JSON or malformed body (e.g. a proxy stub): this provider is unusable here.
                log.warning("%s returned a non-API response (%s); switching provider",
                            p["name"], r.text[:40].replace("\n", " "))
                self.dead.add(p["name"])
                return None
        return None

    @staticmethod
    def _parse(text: str) -> dict | None:
        if not text:
            return None
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return None
        try:
            d = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
        try:
            d["score"] = max(0, min(10, int(round(float(d.get("score", 0))))))
        except (TypeError, ValueError):
            return None
        d["status"] = str(d.get("status", "SKIP")).upper()
        if d["status"] not in {"APPLY", "STRETCH", "WATCH", "SKIP"}:
            d["status"] = "SKIP"
        d["org_size"] = str(d.get("org_size") or "unknown").lower()
        if d["org_size"] not in {"startup", "small", "mid", "large", "unknown"}:
            d["org_size"] = "unknown"
        return d

    def score(self, job: Job) -> dict | None:
        if not self.available:
            return None
        messages = [
            {"role": "system", "content": SYSTEM},
            {
                "role": "user",
                "content": USER_TMPL.format(
                    profile=self.profile,
                    company=job.company,
                    title=job.title,
                    location=job.location,
                    source=job.source,
                    posted=job.posted.date().isoformat() if job.posted else "unknown",
                    description=(job.description or "")[:12000],
                ),
            },
        ]
        return self._first_answer(messages, self._parse)

    def ask(self, system: str, user: str) -> dict | None:
        """One extra JSON question outside the scoring budget (used by verify.py)."""
        def parse(text: str | None) -> dict | None:
            m = re.search(r"\{.*\}", text or "", re.S)
            try:
                return json.loads(m.group(0)) if m else None
            except json.JSONDecodeError:
                return None
        return self._first_answer([{"role": "system", "content": system}, {"role": "user", "content": user}], parse)

    def _first_answer(self, messages: list[dict], parse) -> dict | None:
        for p in self.usable():
            if p["name"] in self.dead:
                continue
            self.calls += 1
            out = parse(self._chat(p, messages))
            if out:
                out["model"] = p["provider"]
                return out
        return None
