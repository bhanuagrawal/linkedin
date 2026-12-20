# AGENTS.md

## Jobs scan — first-page fit digest (separate from outreach)
A job-SEARCH link (LinkedIn `/jobs/search-results/…` or `/jobs/search/?…`, not a
single job page) runs through the `jobs-scan` skill at
`.agents/skills/jobs-scan/SKILL.md` — dedicated-browser listing scan + guest-API
JD fetch + FitAssessor judgment + digest in chat. It drafts/stages/sends nothing.
Only single LINKEDIN JOB links (and posts) go to `linkedin-outreach` below.

## Job tracker — `jobs.csv`
Single source for the user's job list: `job_id,company,role,score,link,status,updated`.
Every daily-scan-judged INTERESTED job is upserted as `no action yet`; only the
outreach pipeline flips it (`reached out` = invite tabs opened/sent via prepare)
or the user calls it `to ignore`. Rewrites NEVER change an existing status.
Read/update it through `tracker.py` (`tracker.update`, `tracker.set_status`) —
never hand-edit mid-run. The old cluttered ledger lives at
`state/archive/2026-10-13-pre-reset/` (backup, not deleted).

## LinkedIn outreach workflow

All LinkedIn outreach (job links AND post links) runs through the
`linkedin-outreach` skill at `.agents/skills/linkedin-outreach/SKILL.md`.
Read that file in full before running anything — it is the single source of
truth. Key points:

- Pipeline is a plain CLI run from the repo root with the project venv:
  ```bash
  ./.venv/bin/python -m cli <command>     # or: outreach <command>
  ```
- Accepted link forms:
  - **Job page:** `linkedin.com/jobs/view/<id>` (or a job share link that resolves to one).
  - **ATS job page:** Greenhouse `job-boards.greenhouse.io/<board>/jobs/<id>`,
    Zoho Recruit `<portal>.zohorecruit.*/jobs/Careers/<id>`, ClanX
    `jobs.clanx.ai/o/<slug>` — fetched over plain HTTP, same JD → fit → people
    → notes flow. For ClanX links the tracker/`--job-id` scope uses the posting's
    numeric id (the slug for the intake route).
  - **LinkedIn safety/`lnkd.in` wrapper:** resolve it first (using the active host's browser control);
    if the final URL is one of the forms above, run that.
  - **Post:** `linkedin.com/posts/…`, `/feed/update/…`, `lnkd.in/p/…` — the
    pipeline auto-detects post links, extracts every embedded `lnkd.in` link,
    keeps only `/jobs/view/<id>` targets, picks the fitting role by title
    (android|mobile|kotlin first), and runs the normal JD → fit → people →
    notes flow. New status `no_jobs_in_post` = post had no LinkedIn job links;
    tell the user plainly and offer the extracted external links or a manual pick.
- Standard flow: `start <url> [--steer "…"]` → poll (`poll <run_id> <since_line>`,
  paste new log lines into chat) → on `staged`, show notes and `prepare --limit N`
  (pre-filled invite tabs) → `send-all --job-id <id>` (preview every name + note,
  scoped to this run) → ONE user approval → `send-all --job-id <id> --confirm`
  (clicks Send for the whole batch in one pass) → `verify` for unverified rows.
  Never send unscoped (no --job-id) unless the user explicitly approves the
  entire backlog.
- Name rule: any candidate-name filter lives in the gitignored
  `config.local.json` → `agents.picker.name_rule` and is injected into the
  picker prompt. Blank means no filter. Never pad the quota to hit a target.
- Hard rules (enforced in code, never worked around): batch sends require a
  single explicit user approval of the previewed list (`send-all --confirm`),
  one-time sends require explicit `--confirm`, dedupe via ledger + `state/`,
  house note format, company gate (only people currently AT the target company).
- If a parser error appears, follow the repair procedure inside the skill
  (fixture → rewrite `parsers/<parser>_vN.py` → `check` → promote → re-run).

## Resume

All résumé work runs through the `resume` skill at
`.agents/skills/resume/SKILL.md` — read it before building. The résumé is
**code-rendered from data**, never a hand-written `.tex`:

- Content lives in `resume_cv.json`; the LaTeX comes from the frozen Jake
  template (`templates/cv-jake.tex`); the pipeline guarantees one page by
  trimming text, never geometry. The LLM only proposes an ordering plan.
- Command: `./.venv/bin/python -m cli resume build --company <slug>
  [--variant generic|kmp|all-roles|reduced] [--city noida|bangalore]
  [--jd-file f | --jd "…"] [--steer "…"]`. Also `check`, `gate`, `variants`,
  `cv`, `plan`.
- Two twins are always produced: Gmail at the base path, Outlook nested under
  `outlook/`.
- **Hard rules:** every house rule is a code gate (`cli resume gate` must PASS);
  output goes to **Google Drive only**. Never commit or push résumé PDFs to
  GitHub — `output/` is gitignored and résumé files must stay out of git.
- Before presenting a résumé, run `cli resume check <file>` and confirm the gate
  output; a resume with warnings is not shipped.
