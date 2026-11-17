"""Intake router — decide what a pasted link means BEFORE executing anything.

One link → one PLAN with routes:
  job_flow    — LinkedIn JD exists (direct or twin of an ATS link) → the normal
                JD → fit → people → notes pipeline, plus JD-text emails.
  ats_job     — a Greenhouse job-board link (fetched from the boards API, no
                LinkedIn twin required) → the same JD → fit → people → notes flow.
  poster_note — ALWAYS: the post author gets a connect note (house choice).
  email       — an application email was found in the post/JD text.
Deterministic (no LLM). `pipeline._run` executes the plan; `cli intake <url>`
prints it dry.
"""
import re

import posts
from core import greenhouse_job, zoho_job, clanx_job
from emails import emails_in_text

JOB_ID_RE = re.compile(r"/jobs/view/(\d+)")


def decide(url: str, stats: dict | None = None) -> dict:
    stats = stats if stats is not None else {}
    plan: dict = {"link": url, "actions": []}

    if posts.is_post_url(url):
        plan["kind"] = "post"
        post = posts.extract(url, stats)
        text = post.get("text", "")
        plan["company"] = posts._company_from_text(text)
        plan["author"] = post.get("author", {})
        plan["titles"] = post.get("titles", {})
        plan["external"] = [i.get("final", "") for i in post.get("external", [])]
        plan["mentions"] = post.get("mentions", [])
        plan["emails"] = emails_in_text(text)
        jobs = post.get("jobs", {})
        plan["jobs"] = {jid: {"title": item.get("title", ""), "li_title": item.get("li_title", ""),
                              "ats": item.get("final", "")}
                        for jid, item in jobs.items()}
        chosen = post.get("chosen", {})
        if jobs:
            plan["actions"].append({
                "type": "job_flow",
                "job_id": chosen.get("id") or sorted(jobs)[0],
                "title": chosen.get("title", ""),
                "others_skipped": [jid for jid in jobs if jid != (chosen.get("id") or sorted(jobs)[0])],
            })
            job_id = plan["actions"][0]["job_id"]
            if job_id in plan["jobs"] and plan["jobs"][job_id].get("ats"):
                plan["actions"].append({"type": "email_check", "ats": plan["jobs"][job_id]["ats"]})
        plan["actions"].append({"type": "poster_note", "author": plan["author"]})
        if plan["emails"]:
            plan["actions"].append({"type": "email", "to": plan["emails"][0],
                                    "others": plan["emails"][1:]})
        if not plan["actions"]:
            plan["actions"] = [{"type": "report"}]
        return plan

    g = greenhouse_job(url or "")
    if g:
        plan.update(kind="job_ats", job_id=g[1], board=g[0])
        plan["actions"] = [{"type": "job_flow", "job_id": g[1], "title": ""},
                           {"type": "email_check"}]
        return plan

    z = zoho_job(url or "")
    if z:
        plan.update(kind="job_ats", job_id=z[1], portal=z[0])
        plan["actions"] = [{"type": "job_flow", "job_id": z[1], "title": ""},
                           {"type": "email_check"}]
        return plan

    c = clanx_job(url or "")
    if c:
        plan.update(kind="job_ats", job_id=c, portal="clanx")
        plan["actions"] = [{"type": "job_flow", "job_id": c, "title": ""},
                           {"type": "email_check"}]
        return plan

    m = JOB_ID_RE.search(url or "")
    if m:
        plan.update(kind="job", job_id=m.group(1))
        plan["actions"] = [{"type": "job_flow", "job_id": m.group(1), "title": ""},
                           {"type": "email_check"}]
        return plan

    plan["kind"] = "unknown"
    plan["actions"] = [{"type": "report"}]
    return plan


def describe(plan: dict) -> str:
    """One-line-per-action render for logs / `cli intake`."""
    lines = [f"intake: {plan['kind']} link — {plan['link'][:70]}"]
    if plan.get("company"):
        lines.append(f"  company: {plan['company']}")
    for a in plan["actions"]:
        t = a["type"]
        if t == "job_flow":
            jid, title = a.get("job_id", ""), (a.get("title") or "")[:50]
            others = a.get("others_skipped") or []
            lines.append(f"  → job_flow: {jid} '{title}'" + (f" (skipped: {len(others)})" if others else ""))
        elif t == "poster_note":
            au = a.get("author") or {}
            if au.get("url"):
                lines.append(f"  → poster_note: {au.get('name', '?')} — ({(au.get('headline') or '')[:50]})")
            else:
                lines.append("  → poster_note: author unavailable — skipped")
        elif t == "email":
            lines.append(f"  → email: {a['to']}" + (f" (+{len(a.get('others', []))} more)" if a.get("others") else ""))
        elif t == "email_check":
            lines.append("  → email_check: scan JD text for application emails")
        elif t == "report":
            lines.append("  → report: no runnable route found for this link")
    if plan.get("external"):
        lines.append(f"  (external ATS links: {', '.join(u.split('//')[1][:40] for u in plan['external'][:3])})")
    if plan.get("emails"):
        lines.append(f"  (addresses seen: {', '.join(plan['emails'][:3])})")
    return "\n".join(lines)
