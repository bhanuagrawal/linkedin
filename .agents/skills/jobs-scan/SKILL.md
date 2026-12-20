---
name: jobs-scan
description: Scan the FIRST page of a LinkedIn LinkedIn job-search link (profile-specific search-results URLs included), judge every fresh job's Android/mobile fit via the guest API (no login API for JDs), track processed job ids, and post a digest in chat of jobs worth interest (link + short why). Triggers on "scan my linkedin jobs page", "check my job search results", "judge these jobs", "job digest", "which jobs should I apply to". No notes are sent, staged, or drafted — outreach is a separate flow (linkedin-outreach skill).
---

# Jobs scan — first-page fit digest (CLI-first)

New self-contained agent in `listing_agent.py` (touches no existing agent or
parser). It opens a LinkedIn job-search link in a **dedicated persistent
Playwright session** (its own LinkedIn login, stored at
`state/linkedin-profile/`), extracts the first page (≤25 cards), fetches each
fresh job's description from LinkedIn's **guest API (no login, plain urllib)**,
judges fit with the existing FitAssessor (`fit.assess`), marks processed ids in
`state/seen-reqs.txt`, and writes `state/scan-reports/<ts>.json`. It also
upserts every judged INTERESTED job into the tracker `jobs.csv` (status
`no action yet`).

**Run from the repo root** with the project venv:

```bash
./.venv/bin/python -m listing_agent <command>
```

## First-time login (once)
The profile-specific search URL needs a LinkedIn session. The agent has its own
browser profile — you log in ONCE and cookies persist:

```bash
./.venv/bin/python -m listing_agent login
```

A separate Chrome window opens (NOT the user's daily Chrome). If the page
refreshes while typing credentials, an older build was running — current one
polls passively. On the feed it auto-detects, saves, closes.

## The flow (paste this into the user's chat as it runs)
1. **Start in the background** (accepts search-results AND classic /jobs/search links):
   ```bash
   ./.venv/bin/python -m listing_agent start <search-url> [--steer "..."]
   ```
   If no link was provided, read the daily default from
   `state/daily-scan/search-url.txt` and use that.
   → prints `{run_id, log, poll}`. All filters in the URL (f_TPR, f_SAL, …)
   are honored as-is — first page only, page cap 25.
2. **Poll and PASTE new lines into chat** (same contract as outreach):
   ```bash
   ./.venv/bin/python -m listing_agent poll <run_id> [since_line]
   ```
   → new log lines + `{next_line, done, status, result}`. Repeat until done.
   Blocking alternative: `run <url>` streams the same lines live.
3. **Relay the digest** in chat: an interested table sorted by score (link +
   short why from the fit verdict), the not-interested with reasons, skipped
   count. Note dedupe artifacts (same role reposted per city) and that
   NOTHING was sent/staged.
4. **Per interesting link**, offer the normal outreach flow:
   `./.venv/bin/python -m cli start <job-url>` (the linkedin-outreach skill).

## Statuses (machine-readable)
`reported` (scan completed — read `interested`/`not_interested`/`skipped_seen`) |
`error` (detail included). Common causes: guest API 429 (agent backs off
automatically), guest shape drift (fixture saved to
`state/fixtures/listing-jd-<ts>.json` — repair with `check-guest`), or
"not logged in — run: python -m listing_agent login".

## House rules (unchanged)
- **No send/notes exist here** — speech ceiling: this agent only lists and
  judges. Outreach/note drafting always goes through the linkedin-outreach skill.
- Existing agents/files are read-only imports (`fit.assess`, `scrape.fetch_job`,
  `parsers.load`, `core.State`); never modify them to serve the scan.
- Processed ids go into `state/seen-reqs.txt` (same tracking the `cli scan`
  utility uses). Reports are never re-judged silently.
- Every judged INTERESTED job is upserted into the clean tracker `jobs.csv`
  (columns: job_id, company, role, score, link, status, updated) with status
  `no action yet`. Statuses: `no action yet` | `reached out` (invite tabs were
  opened for the job by the outreach pipeline) | `to ignore` (user call).
  The scan NEVER changes an existing status. Job-list questions ("what should I
  reach out to?", "what's the score for X?") are answered by reading `jobs.csv`
  (`tracker.py`) — outreach execution itself belongs to the linkedin-outreach
  skill, which picks the highest-scored `no action yet` row.
- **If OpenCode's dedicated browser wedges** (`browser-control` timeouts / zero-op
  reads / connectOverCDP failures under OpenCode): run `./scripts/bc_repair.sh` once. Exit 1
  means the human-only reload is needed (chrome://extensions → Browser Control
  → Reload) — surface that request then stop the browser work for the turn.
  Under Antigravity or Claude, browser operations delegate to the host's own
  browser tool (`browser` subagent / Claude in Chrome).
  Prevention: reuse ONE page for multi-profile reads and close every page you
  open — the wedge is Chrome debugger-slot exhaustion.
- Progress = start + poll, pasted into chat (house §10 pattern).
