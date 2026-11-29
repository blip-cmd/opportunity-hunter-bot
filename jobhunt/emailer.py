"""Builds the ranked digest (HTML email + markdown copy) and sends it via Gmail SMTP."""
from __future__ import annotations

import html
import logging
import os
import smtplib
import ssl
from datetime import date
from email.message import EmailMessage

from . import verify
from .models import Job

log = logging.getLogger("jobhunt")
E = html.escape

# CV file names live in the private config (email.cv_files); generic defaults here
# so the public runner repo carries no personal details.
CV_FILES = {"data": "Data CV", "software": "Software CV", "ml": "ML CV", "robotics": "Robotics CV"}


HOME = "home country"


def set_home(name: str) -> None:
    global HOME
    HOME = name


CV_BASE_URL = ""


def set_cv_base(url: str | None) -> None:
    global CV_BASE_URL
    CV_BASE_URL = (url or "").rstrip("/")


def cv_name(j: Job) -> str:
    return CV_FILES.get((j.llm or {}).get("cv_profile", ""), "General 2-page CV")


def cv_link(j: Job) -> str:
    name = cv_name(j)
    return f'<a href="{E(CV_BASE_URL)}/{E(name)}">{E(name)}</a>' if CV_BASE_URL and name.endswith(".pdf") else E(name)


def programme_cv(profile: str) -> str:
    """CV for a programme's cv_profile, using the same precedence as the tracker's CV_File column."""
    p = (profile or "").lower()
    key = next((k for k in ("ml", "robotics", "iot", "data", "software") if k in p), "")
    return CV_FILES.get("robotics" if key == "iot" else key, "General 2-page CV")


def set_cv_files(mapping: dict | None) -> None:
    if mapping:
        CV_FILES.update(mapping)


def _card(rank: int, j: Job) -> str:
    l = j.llm or {}
    g = l.get("gates") or {}
    gate_html = " ".join(
        f'<span style="padding:2px 6px;border-radius:4px;font-size:12px;background:'
        f'{"#d9f2e3" if v == "pass" else "#fff1cc" if v == "flag" else "#fde0dc"}">{E(k)}: {E(str(v))}</span>'
        for k, v in g.items()
    )
    posted = f"{j.age_days():.0f} days ago" if j.age_days() is not None else "date unknown"
    return f"""
<div style="border:1px solid #ddd;border-radius:8px;padding:14px 16px;margin:0 0 14px">
  <div style="font-size:13px;color:#666">#{rank} &middot; score {l.get('score', '?')}/10 &middot; {E(l.get('status', ''))} &middot; {E(j.source)} &middot; posted {posted}</div>
  <div style="font-size:18px;font-weight:600;margin:4px 0">{E(j.title)}</div>
  <div style="font-size:14px;margin-bottom:8px"><b>{E(j.company)}</b> &middot; {E(j.location)}</div>
  <div style="margin-bottom:8px">{gate_html}</div>
  <p style="margin:4px 0"><b>The role:</b> {E(l.get('role_summary', ''))}</p>
  <p style="margin:4px 0"><b>Why you:</b> {E(l.get('why_fit', ''))}</p>
  <p style="margin:4px 0"><b>Gaps:</b> {E(l.get('gaps', ''))}</p>
  <p style="margin:4px 0"><b>Blockers:</b> {E(l.get('prerequisites_blockers', ''))}</p>
  <p style="margin:4px 0"><b>Open to {E(HOME)}:</b> {E(verify.summary(j))}</p>
  <p style="margin:4px 0"><b>Lead with:</b> {E(l.get('cover_note', ''))}</p>
  <p style="margin:4px 0"><b>CV to send:</b> {cv_link(j)} &middot; <b>Deadline:</b> {E(str(l.get('deadline', 'Rolling')))}</p>
  <p style="margin:10px 0 0"><a href="{E(j.url)}" style="background:#1a56db;color:#fff;padding:8px 14px;border-radius:6px;text-decoration:none">Open and apply</a></p>
</div>"""


def build(picks: list[Job], runners_up: list[Job], alerts: list[dict], stats: dict,
          excluded: list[Job] | None = None, gigs: list[Job] | None = None,
          programmes: list[dict] | None = None, platforms: list[dict] | None = None) -> tuple[str, str, str]:
    excluded, gigs, programmes, platforms = excluded or [], gigs or [], programmes or [], platforms or []
    today = date.today().isoformat()
    subject = f"Job picks {today}: " + (
        ", ".join(dict.fromkeys(j.company for j in picks[:3] + gigs[:3])) if picks or gigs else "no strong matches this round"
    )
    if programmes:
        subject = ("Ghana programme now open: "
                   + ", ".join(dict.fromkeys(a["name"].split(":")[0] for a in programmes)) + ". " + subject)
    prog_html = ""
    if programmes:
        rows = "".join(
            f'<li><b>{E(a["name"])}</b> &middot; <a href="{E(a["link"])}">{E(a["link"])}</a><br>'
            f'&ldquo;{E(a["quote"])}&rdquo;<br><b>CV to send:</b> {E(programme_cv(a.get("cv_profile", "")))}</li>'
            for a in programmes
        )
        prog_html = f"<h3>Ghana programmes: now open</h3><ul>{rows}</ul>"
    cards = "".join(_card(i + 1, j) for i, j in enumerate(picks)) or "<p>No new roles cleared the bar this round.</p>"
    gig_html = "<h3>Contracts and side gigs</h3>" + (
        "".join(_card(i + 1, j) for i, j in enumerate(gigs)) or "<p>No new contracts cleared the bar this round.</p>")
    plat_html = ""
    if platforms:
        items = ""
        for p in platforms:
            ex = "".join(f'<li><a href="{E(u)}">{E(t)}</a>{" &middot; " + E(pay) if pay else ""}</li>' for t, pay, u in p["examples"])
            items += (f'<div style="border:1px solid #ddd;border-radius:8px;padding:12px 16px;margin:0 0 12px">'
                      f'<div style="font-size:17px;font-weight:600">{E(p["name"])}</div>'
                      f'<p style="margin:4px 0">{E(p["note"])}</p><p style="margin:4px 0">{E(p["how"])}</p>'
                      f'<p style="margin:4px 0"><b>{p["open_now"]}</b> listings match your skills right now'
                      f'{"; for example:" if ex else "."}</p>{"<ul>" + ex + "</ul>" if ex else ""}'
                      f'<p style="margin:8px 0 0"><a href="{E(p["signup_url"])}" style="background:#1a56db;color:#fff;padding:8px 14px;border-radius:6px;text-decoration:none">Sign up and take the assessments</a></p></div>')
        plat_html = ("<h3>Gig platforms: sign up once, they email you matches</h3>"
                     '<p style="color:#555;margin-top:0">Set <code>signed_up: true</code> for a platform in search/config.yaml to stop this reminder.</p>' + items)
    alert_html = ""
    if alerts:
        rows = "".join(
            f'<li><b>{E(a["name"])}</b>: {E(a["detail"])} <a href="{E(a["url"])}">programme page</a></li>'
            for a in alerts
        )
        alert_html = f"<h3>Programme watchlist</h3><ul>{rows}</ul>"
    ru_html = ""
    if runners_up:
        rows = "".join(
            f'<li>{(j.llm or {}).get("score", "?")}/10 &middot; <a href="{E(j.url)}">{E(j.title)}</a> at {E(j.company)} ({E(j.location)}) &middot; {E(HOME)}: {E(((j.llm or {}).get("eligibility") or {}).get("eligible", "not checked"))} &middot; CV: {cv_link(j)}</li>'
            for j in runners_up
        )
        ru_html = f"<h3>Also worth a look (added to tracker)</h3><ul>{rows}</ul>"
    ex_html = ""
    if excluded:
        rows = "".join(
            f'<li>{(j.llm or {}).get("score", "?")}/10 &middot; <a href="{E(j.url)}">{E(j.title)}</a> at {E(j.company)}: {E(verify.summary(j))}</li>'
            for j in excluded
        )
        ex_html = (f"<h3>Left out: judged not open to {E(HOME)}</h3>"
                   f'<p style="color:#555;margin-top:0">The AI read the posting and decided you cannot apply. Open one if the quote looks wrong.</p><ul>{rows}</ul>')
    stat_line = " &middot; ".join(f"{k}: {v}" for k, v in stats.items())
    body = f"""<div style="font-family:Segoe UI,Arial,sans-serif;max-width:680px;color:#111">
<h2 style="margin-bottom:4px">Your top picks for {today}</h2>
<p style="color:#555;margin-top:0">Ranked by fit. Apply to these first. All are in APPLICATIONS_TRACKER.csv.</p>
{prog_html}<h3>Jobs: remote or visa sponsored first</h3>{cards}{gig_html}{plat_html}{alert_html}{ru_html}{ex_html}
<p style="color:#888;font-size:12px;margin-top:24px">{stat_line}<br>Sources include Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Amazon, Mercor, micro1, Remotive, RemoteOK, Himalayas, Jobicy, Arbeitnow, Working Nomads, We Work Remotely, Hacker News, opportunity feeds and JobSpy.</p>
</div>"""

    md = [f"# Job picks {today}", ""]
    if programmes:
        md += ["## Ghana programmes: now open", *[
            f"- {a['name']}: {a['link']}\n  \"{a['quote']}\"\n  CV to send: {programme_cv(a.get('cv_profile', ''))}"
            for a in programmes], ""]
    for i, j in enumerate(picks + gigs, 1):
        l = j.llm or {}
        md += [
            f"## {i}. {'[contract] ' if i > len(picks) else ''}{j.title} at {j.company} ({l.get('score', '?')}/10, {l.get('status', '')})",
            f"- Location: {j.location}",
            f"- Link: {j.url}",
            f"- Why: {l.get('why_fit', '')}",
            f"- Gaps: {l.get('gaps', '')}",
            f"- Blockers: {l.get('prerequisites_blockers', '')}",
            f"- Open to {HOME}: {verify.summary(j)}",
            f"- Lead with: {l.get('cover_note', '')}",
            f"- CV: {cv_name(j)}",
            "",
        ]
    if platforms:
        md += ["## Gig platforms: sign up once, they email you matches", *[
            f"- {p['name']}: {p['signup_url']} ({p['open_now']} listings match now). {p['how']}"
            + "".join(f"\n  - {t} {pay} {u}" for t, pay, u in p["examples"]) for p in platforms], ""]
    if alerts:
        md += ["## Watchlist", *[f"- {a['name']}: {a['detail']} {a['url']}" for a in alerts], ""]
    if runners_up:
        md += ["## Also found", *[f"- {(j.llm or {}).get('score', '?')}/10 {j.title} at {j.company} (CV: {cv_name(j)}): {j.url}" for j in runners_up], ""]
    if excluded:
        md += [f"## Left out: judged not open to {HOME}", *[f"- {(j.llm or {}).get('score', '?')}/10 {j.title} at {j.company}: {verify.summary(j)} {j.url}" for j in excluded], ""]
    md.append(f"_{stat_line.replace(' &middot; ', ' | ')}_")
    return subject, body, "\n".join(md)


def send(subject: str, html_body: str, text_body: str, to: str) -> bool:
    user = os.environ.get("GMAIL_ADDRESS") or to
    pwd = os.environ.get("GMAIL_APP_PASSWORD")
    if not pwd:
        log.warning("GMAIL_APP_PASSWORD not set; email not sent (digest still saved).")
        return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, f"Job Hunter <{user}>", to
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as s:
        s.login(user, pwd.replace(" ", ""))
        s.send_message(msg)
    log.info("Email sent to %s", to)
    return True
