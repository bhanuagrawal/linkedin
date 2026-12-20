---
name: linkedin-outreach
description: Run LinkedIn job outreach for one job link — check the posting, find referral people, draft house-format connect notes, and STAGE them. Then list every name + message and, after ONE user approval, batch-send all of them at once (send-all --confirm). One-time sending is a separate explicit request.
---

# LinkedIn outreach (CLI-first)

The pipeline is a plain CLI in this repo. **There is no MCP server to call** —
run the command, read its streamed log, and relay progress to the user in chat.
The hard rules (workflow isolation, note evals, dedupe, steering) are enforced inside the
code, not by the caller.

**Run from the repo root** with the project venv:
```bash
./.venv/bin/python -m cli <command>      # or, if installed: outreach <command>
```

## ATS / Greenhouse job-board links work directly
Links like `job-boards.greenhouse.io/<board>/jobs/<id>` are fetched from the
Greenhouse boards API (JSON, no browser, no LinkedIn twin needed) and run the
normal JD → fit → people → notes flow. The note link points at the Greenhouse
URL (the final career site), so what the house rules say about external
applications already holds. Zoho Recruit careers links (`<portal>.zohorecruit.in/jobs/Careers/<id>/…`)
work the same way since 2026-10-15 (`scrape.fetch_job_zoho` parses the embedded
job record over plain HTTP; company is brand-cropped for people search).
ClanX job-board links (`jobs.clanx.ai/o/<slug>`) work the same way since
2026-10-22 (`scrape.fetch_job_clanx` + the versioned `clanx` parser read the
page's JSON-LD JobPosting; ClanX is a recruitment partner, so the company comes
from the JD's "helping <Company> hire" / Website line, not the ClanX brand).
Levy/Lever/Workday are still NOT supported.

## Post links (NOT job pages) are auto-handled
If the pasted link is a **post** — `linkedin.com/posts/…`, `/feed/update/…`, or
`lnkd.in/p/…` — the pipeline detects it and does its own thing:
1. Fetches the post, pairs every embedded `lnkd.in` link with the title text
   that precedes it, and resolves each link to its final URL.
2. Keeps only `/jobs/view/<id>` targets (non-job links are reported as external).
3. Picks the fitting role deterministically by title (`android|mobile|kotlin`
   first), then runs the normal JD → fit → people → notes flow on that one job.
4. Reports the post author + @mentions in the result (never auto-contacted —
   offer `one-time` to the user for a specific person if they ask).
New statuses: `no_jobs_in_post` (post has no LinkedIn job links) — tell the user
plainly and offer the extracted external links or a manual pick.

## One job link — the normal flow
1. **Start in the background** (returns instantly so you never block the chat;
   accepts job URLs AND post URLs):
   ```bash
   ./.venv/bin/python -m cli start <job-url> [--steer "exclude Pooja; prefer Bengaluru"]
   ```
   → prints `{"run_id", "log", "poll"}`.
2. **Poll and PASTE THE NEW LINES** into the chat so the user sees live progress:
   ```bash
   ./.venv/bin/python -m cli poll <run_id> <since_line>
   ```
   → prints the new log lines, then a JSON tail
   `{"next_line": N, "done": bool, "status": ..., "result": {...}}`.
   Repeat with `since_line = next_line` until `done: true`.
   *(Blocking alternative when you can afford a long timeout:
   `./.venv/bin/python -m cli pipeline <job-url> [--steer "..."]` streams the same
   lines live and ends with the full JSON result.)*
3. **Statuses:** `staged` (rows written to the ledger — send is manual),
   `needs_approval` (drafts ready, auto_stage off), `no_fit` (reason included),
   `inactive` (posting closed), `no_candidates` (all already contacted / none
   found), `error`.
4. **If `staged`:** show each note in full, then open the pre-filled invite tabs:
   ```bash
   ./.venv/bin/python -m cli prepare --limit N
   ```
   One Chrome tab per staged person with the note already in the box, stopped at
   the Send button. (Rows whose note fails evals come back under `needs_redraft`;
   already-prepared rows are skipped.) Then run the batch preview, SCOPED to this
   run's job id so one approval sends this run's ~10 rows, not the whole backlog:
   ```bash
   ./.venv/bin/python -m cli send-all --job-id <job-id-from-the-role>
   ```
   It returns every eligible row — name, company, drafted note. **Paste that list
   into the chat and ask for ONE approval** ("approved" or similar).
5. **On a single explicit approval**, send the whole batch in ONE pass (same scope):
   ```bash
   ./.venv/bin/python -m cli send-all --job-id <job-id> --confirm
   ```
   This clicks Send for every previewed row — in the already-open pre-filled tab,
   re-opening + re-filling where no live tab exists — then marks the ledger
   SENT, closes each sent tab, and sweeps every remaining invite tab so Chrome
   never grows unbounded (tab bloat wedges the relay and freezes the Mac).
   Reconcile leftovers/unverified rows:
   ```bash
   ./.venv/bin/python -m cli verify
   ```
   ⚠️ Never pass `--confirm` to a batch the user did not explicitly approve, and
   NEVER drop the `--job-id` scope (or preview without it) unless the user
   explicitly asked to send the entire backlog.
6. **If `no_candidates`:** say so plainly. Never invent people. Offer another link.
7. **If `error` mentions a parser/contract failure:** run the repair procedure below.

## Other commands
```bash
./.venv/bin/python -m cli staged                       # current STAGED rows (send queue)
./.venv/bin/python -m cli send-all [--job-id ID]       # batch preview: names + notes
./.venv/bin/python -m cli send-all --confirm           # after ONE user approval: send the batch
./.venv/bin/python -m cli close-tabs                   # sweep leftover invite tabs (Chrome hygiene)
./.venv/bin/python -m cli check jd    # contract-test a parser vs its latest fixture
./.venv/bin/python -m cli scan        # standalone past-week scan (utility, no LLM)
./.venv/bin/python -m cli one-time <profile-url> --note "..." --confirm
```

## Tracker queries — "which jobs?" / "what's pending?" come from `jobs.csv`
The job tracker `jobs.csv` (`tracker.py`) is the single source for questions like
"which jobs should I reach out to?", "what's pending?", "what did we ignore?", or
"what's the score for X?". Answer from the CSV — do NOT recompute from the
ledger or re-scan (the scan would hit LinkedIn pointlessly):

```bash
./.venv/bin/python -c "
import tracker; print(tracker.summary())                     # counts by status
print(open('jobs.csv').read())                                # full list
"
```

Column: `job_id,company,role,score,link,status,updated`. Exactly three statuses:
`no action yet` (scan-judged, untouched) · `reached out` (invite tabs opened /
batch sent) · `to ignore` (user call). Answer "next to reach out" as
**highest-scored `no action yet` first**. Status rules:
- After an outreach run + prepare/batch-send for job NNN, the pipeline flips it
  automatically — never hand-edit the CSV mid-run.
- User asks to skip/ignore a job → `tracker.set_status(jid, "to ignore")`.
- "Reach out to <company>" → pick the highest-scored `no action yet` row (mark
  duplicate city rows of the same req `to ignore` unless the user wants more),
  then run the normal flow (`start` its link).

## House rules (enforced in code — never work around them)
- **Batch sending needs ONE explicit user approval.** `send-all` (no flag) only
  previews names + notes; clicking Send requires `send-all --confirm` AND the
  user's single clear approval of that exact previewed list in chat. Never call
  it without approval; never send a list the user hasn't seen.
- **One-time sending is isolated.** `one-time` sends exactly one explicitly
  confirmed request, does not stage or update workflow state, and still enforces note evals.
- Notes: 120–300 chars, open `Hi {FirstName},`, full `https://` links. **Job link
  rule:** shorten the selected application URL with da.gd. For external applications,
  shorten the final career-site/ATS URL; for LinkedIn applications, shorten the
  LinkedIn job URL. Always include the **portfolio**. **Two variants** (chosen by
  `person_type`):
  **engineer** → capability-first (exact stack: KMP/Compose Multiplatform, Compose/MVI,
  on-device AI) + referral ask; **recruiter** → "I applied for X" + consideration ask
  (may cite years and your strongest employer). Never lead with years; never say
  "strong/great fit"; never use store-ranking or user-scale claims as the hook.
- People: aim for ~10 across **three categories** — hiring manager / mobile lead,
  senior/lead Android engineers, and recruiters (wide net: TA, APAC, agency). Small
  companies (<~200) also get founders/CTO/VP-eng. Categories are assigned by headline
  (`scrape._classify`), the pool is balanced, and the picker chooses the mix.
- Dedupe is authoritative: the ledger + `state/` decide who's already contacted.
- `--steer` carries the user's special asks ("exclude Pooja", "prefer Bengaluru");
  named exclusions are hard-dropped in code before the picker runs.
- Fit is an **LLM decision over the full job description** (`fit.py`), not a title
  keyword match: generic titles like "Software Engineer 2" pass when the JD shows
  Android/Kotlin/mobile work. Hard rejects (intern/fresher/BPO) and a "no stack
  signal anywhere" guardrail are enforced in code.
- **Company gate** (code, `evals.competes_company`): every candidate/pick whose
  headline names a **different employer** ("at X", "@X", "Ex-X" with X ≠ target
  company) is dropped — notes only go to people currently AT the target company.
  Since 2026-10-14 the people search also applies LinkedIn's own current-company
  filter (`&company="<name>"` param; config `people.search_current_company`,
  automatic unfiltered fallback if it returns nothing) — that excludes past
  employees whose headline names NO employer, which the headline gates cannot
  catch. The picker now also prioritizes recently-active profiles.
  Headlines without an employer marker stay (picker judges them).
  **Profile gate (pipeline step):** card headlines can be stale or employer-free
  (consultants listed under an agency while their real profile says @Client —
  the M365Consult withdraw incident). After picking, the pipeline fetches each
  pick's LIVE profile headline and re-runs the same gate; drops are reported as
  `profile gate: N dropped`. Contract cases: `.venv/bin/python -m cli check gate`.

## Host-aware browser delegation (Antigravity / Claude / OpenCode)
`prepare`/`send-all` detect which agentic host is driving this repo (`browser_host.py`):
- Under **Antigravity** or **Claude**, `prepare`, `send-all --confirm`, `send-one-time`, and
  `close-tabs` do NOT require `browser-control`; they return `status: "browser_host_required"`
  with the pre-validated `invite_url` + `note` items and ask the active host to perform the
  browser actions via its own native browser control (`browser` subagent in Antigravity,
  Claude in Chrome / browser MCP in Claude).
- Under **OpenCode**, `prepare`/`send-all` use `browser-control` and require a `linkedin.com`
  tab attached (`prepare._discover_browser_control_session`). When OpenCode raises
  *"No existing LinkedIn Chrome tab is attached…"*, try these in order:

1. **Is a LinkedIn tab already attached under some session?**
   `browser-control status` (JSON: `status.targets[].url`). If a `linkedin.com`
   target exists, take its `browserControlSessionId` and run the flow with that
   session: `BROWSER_CONTROL_SESSION=<id> ./.venv/bin/python -m cli prepare …`.
   Discovery will also find it on its own — no env var needed.

2. **Open one in the user's Chrome via MCP (no human click).** A relay-created
   page lives in the *same* browser/profile, so the LinkedIn login cookies are
   already present:
   ```js
   // tools["browser-control"].execute({ code })
   await page.goto('https://www.linkedin.com/feed/', { waitUntil: 'domcontentloaded' });
   await page.waitForTimeout(2500);
   return { url: page.url(), loggedIn: !/\/login|\/authwall|signup/.test(page.url()) };
   ```
   Require `loggedIn: true`. Re-run `browser-control status` — the target now
   carries a `browserControlSessionId`, and `prepare` discovery picks it up; run
   `prepare` and continue the normal flow.

3. **Adopt the human's own tab for sticky reuse** (when they already have one
   open): `browser-control session adopt --target-url linkedin.com --session <id>`
   (MCP: `session_adopt({ targetUrl: "linkedin.com" })`).

4. **Only if 1–3 fail** (relay down, page shows a login/authwall, or extension not
   attached at all) ask the human to click the Browser Control toolbar button on a
   logged-in LinkedIn tab, then run `./scripts/bc_repair.sh`.

Hygiene: the page from step 2 becomes the session default — reuse it (do not open
more), and run `cli close-tabs` after sending so the tab wall never grows.

## Browser Control wedge — self-repair
If Chrome automation wedges (connectOverCDP timeouts, zero-op page reads,
consume-timeouts on `browser-control status/execute`), run the repair chain —
**do not retry the same call more than once**:

```bash
./scripts/bc_repair.sh    # probe → relay restart → probe → human handoff message
```

- exit 0 → continue the flow; exit 1 → relay needs the human-only extension
  reload: ask the user to do `chrome://extensions → Browser Control → Reload`
  + click the toolbar button on a LinkedIn tab, then re-run the script.
- **Prevention (page hygiene — the wedge comes from debugger-slot exhaustion):**
  reuse ONE page for multi-page reads (navigate it sequentially); never open
  many transient `context.newPage()` tabs; `await p.close()` every page you
  open; keep page-read payloads short (a 2–3 min single read eats many
  debugger slots and can wedge the relay for everything after).
- **Tab hygiene is code-enforced.** Every send path closes its invite tab on a
  verified SENT (`send_all` also sweeps the batch's leftovers; the fresh-tab
  fallback and `one-time` close too), and `prepare` sweeps stale invite tabs
  from older runs before opening new ones. Run `close-tabs` any time you sent
  by hand or Chrome looks bloated. A growing wall of tabs is what freezes the Mac.
- Batch-send assist remains default & needs the ONE explicit user approval.

## Repair procedure (when a parser breaks)
1. Read the fixture the error points to: `state/fixtures/<parser>-<ts>.json`.
2. Rewrite `parsers/<parser>_vN.py` — a pure `parse(input)` using only `re`/`json`.
3. Test: `./.venv/bin/python -m cli check <parser>` → must print `PASS`.
4. Promote the version in `parsers/active.json` and commit.
5. Re-run `start` for the same link.

## Progress in chat
Every run writes `state/runs/<run_id>.log` and streams the same timestamped lines
to stdout. `start` + `poll` is the reliable way to show progress in any chat UI —
you print the lines yourself. Nothing depends on a client rendering MCP
notifications; there is no MCP in this flow.
