"""Read people's consent and preferences from a Notion "answers" page.

The page is a checklist: a heading per section (for example "1. Agreement"),
inside it a smaller heading per person, then bold question lines followed by
to-do boxes. This module reads which boxes are ticked and merges the result
into the `notion.people` list from the private config, so the rest of the bot
keeps working from one list.

Merge rules (kept strict on purpose):
- consent becomes "yes" only when every box under that person in the
  agreement section is ticked;
- a config consent of "no" is never overridden (someone opted out by message);
- unticking the agreement on the page drops consent back to "pending";
- people with no section on the page keep their config entry unchanged;
- if the page cannot be read, the config is used as it is.

Answers to every other question are added to the person's `answers` text,
which the fit prompt reads next to their focus line. A "fit scoring: No"
answer turns fit lines off for that person while their rows stay in scope.

No names, IDs or question texts live here. The page ID and the few question
labels the bot acts on come from the private config under `notion.answers`.
"""
from __future__ import annotations

import copy
import logging
import os
import re

import requests

log = logging.getLogger("scholarhunt")

API = "https://api.notion.com/v1"
VERSION = "2022-06-28"
_STAR = re.compile(r"\s*\N{WHITE MEDIUM STAR}\s*")


def _text(block: dict) -> str:
    kind = block.get("type")
    return "".join(t.get("plain_text", "") for t in (block.get(kind) or {}).get("rich_text") or []).strip()


def _children(block_id: str, token: str) -> list[dict] | None:
    headers = {"Authorization": f"Bearer {token}", "Notion-Version": VERSION}
    out, params = [], {"page_size": 100}
    while True:
        try:
            r = requests.get(f"{API}/blocks/{block_id}/children", headers=headers, params=params, timeout=30)
        except requests.RequestException as e:
            log.info("  Notion answers: request failed (%s)", type(e).__name__)
            return None
        if r.status_code != 200:
            log.info("  Notion answers: page returned %s", r.status_code)
            return None
        data = r.json()
        out += data.get("results", [])
        if not data.get("has_more"):
            return out
        params["start_cursor"] = data["next_cursor"]


def parse(blocks: list[dict], names: list[str]) -> dict[str, dict]:
    """{person: {"sections": {section: {question: [ticked options]}}, "boxes": {section: [(text, checked)]}}}

    Only top-level blocks are read, so the optional toggle text is ignored.
    """
    out: dict[str, dict] = {}
    section = person = question = None
    for b in blocks:
        kind, text = b.get("type"), _text(b)
        if kind in ("heading_1", "heading_2"):
            section, person, question = re.sub(r"^\d+\.\s*", "", text), None, None
        elif kind == "heading_3":
            person = text if text in names else None
            question = None
        elif person and section and kind == "paragraph" and text:
            # A bold line is a question; the "write" questions carry the answer after the colon.
            q, _, rest = text.partition(":") if "(write" in text else (text, "", "")
            question = re.sub(r"\s*\(.*?\)\s*$", "", q).strip()
            if rest.strip():
                out.setdefault(person, {"sections": {}, "boxes": {}})["sections"].setdefault(section, {})[question] = [rest.strip()]
        elif person and section and kind == "to_do":
            entry = out.setdefault(person, {"sections": {}, "boxes": {}})
            checked = bool((b.get("to_do") or {}).get("checked"))
            entry["boxes"].setdefault(section, []).append((text, checked))
            if checked and question:
                entry["sections"].setdefault(section, {}).setdefault(question, []).append(_STAR.sub("", text))
    return out


def merge(people: list[dict], parsed: dict[str, dict], acfg: dict) -> tuple[list[dict], list[str]]:
    """Config people with the page answers applied, plus one log line per change."""
    agree = acfg.get("agreement_section", "Agreement")
    fit_q = acfg.get("fit_question", "")
    merged, notes = copy.deepcopy(people), []
    for p in merged:
        got = parsed.get(p["name"])
        if not got:
            continue
        before = str(p.get("consent", "")).lower()
        boxes = got["boxes"].get(agree) or []
        if before == "no":
            pass
        elif boxes and all(c for _, c in boxes):
            p["consent"] = "yes"
        else:
            p["consent"] = "pending"
        if p["consent"] != before:
            notes.append(f"{p['name']}: consent {before or 'unset'} -> {p['consent']} (from the answers page)")
        lines = []
        for sec, qs in got["sections"].items():
            if sec == agree:
                continue
            for q, picks in qs.items():
                if fit_q and q.lower().startswith(fit_q.lower()):
                    p["fit"] = not (picks and picks[0].lower().startswith("no"))
                lines.append(f"{q}: {', '.join(picks)}")
        if lines:
            p["answers"] = "\n".join(lines)
            notes.append(f"{p['name']}: {len(lines)} answers read")
    return merged, notes


def apply(ncfg: dict) -> dict:
    """ncfg with `people` replaced by the merged list. Returns ncfg unchanged on any failure."""
    acfg = ncfg.get("answers") or {}
    page = acfg.get("page")
    token = os.environ.get(ncfg.get("token_env", "NOTION_TOKEN"))
    if not page or not token:
        return ncfg
    blocks = _children(page, token)
    if blocks is None:
        log.info("  Notion answers: unreadable, using the config as it is")
        return ncfg
    names = [p["name"] for p in ncfg.get("people") or []]
    people, notes = merge(ncfg.get("people") or [], parse(blocks, names), acfg)
    for n in notes:
        log.info("  Notion answers: %s", n)
    return {**ncfg, "people": people}
