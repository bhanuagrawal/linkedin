# LinkedIn Outreach — Agent System

CLI-first orchestrator: paste a job link → the pipeline runs
(Jd fetch → liveness → people search → pick → draft) with live step logs →
stages notes → you send manually from LinkedIn.

**Hard rule: this code cannot send anything. Staging is the ceiling.**

Coding agents drive it by running the CLI directly — no MCP needed. Every run
streams timestamped lines to stdout and appends them to
`state/runs/<run_id>.log`, so the agent can tail the log and keep the user posted.

## Setup (once)

First clone? Follow **`SETUP.md`** — it covers the personal `config.local.json`,
your `resume_cv.json`, the browser extension, and the skills.

```bash
./setup.sh                # creates .venv, installs deps
```
Any OpenAI-compatible endpoint works. Credentials come from environment
variables (or a gitignored `.env`, which shell exports override):

| Variable | Meaning |
|---|---|
| `LLM_API_KEY_ENV` | *name* of the var holding your key |
| `LLM_API_KEY` | the key itself |
| `LLM_BASE_URL` | endpoint base URL, `/v1` included when needed |
| `LLM_MODEL` | model id, written `provider/model` |
| `THINKER_LLM_MODEL`, `NOTHINK_LLM_MODEL` | optional: smarter / cheaper models |

Copy `.env.example` to `.env` and fill it in. No model id is ever hardcoded in
`config.json`, so `make_llm()` in `core.py` is the only place a provider is
configured.

## Run
```bash
./.venv/bin/python -m cli start <job-url> [--steer "..."]   # background; prints {run_id, log}
./.venv/bin/python -m cli poll <run_id> [since_line]        # new log lines + {done, status, result}
./.venv/bin/python -m cli pipeline <job-url> [--steer "..."] # blocking, live stdout
./.venv/bin/python -m cli prepare [--limit N] [--rerun]     # tabs with notes pre-filled (you click Send)
./.venv/bin/python -m cli staged                            # STAGED rows (manual send queue)
./.venv/bin/python -m cli verify                            # read-only sent reconciliation
./.venv/bin/python -m cli check <parser>                    # contract-test a parser vs its fixture
./.venv/bin/python -m cli scan                              # standalone scan utility (no LLM)
./.venv/bin/python -m cli            # interactive chat orchestrator (REPL)
./.venv/bin/python -m cli run <job-url>   # pre-seed the chat with a link
```
`start` returns immediately so a coding agent can poll without blocking the chat;
`poll` prints new lines you relay to the user. After staging, `prepare` opens one
Chrome tab per person with the note already in the box, stopped at Send.
**You click Send.** Nothing is ever sent by this tool.

## Teardown for a new repo
```bash
python -m cli
# paste: https://www.linkedin.com/jobs/view/NNNNNNNNN
# orchestrator stages people + notes → LinkedIn → verify
```

## Layout
```
config.json        # every knob: models, agent prompts, browser, fit, notes, profile, MCP
cli.py             # entry: start/poll/pipeline/prepare/staged/verify/check/scan + chat REPL
agents_module.py   # orchestrator + worker agents (PeoplePicker, NoteDrafter) as tools
scrape.py          # CDP browser attach + LinkedIn recipes (job page / people search / sent page)
parsers/           # versioned parsers (jobs/jd/people) + active.json — self-healing target
doctor.py          # ParserDoctor agent: heals broken parsers, sandbox-tested, promotes vN+1
stage.py           # ledger writer (STAGED rows), reconcile sent-page
pipeline_headless.py # deterministic pipeline used by cli start/poll/pipeline (+ MCP)
prepare.py         # staged tabs plus explicit one-time request sending
mcp_server.py      # optional legacy MCP adapter (not used by opencode)
evals.py           # note validators + keyword fit fallback (fail = loud, gated)
fit.py             # LLM fit assessor over the full JD (hard-reject + stack guardrail)
tracker.py         # jobs.csv job tracker — ONE row per job with a 3-way status
resume.py          # resume pipeline — build/check/gate/variants (Drive-only output)
resume_cv.json     # structured CV: bullets, tags, keep-priority, variant gating, dates
resume_cv.py       # resolve() — variant + city → the exact bullet set to render
resume_render.py   # frozen Jake LaTeX template → PDF (+ page count, bottom whitespace)
resume_tailor.py   # LLM plan (ordering/emphasis) + validate_plan + deterministic fallback
resume_evals.py    # resume gates: banned tokens, em dash, dates, header, gate regression cases
templates/         # cv-jake.tex — frozen geometry; never edit the preamble
prompts/           # LLM agent instructions (incl. resume_tailor.txt)
core.py            # config, ledger, state, git, LLM factory (opencode gateway)
state/             # gitignored: seen-reqs, seen-handles, contacted, incidents, fixtures, sessions
jobs.csv           # the clean tracker: job_id, company, role, score, link, status, updated
ledger.md          # outreach pipeline detail (staged notes per person; tracker is the summary)
ARCHITECTURE.md    # agent topology, LLM budget, eval gates, self-heal design
```

## Tracker (`jobs.csv`)
One row per job, everything the daily scan judged INTERESTED:
`job_id,company,role,score,link,status,updated`. Exactly three statuses:
- `no action yet` — scan-discovered, nothing done
- `reached out` — invite tabs were opened for the job (prepare) and/or sent
- `to ignore` — marked not-wanted (user call)
Rewrites never change an existing status; the daily scan only inserts new rows
and refreshes scores.

## Resume — code-based, Drive-only

The résumé is **rendered from data**, not hand-written `.tex`. Content lives in
`resume_cv.json`; the LaTeX is produced from a frozen Jake Gutierrez template;
the pipeline guarantees one page by **trimming text only** (never geometry). The
LLM only proposes an ordering/emphasis plan (`resume_tailor`); code validates it
and renders. Every house rule is a code gate, so the old failure mode — an LLM
hand-writing a `.tex` and shipping em dashes — cannot recur.

```bash
./.venv/bin/python -m cli resume build --company generic:noida          # generic, 2 cities on file
./.venv/bin/python -m cli resume build --company kmp:bangalore          # Kotlin Multiplatform
./.venv/bin/python -m cli resume build --company all-roles:noida        # broader than mobile
./.venv/bin/python -m cli resume build --company reduced --variant reduced
./.venv/bin/python -m cli resume build --company acme --jd-file /tmp/jd.txt [--steer "…"]
./.venv/bin/python -m cli resume check <file.tex|file.pdf> [--variant generic]
./.venv/bin/python -m cli resume gate        # the gates' own regression tests
```

- **Two twins, always:** your Gmail address at the base path and your Outlook
  address nested under `outlook/` (both set in `config.local.json`).
- **Destination:** Google Drive only —
  `resume-careerops/{generic|kmp|all-roles|reduced}/<city>/<file_names.variant>`
  and `resume-careerops/by-company/<company>/<file_names.company>`. Filenames are
  never suffixed; folders carry the meaning. **This repo does not commit or push
  résumé PDFs to GitHub** (`output/` is gitignored).
- **Gates (fail loud):** no em dashes / tildes; banned tokens (`POS`, `full
  revamp`, `managed-devices`, `responsible for`, `helped`, `worked on`,
  `assisted`, `participated in`); one-line header `phone · email · LinkedIn ·
  GitHub` with no city; the configured employer's dates (`resume.date_rule`);
  KMP framing only on the KMP résumé.
- **Single-page fit:** overflow trims the lowest-priority bullet (oldest role
  first), recompiles until it fits; geometry and preamble are frozen.
- Skill: `.agents/skills/resume/SKILL.md`. Full command surface:
  `build`, `check`, `gate`, `variants`, `cv`, `plan`.


## Ship it: CLI + skill

**Primary path — run the CLI.** Coding agents (opencode, Claude Code, Codex, …)
run `./.venv/bin/python -m cli start|poll|pipeline|prepare|verify` directly and
relay the streamed log lines. No server, no transport, no per-client tool wiring.
Install the console script if you like: `pipx install -e .` → `outreach <command>`.

**As a skill** for coding CLIs: `.agents/skills/linkedin-outreach/SKILL.md`
(symlinked into `.claude/skills` and `.opencode/skill`) — the CLI playbook + repair
procedure.

**Repair when LinkedIn changes:** `./.venv/bin/python -m cli check <parser>` runs
the active parser against the last captured fixture and prints PASS/FAIL.
`./.venv/bin/python -m cli check gate` contract-tests the company gate
(`evals.GATE_CASES` incl. the M365Consult card-vs-profile regression).

**Optional MCP adapter (legacy).** `mcp_server.py` still exposes the same pipeline
as MCP tools (`outreach_run`/`start`/`poll`, `verify_sent`, `prepare_invites`) via
`outreach-mcp` for clients that only speak MCP. It is **not** wired into opencode —
prefer the CLI.

Config: all knobs in `config.json`; deployment overrides via env:
`OUTREACH_HOME`, `OUTREACH_CONFIG`, `OUTREACH_STATE_DIR`, `OUTREACH_LEDGER`.

## Configuration
`config.json` is the single configuration source. Each agent is independently
editable under `agents`: name, model key, temperature key, max turns, priorities,
and full role instructions. Profile claims such as years, employer, stack,
portfolio, and proof points also come from JSON; they are not embedded in agent
code. Change JSON, restart the process, and the next run uses the new values.

The default agents are `orchestrator`, `fit`, `picker`, `drafter`, and `doctor`. Models
are selected through `llm.orchestrator_model` / `llm.worker_model`; no model name
is required in Python source.

## Scope
Link-only: paste one LinkedIn job URL → vetted STAGED notes. Discovery/scanning
is NOT part of the agent (`scan` is a standalone utility command).

## Design notes
- Sourcing targets ~10 people across a MIX (hiring manager / engineers / recruiters,
  + founders at small companies) via category-tagged LinkedIn queries.
- Notes come in two variants (engineer referral / recruiter consideration); tone
  rules (no leading years, no "strong fit", capability over badges) are enforced.
- Agents = OpenAI Agents SDK `Agent` objects; the chat orchestrator routes to
  them via handoffs/agents-as-tools and an `ask_human` function tool.
- Deterministic stages are pure Python (no LLM). LLM only where judgment helps:
  picking people, drafting notes.
- Workflow runs remain stage-only; `send_one_time_request` is a separate, explicit
  single-recipient path and requires `confirm=true`.
- Browser automation uses Playwright `connect_over_cdp` against the automation
  Chrome (`chrome-automation.sh` profile). Reuse blank tabs; retry navigations.
