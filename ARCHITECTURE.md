# Architecture — what runs where

## 1. Agent topology
Chat orchestrator pattern (OpenAI Agents SDK):
- **OutreachOrchestrator** (`agents_module.py`) — the top-level agent you talk to
  in the terminal. Routes work through 7 function tools.
- **PeoplePicker** + **NoteDrafter** — worker `Agent` objects wrapped INSIDE the
  orchestrator's tools (`pick_people`, `draft_note` call `Runner.run(worker)`
  internally) = the agents-as-tool pattern.
- **ParserDoctor** (`doctor.py`) — worker agent that fires ONLY when a parser
  fails its contract; writes the next parser version.

## 2. LLM calls per job-link run (one gateway, all glm-5.3)
| Call site | Count |
|---|---|
| Orchestrator | 1 per chat turn + 1 per tool result → 5–8 per full run |
| FitAssessor | 1 per job URL (reads the full description) |
| Picker | 1 (retry ≤2; picks ~10 across categories) |
| Drafter | 1 per note (retry ≤2 per note; ~10 notes per run) |
| ParserDoctor | 0 when healthy; ≤2 attempts on breakage |
Typical full run ≈ 12–30 calls (fit + pick + ~10 notes with retries). Chatting without a link = 1 per message.

## 3. Intelligence vs code
| LLM (judgment) | Code (deterministic) |
|---|---|
| Orchestrator: planning, what to ask | Browser/CDP recipes, all scraping |
| FitAssessor: is the JD really Android/mobile | hard-reject + stack guardrail |
| Picker: best referral path | Parsers (regex), contracts |
| Drafter: note wording | eval_note, fit filter, dedupe |
| Doctor: new parser code (on breakage) | Ledger write, git commit, sandbox, timeouts |

Principle: **LLM proposes, code validates and commits.** The LLM never touches
the ledger — only the `stage_note_rows` tool does, and evals gate drafts first.

## 4. Flow
```
you (chat) ──▶ ORCHESTRATOR (glm-5.3)
   ├─ get_job_details ──▶ CDP Chrome ──▶ jd parser ──▶ fit assessor      [LLM+code]
   ├─ find_candidates ──▶ people search ──▶ people parser + dedupe     [code]
   ├─ pick_people ─────▶ PICKER agent ──▶ URL validator                [LLM→code]
   ├─ draft_note ───────▶ DRAFTER agent ──▶ eval_note (retry ≤2)       [LLM→code]
   ├─ stage_note_rows ──▶ ledger.md STAGED + git commit                [code]
   │                        ▲ CEILING — no send tool exists

breakage: parser contract fail ──▶ DOCTOR ──▶ sandbox test ──▶ promote vN+1
after YOU send: cli verify ──▶ read sent page ──▶ reconcile            [read-only]
```

## 5. Eval gates (all code)
1. `fit` — after the JD fetch, `fit.py` decides fit from the **full description**
   (+ title/company/location) via the FitAssessor LLM, NOT a title keyword match.
   Layered: deterministic hard-reject (intern/fresher/BPO) → LLM verdict → code
   guardrail (LLM may only say "fit" if a real stack signal appears in
   title+description; otherwise overridden) → keyword fallback if the LLM fails.
   Drops non-Android/mobile/kotlin work before anything else runs.
2. `eval_note` — after every drafter output: 120–300 chars, opens `Hi {First},`,
   contains the job link (da.gd short link for career-site postings, else the
   linkedin.com/jobs URL as-is) + portfolio (full https), a referral/consideration ask,
   no leading years, no self-labels, single line. Two variants by `person_type`
   (engineer=referral / recruiter=consideration). Fail → retry with error feedback
   → fail loudly. Never staged with errors.
3. Parser contracts — after every parse; failure on non-empty input triggers
   the doctor (self-heal), max 2 attempts per run, 3 cumulative failures →
   HUMAN NEEDED escalation.
4. Picker URL-membership — picks must exist verbatim in the candidate list.
5. Dedupe guards — req IDs + LinkedIn handles checked before staging.

Structural gate: **no send tool exists in the codebase.** Staging is the
ceiling; `verify` is read-only.

## Scope
This agent is **link-only**: one LinkedIn job URL in → vetted STAGED notes out.
No discovery/scanning inside the agent (`scan` exists only as a standalone CLI
utility, not an agent tool). A future scanner agent system can compose this one
by driving `python -m cli run <url>` per discovered link.

## 6. Self-healing parsers
- `parsers/{name}_vN.py` — versioned pure functions; `parsers/active.json`
  points at the active version (git-committed, diffable, revertible).
- Contract fail on non-empty input → fixture saved to `state/fixtures/` →
  doctor generates vN+1 → sandboxed test (`re`+`json` only, no builtins) →
  promoted on pass → git commit → next run uses it automatically.
- Deadlines: 90s per heal attempt; 3 cumulative failures per parser →
  escalation message (state/heal-fails.json), no more auto-healing.

## 7. Known operational facts (2026-09-30)
- LLM endpoint: opencode gateway `https://opencode.ai/zen/go/v1`, key from
  `~/.local/share/opencode/auth.json` (opencode-go), requires header
  `x-opencode-session` on every call.
- Gateway latency is erratic: glm-5.3-flash measured 31.5s for a trivial reply
  while glm-5.3 took 1.5s the same minute — worker_model currently pinned to
  glm-5.3. Re-check flash before assuming it's cheaper-faster.
- Doctor calls can exceed 90s with big prompts; deadline + escalation are in
  place (see §6). First heal observed: 2 attempts × 90s timeout → escalation
  recorded, fixture preserved, run halted loudly (by design).
- LinkedIn jobs page has NO stable h1 — parsing relies on document.title
  ("Title | Company | LinkedIn") + body text. Keep that property in any new
  jd parser version.

## 8. Integration — CLI-first (MCP optional, legacy)

**Primary path (2026-09-30): the CLI.** Coding agents run the pipeline in-process
via `cli.py` — no server, no transport, no per-client tool registration:

- `cli start <url>` — spawns the pipeline detached, prints `{run_id, log}`.
- `cli poll <run_id> [since]` — prints new log lines + `{next_line, done, status,
  result}`. The agent loops and pastes lines into chat → live progress anywhere.
- `cli pipeline <url>` — blocking run, streams the same lines to stdout.
- `cli prepare` / `cli staged` / `cli verify` / `cli check <parser>` — the rest.

This removes the custom-MCP friction with opencode/coding agents: the capability
is a command, its progress is stdout + `state/runs/<run_id>.log`, and the agent
relays it. Nothing depends on a client rendering MCP notifications.

**Optional MCP adapter — cross-process composition (built 2026-09-30).**
`mcp_server.py` still exposes the pipeline as MCP tools for clients that only
speak MCP (stdio transport = private to the spawning process). It is NOT wired
into opencode (`opencode.json` no longer registers it).

**Privacy model (two layers):**
1. Allowlist — `config.json mcp.expose` decides registration; only atomic tools
   are exposed (`outreach_run`, `outreach_status`, `verify_sent`). Granular
   internals (pick/draft/browser/granular-stage) are never registered, so a
   parent agent cannot compose around the evals/gates.
2. stdio transport — no network surface. Remote HTTP would need a token.

**Status contract (machine-readable):** `staged | needs_approval | no_fit |
inactive | no_candidates | error` — parents branch on this, never on prose.

**Proven live:** initialize → tools/list (allowlist honored) → outreach_run on
the Adyen req → full flow (fetch → fit → search → dedupe → pick → draft →
evals → stage) → Ankit Kumar staged with a 241-char eval-passing note →
re-run correctly returned `no_candidates` (dedupe).

**Gotchas fixed in the process (do not regress):**
- Playwright Sync API cannot run inside the MCP server's asyncio loop — the
  pipeline is sync, LLM calls wrap their own `asyncio.run` per call.
- Never share one AsyncOpenAI client across `asyncio.run` loops — its httpx
  pool binds to the first loop → "Event loop is closed". Agents are built
  fresh per call (`_picker()`, `_drafter()`, doctor `_doctor()`).
- Chat CLI is immune (single loop for the whole session); the bug only bites
  per-call-loop contexts (MCP tools, doctor, batch).

## 9. Steering channel (added 2026-09-30)
Every LLM-backed tool (`pick_people`, `draft_note`, `outreach_run`) accepts an
optional freeform `steering` string — the user's special asks in natural
language ("ignore Pooja", "prefer Bengaluru", "casual tone"). The orchestrator
forwards chat asks into it verbatim; the MCP tool exposes it cross-process.

Enforcement is layered by domain:
- **Exclusion of named people** — deterministic: names the steering text
  excludes are HARD-DROPPED from the candidate list before any LLM sees them
  (`_excluded_names()`), and reported in the result (`"excluded": [...]`).
- **Tone/preference asks** — LLM-compliance via the prompt channel; the
  transcript shows what was produced (human catches drift; incidents earn gates).
- **Deterministic tools** (stage/verify/evals) accept NO steering — the gates
  are instruction-immune by design. Steering steers judgment, never ceilings.

## 10. Progress emission (added 2026-09-30)
One event source, several sinks — implemented in all paths. **Primary sink
(CLI-first): `cli start` + `cli poll`** — the agent prints each polled line.

- **CLI start/poll (primary)**: `cli start <url>` spawns the pipeline detached and
  returns `{run_id, log}`; `cli poll <run_id> [since]` prints new `state/runs/
  <run_id>.log` lines plus `{next_line, done, status, result}`. The coding agent
  loops on `poll` and pastes lines into chat — works in any client, no MCP.
- **Headless pipeline** (`pipeline_headless.run_pipeline(job_url, steering, on_event)`):
  deterministic emit points at every stage (fetch → jd → fit → short link →
  people search → steering exclusions → dedupe → pick → per-draft evals →
  stage → done). `on_event` is optional; failures in the callback are swallowed
  so progress can never break a run.
- **Run log (always)**: every run writes `state/runs/<run_id>.log` (timestamped
  lines). `run_id` is returned in every result — any caller, any client, can
  tail it. This is the universal fallback when a client doesn't render progress.
- **MCP progress notifications**: `outreach_run` is async, runs the sync
  pipeline via `anyio.to_thread.run_sync`, and forwards events back with
  `anyio.from_thread.run(ctx.report_progress, n, None, msg)`. Sessions no-op
  when the client didn't pass a `progressToken`. `ctx` is injected by type
  annotation and never appears in the tool schema (verified).
- **CLI step lines**: `cli._make_hooks()` returns a `RunHooks` emitter that
  prints `⚙ tool…` / `✓ summary` live during the turn (`_summarize()` renders
  our JSON tool results as one-liners).

Known limits (by protocol, not our code): tool calls still end with one result;
progress is a side channel that clients must opt into and render. For clients
that don't, the run log + final JSON are authoritative.

## 11. People-search precision + contract fix (2026-09-30)
Incident: outreach on Sarvam got "0 candidates, parser/self-heal errors" and the
doctor ran (150s x2) for nothing. Root causes + fixes:
- **Search**: the job said "Sarvam", the LinkedIn page is "Sarvam AI"; and
  appending "android OR mobile" to a company term broadens LinkedIn's ranking to
  generic Android people, losing the company entirely. Fix: capture
  `company_slug` from the job page (`/company/<slug>`), search narrow-first
  (`"<slug words> android"` → quoted company → wide OR) and stop at the first
  query whose cards mention the company.
- **Contract**: `contract_people` treated "0 parsed from non-empty cards" as a
  parser break — but that is the normal outcome when the search returns people
  who don't work at the company. It now fails only when cards that MENTION the
  company parse to zero; a company-less result set is legitimate-empty (no heal).
- Spurious heal-failure counters were reset; the doctor only fires on real breakage.

## 11b. Category-aware sourcing (2026-09-30, per learnings doc)
`scrape.search_people` now runs a mix of quoted queries per req instead of a single
"company android" search:
- categories: **hiring_manager** ("android manager"/"mobile lead"), **engineer**
  ("android"/"android OR mobile"), **recruiter** ("recruiter"/"talent acquisition"),
  plus **leadership** ("founder"/"cto"/"vp engineering") only when the company looks
  small (< `people.small_company_threshold`).
- per-category early stop (`category_targets` × 2 + 2) bounds browser time.
- each candidate is (re)classified by HEADLINE (`_classify`) — a "founder" query can
  rank a staff engineer, so the bucket reflects the truth.
- dedupe by handle AND (name, headline) — LinkedIn can surface one person under
  multiple url forms across queries.
- the returned pool is **balanced/interleaved** so the picker sees a mix, then picks
  ~`people.picks_per_req` (10). `company_token_mode` defaults to **off** now: the
  queries already quote the company and the soft filter was dropping legitimate
  recruiters (their headline often omits the company).


## 12. Prepare invites — the last mile (2026-09-30)
`prepare.py` + MCP tool `prepare_invites(limit, rerun_prepared)`:
- reads STAGED ledger rows, parses the note text out of the ledger cell
- refuses rows whose note fails the house evals (listed as `needs_redraft`)
- per person: opens a NEW tab in the automation Chrome, navigates to
  `linkedin.com/preload/custom-invite/?vanityName=<handle>`, clicks "Add a note",
  fills the textarea, and **leaves the tab at the Send button** (`b.detach()` keeps
  tabs open; Playwright disconnects without closing Chrome)
- records results in `state/prepared.json`; already-prepared handles are skipped
This is the "open Chrome tabs to send manually" pattern from the .md workflow,
upgraded with pre-filled notes. Send is still human-only — structurally.

## 13. Resume pipeline — data-driven LaTeX, Drive-only (2026-10-17)

Replaces the career-ops resume flow, where an LLM hand-wrote
`output/cv-…-{company}-{date}.tex` and the house rules lived only in prose (that
is how a resume shipped 8 em dashes). Here **code owns everything except the
ordering plan**.

```
you ──▶ cli resume build ──▶ resume.py (orchestrator)
   ├─ resume_tailor  ──▶ LLM plan (emphasis/ordering) ──▶ validate_plan   [LLM→code]
   ├─ resume_cv.resolve(variant, city, plan) ──▶ exact bullet set         [code]
   ├─ resume_render  ──▶ frozen template + pdflatex ──▶ pages/whitespace   [code]
   ├─ fit loop: pages>1 ──▶ trim lowest-priority TEXT ──▶ recompile        [code]
   ├─ resume_evals(eval_resume_tex + eval_resume_pdf) ──▶ PASS/FAIL        [code]
   └─ two email twins (Gmail base + outlook/) ──▶ Google Drive only        [code]
```

| LLM (judgment) | Code (deterministic) |
|---|---|
| ResumeTailor: bullet order + which to lead with | `resume_cv.json` = the content; ids chosen, never written freehand |
| Summary emphasis read from the JD | LaTeX render + frozen geometry (preamble unreachable) |
| | single-page fit — trims text, never geometry |
| | gates: em dash/tilde, banned tokens, header (no city), dates, variant framing |
| | destination convention + Gmail/Outlook twins + Drive sync |

Design invariants (do not regress):
- **The LLM cannot invent facts.** A summary citing a number absent from
  `resume_cv.json` is rejected; bullets are selected by id.
- **Geometry is frozen.** `\textheight`, margins, font size and `\fitgap` are set
  once in `templates/cv-jake.tex`; the builder has no handle on them.
  `cli resume check` fails a hand-edited `.tex` whose geometry moved.
- **One page via text trim.** Overflow drops the lowest-priority tail bullet
  (oldest role first, `min_bullets_per_role` floor), then the lowest-keep
  project; it recompiles until it fits.
- **Banned-token matching uses word boundaries** (so `Compose` is not read as
  the banned `POS`).
- **Body marker is `<<<RESUME_BODY>>>`** — the template's own comment once
  mentioned `%%BODY%%`, and `str.replace` duplicated the whole document.
- **Drive only.** `output/` is gitignored; résumé PDFs are never committed or
  pushed (the user's explicit instruction). `finalize_to_drive` copies to
  `resume-careerops/…`; company builds land in `by-company/<company>/`.

Variants: `generic` (the date-rule employer's dates read the same on every
variant, since that role ended), `kmp` (KMP framing: the KMP bullet plus the
Cross-Platform skills line), `all-roles`, `reduced` (oldest role as
Backend/Java-Spring Boot, the previous employer drops its lead title). Location
flip: `--city <variant>` moves only the current-employer entry.
Gate contract tests: `cli resume gate` must print PASS.

