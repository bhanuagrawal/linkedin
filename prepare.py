"""Prepare staged invites and send the batch after ONE explicit approval.

Two send modes, both requiring an explicit user confirmation:
- prepare(): opens pre-filled invite tabs and stops at the Send button. Stale
  invite tabs from older/abandoned runs are swept first (never a STAGED one).
- send_all(): after a single user 'approved', clicks Send for the whole staged
  batch at once — in the already-open pre-filled tabs, re-opening + re-filling
  only where no live tab exists. Every tab is closed on a verified SENT and the
  whole batch leaves no invite tabs behind (Chrome tab bloat freezes the Mac).

Safety:
- prepare() never clicks Send/Connect-final; send_all() requires confirm=true
  obtained from a single explicit user approval of the full previewed batch.
- The one-time path requires explicit confirmation and never uses the ledger.
- Rows whose note fails the house evals are NOT prepared or sent (needs_redraft).
- Only rows that passed the same preview shown to the user are ever sent.
"""
import json
import os
import re
import subprocess
import time
import urllib.parse
from datetime import datetime

from core import CFG, Ledger, git_commit, state_dir
from evals import eval_note
from tracker import set_status as tracker_set_status, ensure as tracker_ensure
from browser_host import delegation_response, uses_browser_control
from scrape import Browser

NOTE_RE = re.compile(r'drafted \(\d+ chars\):\s*"(.*)"\s*$')
HANDLE_RE = re.compile(r"/in/([^/?#]+)")
VANITY_RE = re.compile(r"[?&]vanityName=([^&#]+)")
INVITE_TAB_RE = re.compile(r"linkedin\.com/preload/custom-invite")
JOB_ID_RE = re.compile(r"\b(\d{6,10})\b")


def _reach_out(rows: list[dict]) -> None:
    """Tabs were opened (and/or sent) for these rows → their jobs are 'reached out'."""
    # Report rows may carry only name/url (no 'role') — enrich from the ledger.
    if not any(JOB_ID_RE.search(r.get("role", "")) for r in rows):
        by_url = {r["url"]: r for r in staged_notes()}
        rows = [{**by_url.get(r.get("url", ""), r)} for r in rows]
    seen = set()
    for r in rows:
        jid_m = JOB_ID_RE.search(r.get("role", ""))
        if not jid_m or jid_m.group(1) in seen:
            continue
        jid = jid_m.group(1)
        seen.add(jid)
        tracker_ensure({"job_id": jid, "company": r.get("company", ""),
                        "role": r.get("role", ""), "link": ""})
        tracker_set_status(jid, "reached out")

STAGE_JS = r"""
({name, note}) => {
  const visible = e => e && e.getClientRects && e.getClientRects().length > 0;
  const deep = pred => {
    let found = null;
    const walk = root => {
      if (found) return;
      const els = root.querySelectorAll ? [...root.querySelectorAll('*')] : [];
      for (const e of els) if (!found && pred(e)) { found = e; return; }
      for (const e of els) if (e.shadowRoot) walk(e.shadowRoot);
    };
    walk(document);
    return found;
  };
  const allDeep = pred => {
    const out = [];
    const walk = root => {
      const els = root.querySelectorAll ? [...root.querySelectorAll('*')] : [];
      for (const e of els) { if (pred(e)) out.push(e); if (e.shadowRoot) walk(e.shadowRoot); }
    };
    walk(document);
    return out;
  };
  const label = e => (e.getAttribute?.('aria-label') || '').trim();
  const text = e => (e.textContent || '').replace(/\s+/g, ' ').trim();
  const target = new RegExp(name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i');

  if (deep(e => visible(e) && /pending/i.test(label(e) + ' ' + text(e)))) return 'PENDING';
  if (deep(e => visible(e) && /message/i.test(label(e)) && !/connect/i.test(label(e)))) {
    const connect = deep(e => visible(e) && /to connect/i.test(label(e)) && target.test(label(e)));
    if (!connect) return 'ALREADY_CONNECTED';
  }

  let connect = deep(e => visible(e) && /to connect/i.test(label(e)) && target.test(label(e)));
  if (!connect) {
    const mores = allDeep(e => visible(e) && /^(more|more actions)$/i.test(label(e)));
    for (const more of mores) {
      more.click();
      connect = deep(e => visible(e) && /to connect/i.test(label(e)) && target.test(label(e)));
      if (connect) break;
    }
  }
  if (!connect) return 'NO_CONNECT';
  connect.click();
  return 'CONNECT_CLICKED';
}
"""

FILL_NOTE_JS = r"""
({note}) => {
  const visible = e => e && e.getClientRects && e.getClientRects().length > 0;
  const deep = pred => {
    let found = null;
    const walk = root => {
      if (found) return;
      const els = root.querySelectorAll ? [...root.querySelectorAll('*')] : [];
      for (const e of els) if (!found && pred(e)) { found = e; return; }
      for (const e of els) if (e.shadowRoot) walk(e.shadowRoot);
    };
    walk(document);
    return found;
  };
  const add = deep(e => visible(e) && e.tagName === 'BUTTON' && /^Add a note$/i.test((e.textContent || '').replace(/\s+/g, ' ').trim()));
  if (add) add.click();
  const ta = deep(e => visible(e) && e.tagName === 'TEXTAREA' && (!e.id || e.id === 'custom-message'));
  if (!ta) return 'NO_TEXTAREA';
  ta.focus();
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
  setter.call(ta, note);
  ta.dispatchEvent(new Event('input', { bubbles: true }));
  ta.dispatchEvent(new Event('change', { bubbles: true }));
  return ta.value === note ? `FILLED:${ta.value.length}` : 'FILL_NOT_VERIFIED';
}
"""

# Batch send, in one already-open tab: find the vanity's custom-invite tab,
# make sure the exact note is in the box, click Send, verify the dialog result.
# The tab is closed only after a SENT confirmation is visible (keeps the tab
# for manual inspection when unverified). Sent via browser-control with
# `const item = {vanity, note};` prefixed to exactly this body.
SEND_IN_TAB_BODY = r"""
const rx = new RegExp('vanityName=' +
  item.vanity.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '(?:[&#]|$)');
const tab = (context.pages() || []).find(
  p => /linkedin\.com\/preload\/custom-invite/.test(p.url()) && rx.test(p.url()));
if (!tab) return { result: 'NO_TAB' };
const url = tab.url();
await tab.bringToFront().catch(() => {});
let box = tab.locator('textarea:visible').first();
if (await box.count() === 0) {
  const add = tab.getByRole('button', { name: /add a note/i }).first();
  if (await add.count() > 0) {
    await add.click({ timeout: 10000 }).catch(() => {});
    await tab.waitForTimeout(1200);
    box = tab.locator('textarea:visible').first();
  }
}
if (await box.count() === 0) return { result: 'NO_TEXTAREA', url };
await box.fill(item.note).catch(() => {});
if (await box.inputValue() !== item.note) return { result: 'FILL_NOT_VERIFIED', url };
const findSend = async () => {
  let b = tab.getByRole('button', { name: /^send/i }).first();
  if (await b.count() > 0 && await b.isVisible().catch(() => false)) return b;
  b = tab.locator('button').filter({ hasText: /^send$/i }).first();
  if (await b.count() > 0 && await b.isVisible().catch(() => false)) return b;
  b = tab.locator('button').filter({ hasText: /^send/i }).first();
  if (await b.count() > 0 && await b.isVisible().catch(() => false)) return b;
  return null;
};
const send = await findSend();
if (!send) return { result: 'SEND_NOT_VISIBLE', url };
await send.click();
await tab.waitForTimeout(1500);
let body = await tab.locator('body').innerText();
let result = /pending|invitation sent|request sent|your (invitation|request) is on its way|on its way/i.test(body) ? 'SENT' : 'SEND_UNVERIFIED';
// The preload tab usually just closes the dialog and never renders the
// confirmation text, which used to leave EVERY successful send 'unverified'
// (and therefore left the tab open forever). Fall back to the authoritative
// signal on the invitee's profile: a Pending state means the invite landed.
// Reliable SENT detection is what makes the post-send tab collapse work.
if (result === 'SEND_UNVERIFIED') {
  await tab.goto('https://www.linkedin.com/in/' + item.vanity + '/',
    { waitUntil: 'domcontentloaded', timeout: 45000 }).catch(() => {});
  await tab.waitForTimeout(2500);
  body = await tab.locator('body').innerText().catch(() => '');
  result = /Pending/i.test(body) ? 'SENT' : 'SEND_UNVERIFIED';
}
if (result === 'SENT') await tab.close().catch(() => {});
return { result, url };
"""


# Sweep: close leftover pre-filled invite tabs so Chrome never grows unbounded
# (tab bloat is what wedges the relay / freezes the Mac). `keep` protects the
# vanities of a run still waiting to be sent. Run via browser-control with
# `const item = {"keep": [...]};` prefixed to exactly this body.
CLOSE_INVITE_TABS_BODY = r"""
const rx = /linkedin\.com\/preload\/custom-invite/;
const keep = new Set(item.keep || []);
const closed = [], kept = [];
for (const p of (context.pages() || [])) {
  const u = p.url();
  if (!rx.test(u)) continue;
  const m = /[?&]vanityName=([^&#]+)/.exec(u);
  const v = m ? decodeURIComponent(m[1]) : '';
  if (keep.has(v)) { kept.push(v); continue; }
  await p.close().catch(() => {});
  closed.push(v);
}
return { closed, kept, count: closed.length };
"""


def close_invite_tabs(session: str = "", keep=None, browser=None) -> dict:
    """Close leftover LinkedIn custom-invite tabs.

    keep: vanities to leave open (e.g. a run's still-unsent queue). Returns
    {closed, kept, count}. Never raises — a sweep failure must not break a run.
    """
    keep = keep or set()
    if not session and browser is None and not uses_browser_control():
        return delegation_response(
            "close_invite_tabs",
            summary="Close leftover LinkedIn custom-invite tabs",
            instructions=[
                "Close any open tabs matching `linkedin.com/preload/custom-invite` except vanities listed in `keep`.",
            ],
            extra={"keep": sorted(keep), "closed": [], "kept": [], "count": 0},
        )
    if session:
        script = ("const item = " + json.dumps({"keep": sorted(keep)}, ensure_ascii=False)
                  + ";\n" + CLOSE_INVITE_TABS_BODY)
        try:
            proc = subprocess.run(
                ["browser-control", "execute", "--json", "--session", session, script],
                capture_output=True, text=True, timeout=60, check=False)
            if proc.returncode != 0:
                return {"closed": [], "kept": [], "count": 0,
                        "error": proc.stderr.strip()[:120] or "browser-control execute failed"}
            value = (json.loads(proc.stdout).get("value") or {})
            return {"closed": list(value.get("closed", [])),
                    "kept": list(value.get("kept", [])),
                    "count": int(value.get("count", 0))}
        except Exception as e:  # noqa: BLE001 — best-effort hygiene
            return {"closed": [], "kept": [], "count": 0, "error": str(e)[:120]}
    # Playwright fallback: reuse an existing Browser when the caller has one.
    owns = browser is None
    b = browser or Browser()
    closed, kept = [], []
    try:
        for p in list(b._browser.contexts[0].pages):
            url = p.url
            if not INVITE_TAB_RE.search(url):
                continue
            m = VANITY_RE.search(url)
            vanity = urllib.parse.unquote(m.group(1)) if m else ""
            if vanity in keep:
                kept.append(vanity)
                continue
            try:
                p.close()
            except Exception:  # noqa: BLE001
                pass
            closed.append(vanity)
        return {"closed": closed, "kept": kept, "count": len(closed)}
    except Exception as e:  # noqa: BLE001
        return {"closed": [], "kept": [], "count": 0, "error": str(e)[:120]}
    finally:
        if owns:
            b.detach()


def _stage_with_browser_control(session: str, name: str, url: str, note: str) -> str:
    """Stage through the named Browser Control session, preserving its tab ownership."""
    payload = json.dumps({"name": name, "url": url, "note": note}, ensure_ascii=False)
    script = f"""
const item = {payload};
const p = await context.newPage();
await p.goto('https://www.linkedin.com/preload/custom-invite/?vanityName=' +
  encodeURIComponent(item.url.split('/in/')[1].split('/')[0]),
  {{ waitUntil: 'domcontentloaded', timeout: 45000 }});
await p.waitForTimeout(3000);
const add = p.getByRole('button', {{ name: /add a note/i }}).first();
if (await add.count() === 0) return {{ result: 'NO_ADD_NOTE', url: p.url() }};
await add.click({{ timeout: 10000 }});
await p.waitForTimeout(1200);
const box = p.locator('textarea:visible').first();
if (await box.count() === 0) return {{ result: 'NO_TEXTAREA', url: p.url() }};
await box.fill(item.note);
const value = await box.inputValue();
const bodyText = await p.locator('body').innerText();
return {{ result: value === item.note ? `FILLED:${{value.length}}` : 'FILL_NOT_VERIFIED',
           sendVisible: /(^|\\n)\\s*Send\\s*($|\\n)/i.test(bodyText), url: p.url() }};
"""
    proc = subprocess.run(
        ["browser-control", "execute", "--json", "--session", session, script],
        capture_output=True, text=True, timeout=90, check=False)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[:180] or "browser-control execute failed")
    try:
        data = json.loads(proc.stdout)
        value = data.get("value") or {}
        result = str(value.get("result", "NO_RESULT"))
        if result.startswith("FILLED:") and not value.get("sendVisible"):
            return "SEND_NOT_VISIBLE"
        return result
    except (json.JSONDecodeError, AttributeError) as e:
        raise RuntimeError(f"invalid browser-control response: {e}")


def _send_one_time_with_browser_control(session: str, url: str, note: str) -> dict:
    """Send exactly one confirmed invite without creating a workflow row."""
    payload = json.dumps({"url": url, "note": note}, ensure_ascii=False)
    script = f"""
const item = {payload};
const p = await context.newPage();
await p.goto('https://www.linkedin.com/preload/custom-invite/?vanityName=' +
  encodeURIComponent(item.url.split('/in/')[1].split('/')[0]),
  {{ waitUntil: 'domcontentloaded', timeout: 45000 }});
await p.waitForTimeout(3000);
const add = p.getByRole('button', {{ name: /add a note/i }}).first();
if (await add.count() === 0) return {{ result: 'NO_ADD_NOTE', url: p.url() }};
await add.click({{ timeout: 10000 }});
await p.waitForTimeout(1000);
const box = p.locator('textarea:visible').first();
if (await box.count() === 0) return {{ result: 'NO_TEXTAREA', url: p.url() }};
await box.fill(item.note);
if (await box.inputValue() !== item.note) return {{ result: 'FILL_NOT_VERIFIED', url: p.url() }};
const findSend = async () => {{
  let b = p.getByRole('button', {{ name: /^send/i }}).first();
  if (await b.count() > 0 && await b.isVisible().catch(() => false)) return b;
  b = p.locator('button').filter({{ hasText: /^send$/i }}).first();
  if (await b.count() > 0 && await b.isVisible().catch(() => false)) return b;
  b = p.locator('button').filter({{ hasText: /^send/i }}).first();
  if (await b.count() > 0 && await b.isVisible().catch(() => false)) return b;
  return null;
}};
const send = await findSend();
if (!send) return {{ result: 'SEND_NOT_VISIBLE', url: p.url() }};
await send.click();
await p.waitForTimeout(1500);
let body = await p.locator('body').innerText();
let result = /pending|invitation sent|request sent|your (invitation|request) is on its way|on its way/i.test(body) ? 'SENT' : 'SEND_UNVERIFIED';
if (result === 'SEND_UNVERIFIED') {{
  // Same authoritative check as the batch path: the profile's Pending state.
  // Without this, a real send stays 'unverified' and its tab is never closed.
  await p.goto('https://www.linkedin.com/in/' +
    item.url.split('/in/')[1].split('/')[0] + '/',
    {{ waitUntil: 'domcontentloaded', timeout: 45000 }}).catch(() => {{}});
  await p.waitForTimeout(2500);
  body = await p.locator('body').innerText().catch(() => '');
  result = /Pending/i.test(body) ? 'SENT' : 'SEND_UNVERIFIED';
}}
if (result === 'SENT') await p.close().catch(() => {{}});
return {{ result, url: p.url() }};
"""
    proc = subprocess.run(
        ["browser-control", "execute", "--json", "--session", session, script],
        capture_output=True, text=True, timeout=90, check=False)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[:180] or "browser-control execute failed")
    try:
        value = (json.loads(proc.stdout).get("value") or {})
        return {"result": str(value.get("result", "NO_RESULT")), "url": value.get("url", "")}
    except (json.JSONDecodeError, AttributeError) as e:
        raise RuntimeError(f"invalid browser-control response: {e}")


def _send_in_open_tab(session: str, vanity: str, note: str) -> dict:
    """Click Send in the EXISTING pre-filled custom-invite tab for this handle.

    Refills inside that tab when the dialog went stale; returns '{result, url}'
    with result in {SENT, SEND_UNVERIFIED, SEND_NOT_VISIBLE, NO_TEXTAREA,
    FILL_NOT_VERIFIED, NO_TAB}.
    """
    script = ("const item = " + json.dumps({"vanity": vanity, "note": note},
                                           ensure_ascii=False) + ";\n" + SEND_IN_TAB_BODY)
    proc = subprocess.run(
        ["browser-control", "execute", "--json", "--session", session, script],
        capture_output=True, text=True, timeout=90, check=False)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[:180] or "browser-control execute failed")
    try:
        value = (json.loads(proc.stdout).get("value") or {})
        return {"result": str(value.get("result", "NO_RESULT")), "url": value.get("url", "")}
    except (json.JSONDecodeError, AttributeError) as e:
        raise RuntimeError(f"invalid browser-control response: {e}")


def send_one_time_request(profile_url: str, note: str, confirm: bool = False) -> dict:
    """Send one invite directly; this does not stage, dedupe, or start a workflow."""
    if not confirm:
        return {"status": "confirmation_required", "detail": "Pass confirm=true to send exactly one request."}
    match = HANDLE_RE.search(profile_url or "")
    if not match or "linkedin.com" not in profile_url:
        return {"status": "error", "detail": "profile_url must be a LinkedIn /in/ profile URL"}
    errors = eval_note(note)
    if errors:
        return {"status": "error", "detail": "note failed house evals", "errors": errors}
    if not uses_browser_control():
        vanity = match.group(1)
        return delegation_response(
            "send_one_time_request",
            summary=f"Send one LinkedIn invite to {profile_url}",
            instructions=[
                "Open `invite_url`, click 'Add a note', fill `note` verbatim, click Send, and verify Pending/Sent.",
            ],
            items=[{
                "profile_url": profile_url,
                "vanity": vanity,
                "invite_url": "https://www.linkedin.com/preload/custom-invite/?vanityName="
                              + urllib.parse.quote(vanity),
                "note": note,
            }],
        )
    session = (os.environ.get("BROWSER_CONTROL_SESSION")
               or CFG["browser"].get("session", "")
               or _discover_browser_control_session())
    try:
        result = _send_one_time_with_browser_control(session, profile_url, note)
        return {"status": "sent" if result["result"] == "SENT" else "error",
                "profile_url": profile_url, **result}
    except Exception as e:
        return {"status": "error", "profile_url": profile_url, "detail": str(e)[:200]}


def send_all(confirm: bool = False, job_id: str = "") -> dict:
    """Batch-send staged rows after ONE explicit user approval.

    job_id: optional job id (or role/company substring) to scope the batch to ONE
    run's staged rows — otherwise the whole queued backlog is the batch.
    confirm=false → read-only preview: every eligible row's name + drafted note.
    confirm=true → click Send for EVERY previewed row in one pass: in the
    already-open pre-filled tab, re-opening + re-filling where no live tab
    exists. Rows failing house evals are never sent.
    """
    rows = staged_notes(job_id)
    if not rows:
        return {"status": "nothing_staged", "detail": "no STAGED rows to list or send"}
    already = _load_state()
    eligible, blocked = [], []
    for r in rows:
        errs = eval_note(r["note_text"], person_first=r["person"].split(" ")[0]) \
            if r["note_text"] else ["no note text in ledger row"]
        if errs:
            blocked.append({"name": r["person"], "errors": errs})
        elif already.get(r["handle"], {}).get("status") in ("sent", "sent_unverified"):
            continue  # sent (or send attempted) in a previous batch — never resend
        else:
            eligible.append(r)
    if not eligible:
        return {"status": "nothing_sendable", "needs_redraft": blocked}
    preview = [{"name": r["person"].split("(")[0].strip(), "person": r["person"],
                "company": r["company"], "role": r["role"], "note": r["note_text"],
                "chars": len(r["note_text"])} for r in eligible]
    if not confirm:
        return {"status": "confirmation_required",
                "detail": (f"These {len(eligible)} invites will be SENT in one batch. "
                           "Get a single explicit approval ('approved' or similar) "
                           "from the user, then run send-all --confirm."),
                "count": len(eligible), "rows": preview, "needs_redraft": blocked}
    if not uses_browser_control():
        items = [{
            "name": r["person"].split("(")[0].strip(),
            "person": r["person"],
            "handle": r["handle"],
            "company": r["company"],
            "role": r["role"],
            "profile_url": r["url"],
            "invite_url": "https://www.linkedin.com/preload/custom-invite/?vanityName="
                          + urllib.parse.quote(r["handle"]),
            "note": r["note_text"],
            "chars": len(r["note_text"]),
        } for r in eligible]
        return delegation_response(
            "send_all_invites",
            summary=f"Send {len(items)} pre-approved LinkedIn invite(s) using the host browser",
            instructions=[
                "For each item, open or focus `invite_url`, verify/fill exact `note`, click Send, "
                "confirm Sent or Pending on profile, close the sent invite tab, and run verify/ledger update.",
            ],
            items=items,
            extra={"count": len(items), "needs_redraft": blocked},
        )
    session = (os.environ.get("BROWSER_CONTROL_SESSION")
               or CFG["browser"].get("session", "")
               or _discover_browser_control_session())
    done = already
    report = {"status": "batch_send", "sent": [], "unverified": [], "failed": [],
              "needs_redraft": blocked}
    sent_now: set[str] = set()   # handles verified SENT in this batch → always swept
    try:
        for r in eligible:
            name = r["person"].split("(")[0].strip()
            try:
                out = _send_in_open_tab(session, r["handle"], r["note_text"])
                via = "open_tab"
                if out["result"] in ("NO_TAB", "NO_TEXTAREA"):
                    # no live tab or the parked dialog is gone → reopen + refill + send
                    out = _send_one_time_with_browser_control(session, r["url"], r["note_text"])
                    via = "fresh_tab"
            except Exception as e:
                report["failed"].append({"name": name, "reason": str(e)[:90]})
                continue
            res = str(out.get("result", ""))
            if res == "SENT":
                Ledger(CFG["paths"]["ledger"]).mark_sent(r["person"])
                done[r["handle"]] = {"status": "sent",
                                     "ts": datetime.now().isoformat(timespec="seconds")}
                sent_now.add(r["handle"])
                report["sent"].append({"name": name, "company": r["company"], "via": via})
            elif res == "SEND_UNVERIFIED":
                # don't mark the ledger yet; keep the row out of future batches
                done[r["handle"]] = {"status": "sent_unverified",
                                     "ts": datetime.now().isoformat(timespec="seconds")}
                report["unverified"].append({"name": name, "company": r["company"], "via": via})
            else:
                report["failed"].append({"name": name, "result": res, "via": via,
                                         "url": out.get("url", "")})
            time.sleep(1.5)  # gentle pace between two sends
        # Hygiene: close invite tabs for rows that are no longer pending (sent
        # just now, or left over from older/abandoned runs) while keeping every
        # still-STAGED row's pre-filled tab intact. Rows SENT in THIS batch are
        # excluded from `keep` unconditionally, so a verified sent tab is always
        # collapsed even if the ledger flip lagged — a lingering sent tab would
        # grow the tab wall and wedge the relay / freeze the Mac.
        keep = {r["handle"] for r in staged_notes()} - sent_now
        report["tabs_closed"] = close_invite_tabs(session, keep=keep).get("count", 0)
        n = len(report["sent"]) + len(report["unverified"])
        if n:
            _reach_out(eligible)  # invites sent → jobs are 'reached out'
            report["committed"] = git_commit(
                f"outreach: batch-sent {n} connect notes — single user approval")
        report["next"] = ("run `verify` to reconcile the unverified rows"
                          if report["unverified"] else "ledger updated for all sends")
    except Exception as e:
        report["error"] = str(e)[:150]
    _save_state(done)
    return report


def _discover_browser_control_session() -> str:
    """Find the session that owns an already-attached LinkedIn tab."""
    proc = subprocess.run(["browser-control", "status", "--json"],
                          capture_output=True, text=True, timeout=15, check=False)
    if proc.returncode != 0:
        raise RuntimeError("Browser Control is unavailable; attach the existing Chrome tab first")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"invalid Browser Control status: {e}")
    targets = data.get("targets", []) or data.get("extension", {}).get("targets", [])
    for target in targets:
        if "linkedin.com" in target.get("url", ""):
            # Own the tab's actual session, not whatever session happens to be
            # "current" for this shell (it can be stale — e.g. outlier-watch).
            return target.get("browserControlSessionId") or data.get("currentSession", "")
    raise RuntimeError(
        "No existing LinkedIn Chrome tab is attached to Browser Control; "
        "click the Browser Control toolbar button on the logged-in tab first"
    )


def staged_notes(job_id: str = "") -> list[dict]:
    """STAGED ledger rows enriched with parsed note text + handle."""
    rows = []
    for r in Ledger(CFG["paths"]["ledger"]).staged():
        m = NOTE_RE.search(r.get("note") or "")
        h = HANDLE_RE.search(r.get("url") or "")
        rows.append({**r, "note_text": (m.group(1) if m else ""),
                     "handle": (h.group(1) if h else "")})
    rows = [r for r in rows if r["handle"]]
    return [r for r in rows if not job_id or job_id in r["role"]]


def _state_file():
    return state_dir() / "prepared.json"


def _load_state() -> dict:
    p = _state_file()
    return json.loads(p.read_text()) if p.exists() else {}


def _save_state(d: dict) -> None:
    _state_file().write_text(json.dumps(d, indent=1, default=str))


def prepare(limit: int = 50, rerun_prepared: bool = False, job_id: str = "") -> dict:
    """Open tabs + pre-fill notes. Returns a report; leaves tabs open at the Send button."""
    done = _load_state()
    report = {"prepared": [], "manual": [], "skipped": [], "needs_redraft": []}
    if not uses_browser_control():
        items = []
        for r in staged_notes(job_id):
            if len(items) >= limit:
                break
            h = r["handle"]
            if not rerun_prepared and done.get(h, {}).get("status") == "prepared":
                report["skipped"].append({"name": r["person"], "reason": "already prepared"})
                continue
            errs = eval_note(r["note_text"], person_first=r["person"].split(" ")[0]) \
                if r["note_text"] else ["no note text in ledger row"]
            if errs:
                report["needs_redraft"].append({"name": r["person"], "errors": errs})
                continue
            items.append({
                "name": r["person"].split("(")[0].strip(),
                "person": r["person"],
                "handle": h,
                "company": r["company"],
                "role": r["role"],
                "profile_url": r["url"],
                "invite_url": "https://www.linkedin.com/preload/custom-invite/?vanityName="
                              + urllib.parse.quote(h),
                "note": r["note_text"],
                "chars": len(r["note_text"]),
            })
        return delegation_response(
            "prepare_invites",
            summary=f"Open and pre-fill {len(items)} LinkedIn invite tab(s) using the host browser",
            instructions=[
                "Open each `invite_url` in the active host's browser, click 'Add a note', fill exact `note`, "
                "verify textarea value and visible Send button, and stop before clicking Send.",
            ],
            items=items,
            extra={"skipped": report["skipped"], "needs_redraft": report["needs_redraft"]},
        )
    session = (os.environ.get("BROWSER_CONTROL_SESSION")
               or CFG["browser"].get("session", "")
               or _discover_browser_control_session())
    b = None if session else Browser()
    try:
        # Hygiene: close invite tabs left over from older/abandoned runs
        # (including ones a human sent by hand), but keep any vanity that is
        # still STAGED so a re-run never yanks a pending tab out from under you.
        keep = {r["handle"] for r in staged_notes()}
        sweep = close_invite_tabs(session, keep=keep, browser=b)
        if sweep.get("count"):
            report["stale_tabs_closed"] = sweep["count"]
        for r in staged_notes(job_id):
            if len(report["prepared"]) + len(report["manual"]) >= limit:
                break
            h = r["handle"]
            if not rerun_prepared and done.get(h, {}).get("status") == "prepared":
                report["skipped"].append({"name": r["person"], "reason": "already prepared"})
                continue
            errs = eval_note(r["note_text"], person_first=r["person"].split(" ")[0]) \
                if r["note_text"] else ["no note text in ledger row"]
            if errs:
                report["needs_redraft"].append({"name": r["person"], "errors": errs})
                continue
            try:
                if session:
                    result = _stage_with_browser_control(
                        session, r["person"].split("(")[0].strip(), r["url"], r["note_text"])
                else:
                    page = b.new_tab()
                    page.goto("https://www.linkedin.com/preload/custom-invite/?vanityName="
                              + urllib.parse.quote(h), wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(3000)
                    result = page.evaluate(FILL_NOTE_JS, {"note": r["note_text"]})
                    if result == "NO_TEXTAREA":
                        page.goto(r["url"], wait_until="domcontentloaded", timeout=45000)
                        page.wait_for_timeout(3000)
                        result = page.evaluate(STAGE_JS, {"name": r["person"].split("(")[0].strip(),
                                                           "note": r["note_text"]})
                        if result == "CONNECT_CLICKED":
                            page.wait_for_timeout(1800)
                            result = page.evaluate(FILL_NOTE_JS, {"note": r["note_text"]})
                if not str(result).startswith("FILLED:"):
                    raise RuntimeError(str(result))
                report["prepared"].append({"name": r["person"], "url": r["url"],
                                           "chars": len(r["note_text"])})
                done[h] = {"status": "prepared", "ts": datetime.now().isoformat(timespec="seconds")}
            except Exception as e:
                report["manual"].append({"name": r["person"], "url": r["url"],
                                         "reason": str(e)[:90]})
                done[h] = {"status": "manual", "reason": str(e)[:90],
                           "ts": datetime.now().isoformat(timespec="seconds")}
        # leave the tabs open for the human
        if b:
            b.detach()
    except Exception as e:
        report["error"] = str(e)[:150]
        try:
            if b:
                b.detach()
        except Exception:
            pass
    _save_state(done)
    # Tabs opened with pre-filled notes = reached out (tracker rule)
    if report.get("prepared"):
        _reach_out(report["prepared"])
        git_commit(f"outreach: reached out — {len(report['prepared'])} invite tabs opened")
    report["next"] = ("Click Send in each tab (note is pre-filled), then run "
                      "`close-tabs` to sweep the tabs you sent by hand. "
                      "Then run verify_sent.")
    return report
