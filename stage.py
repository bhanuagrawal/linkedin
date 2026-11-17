"""STAGING — the ceiling of this system.

Writes STAGED rows to the ledger + commits. Workflow runs do not send invites;
the separate one-time request path is intentionally outside this module.
"""
import json

from core import CFG, Ledger, State, git_commit, person_type
from tracker import ensure as tracker_ensure


def stage_rows(rows: list[dict], req: dict) -> str:
    """rows: [{name, headline, degree, url, note}], req: {title, company, location, id, posted}."""
    ledger = Ledger(CFG["paths"]["ledger"])
    state = State(CFG["paths"]["state_dir"])
    # Existing unsent rows are reusable queue entries; only avoid duplicating
    # active rows or people already verified as sent.
    used = ledger.active_handles() | ledger.sent_handles()
    limit = CFG["people"]["stage_limit"]
    written = []

    for r in rows:
        handle = r["url"].rstrip("/").split("/in/")[-1]
        if handle in used:
            continue
        if len(written) >= limit:
            break
        role = f"{req['title'][:60]} ({req.get('location', '')[:30]}, {req.get('id', '')}, {req.get('posted', '')})"
        person = f"{r['name']} ({r.get('headline', '')[:60]}, {r.get('degree', '')})"
        ptype = person_type(r.get("headline", ""))
        label = "Consideration" if ptype == "recruiter" else "Referral"
        ledger.append(req["company"], role, r["url"], person,
                      f"{label} — {ptype} connect note drafted ({len(r['note'])} chars): \"{r['note']}\"",
                      "STAGED — awaiting manual send")
        used.add(handle)
        written.append(r["name"])

    if written:
        state.mark(state.seen_reqs, [req.get("id", "")])
        # Tracker: the job now has drafted notes — visible in the CSV tracker
        # (status stays "no action yet" until a tab is opened for it).
        # Link: the career-site/ATS URL for off-LinkedIn postings (Greenhouse,
        # Zoho, ClanX), else the LinkedIn job URL.
        apply_href = (req.get("apply_href") or "").strip()
        link = apply_href if apply_href.startswith("http") and "linkedin.com" not in apply_href \
            else f"https://www.linkedin.com/jobs/view/{req.get('id', '')}/"
        tracker_ensure({"id": req.get("id", ""), "company": req.get("company", ""),
                        "role": req.get("title", ""), "link": link})
        committed = git_commit(f"outreach: stage {len(written)} connect notes — {req.get('company', '')} (manual send queue)")
        return f"staged {len(written)}: {', '.join(written)} | committed={committed}"
    return "nothing staged (all candidates already contacted)"


def reconcile(staged: list[dict], sent_text: str) -> list[dict]:
    """Read-only: compare staged rows against the sent-invitations page text.

    A row counts as SENT when its name is followed (a few hundred chars, which
    covers the card's headline/timestamp) by any pending-invite timestamp —
    'Sent just now|today|N minutes/hours/days/weeks ago'.
    """
    import re as _re
    ts = _re.compile(r"Sent (just now|today|\d+\s?\w+ ago)")
    out = []
    for row in staged:
        name = row["person"].split("(")[0].strip()
        sent = False
        if name:
            i = sent_text.find(name)
            while i != -1 and not sent:
                sent = bool(ts.search(sent_text[i:i + 500]))
                i = sent_text.find(name, i + 1)
        out.append({"name": name, "company": row["company"], "sent": sent, "person": row["person"]})
    return out
