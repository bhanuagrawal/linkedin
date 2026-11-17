# Set up your own job hunt

This repo is two systems built on the same idea: **do the mechanical work in
code, keep the judgment (and every send) with the human.**

1. **Outreach pipeline** — paste a LinkedIn job link (or an ATS link, or a post
   that embeds one). It fetches the JD, judges fit, finds current employees at
   that company, picks the right people, drafts connection notes, and stops.
   It never sends: it stages rows, then opens tabs with the note pre-filled and
   leaves them at the Send button.
2. **Code-rendered résumé** — your CV lives as data (`resume_cv.json`), the
   LaTeX comes from a frozen template, and a gate blocks em dashes, "Present"
   drift, banned phrasing and geometry changes. One page is achieved by trimming
   text, never spacing.

Everything personal is gitignored. Nothing you fill in below is ever committed.

---

## 1. Requirements

- **Python 3.11+** (the venv is created by `setup.sh`)
- **A Chromium-family browser** with the `browse` extension installed and paired
  (all browser work goes through your real, already-logged-in profile — that is
  what makes LinkedIn and Gmail work without cookies in code)
- **A coding agent** (opencode, Claude Code, Codex, …) to drive the CLI and read
  the skills in `.agents/skills/`
- **LaTeX** (`pdflatex`, `pdftotext` from poppler) only if you want the résumé
  half. macOS: `brew install --cask mactex-no-gui poppler`
- **An LLM endpoint** reachable through the OpenAI Agents SDK (see section 3)

## 2. Install

```bash
git clone <your-fork-or-this-repo> my-job-hunt && cd my-job-hunt
./setup.sh                 # python 3.12+ check, .venv, deps from pyproject
```

## 3. Point it at an LLM

This is the one step that cannot be guessed from the code: credentials and model
ids are read from environment variables (or a gitignored `.env` at the repo
root). Shell exports always win over `.env`.

```bash
cp .env.example .env
$EDITOR .env
```

| Variable | Meaning |
|---|---|
| `LLM_API_KEY_ENV` | the *name* of the variable holding your key, e.g. `LLM_API_KEY` |
| `LLM_API_KEY` | the key itself |
| `LLM_BASE_URL` | endpoint base URL, `/v1` included when the provider wants it |
| `LLM_MODEL` | model id as `provider/model`; everything after the slash is used |
| `THINKER_LLM_MODEL` | optional stronger model for the orchestrator and fit calls |
| `NOTHINK_LLM_MODEL` | optional cheap non-reasoning model for note drafting |
| `LLM_HEADERS_JSON` | optional extra headers as JSON |

Nothing is hardcoded: `make_llm()` in `core.py` is the only provider hook. Any
OpenAI-compatible chat endpoint works (OpenAI, OpenRouter, a local vLLM/Ollama
gateway, a corporate proxy).

Verify it before anything else:

```bash
./.venv/bin/python -m cli resume gate        # no LLM needed
./.venv/bin/python -m cli start <job-url>    # first real LLM call
```

## 4. Your private config

```bash
cp config.local.example.json config.local.json
$EDITOR config.local.json
```

Fill in:

| Key | What it is |
|---|---|
| `profile.name`, `profile.years` | your name and years of experience |
| `profile.portfolio`, `note.portfolio` | the link every note includes |
| `note.recruiter_facts` | one line of your strongest career facts |
| `proof_points` | 3-4 capabilities you can defend, stack named |
| `resume.emails` | the two addresses that get the CV twins |
| `resume.drive` | Google Drive folder to file PDFs into, or `""` to keep them local |
| `resume.file_names` | filenames used inside those Drive folders |
| `resume.date_rule` | optional: one employer's dates the gate must enforce |
| `agents.picker.name_rule` | optional candidate-name filter; empty = no filter |

`config.json` stays tracked and holds only shareable defaults. `config.local.json`
is merged over it key-by-key (nested dicts merge), so you override just the keys
you care about.

## 5. Your prompts

The tracked prompts are generic templates. Copy them to the gitignored local
folder and put your own facts in:

```bash
mkdir -p prompts/local
cp prompts/fit.txt prompts/drafter_generic.txt prompts/email.txt prompts/resume_tailor.txt prompts/local/
$EDITOR prompts/local/*.txt
```

What to change, at minimum:

- `prompts/local/fit.txt` → the **CANDIDATE PROFILE** block: this is what fit and
  scoring judge you against. Also edit the city list and the "AVOID" platforms.
- `prompts/local/drafter_generic.txt` → the two skeletons (your stack, your
  recruiter facts).
- `prompts/local/email.txt` → the sender-voice line.
- `prompts/local/resume_tailor.txt` → your facts, your variant framing.

`config.local.example.json` already points `agents.*.prompt_file` at these paths.

## 6. Your CV data (résumé half only)

```bash
cp resume_cv.example.json resume_cv.json
$EDITOR resume_cv.json
```

Replace every fact. Keep the shape: `profile`, `summaries`, `education`,
`experience[].bullets[]` (each with `keep` priority and `tags`), `projects`,
`skills`. Never put a number here you cannot defend in an interview — the gate
does not check truth, only consistency.

Then sanity check:

```bash
./.venv/bin/python -m cli resume gate          # gate's own regression tests
./.venv/bin/python -m cli resume build --company generic:noida --no-llm --no-drive
```

## 7. First outreach run

```bash
./.venv/bin/python -m cli start <linkedin-job-url>   # background; prints run_id + log path
./.venv/bin/python -m cli poll <run_id>              # stream new log lines until done
./.venv/bin/python -m cli prepare --limit 10         # tabs with notes pre-filled, at Send
```

Read the notes, then send them yourself in the browser. Or preview a batch with
`send-all` and pass `--confirm` only after you have read every name and note.

**Hard order of operations, do not shortcut it:** draft → read → stage → prepare
→ *you* send. Any automation that clicks Send without your explicit approval is
a bug, not a feature.

## 8. Daily scan (optional)

`scripts/daily_jobs_scan.sh` runs the first page of a saved LinkedIn search
through the jobs-scan skill. It derives the repo root from its own path, so it
works from any clone. To schedule it on macOS, wrap it in a LaunchAgent; the
transcript lands in `state/daily-scan/<date>.log`.

## What is gitignored (and why)

| Path | Why it must never be committed |
|---|---|
| `config.local.json` | your name, emails, Drive path, career facts |
| `prompts/local/` | your prompts, which name real employers |
| `ledger.md` | every person you contacted, their profile URL, your note, the status |
| `jobs.csv` | your job pipeline and its statuses |
| `resume_cv.json`, `cv.md`, `resume_cv_hypothetical.json` | your CV, phone number included |
| `state/`, `output/`, `.venv/`, `.claude/` | runtime state, builds, secrets-adjacent caches |

If you ever publish a fork, check `git status` first: the résumé PDFs and the
ledger are the two things people leak by accident.

## Guardrails this repo enforces in code

- The pipeline **cannot send**. Staging is the ceiling; `send-all` needs one
  explicit `--confirm` after a preview of every name and note.
- A note must pass evals: length, greeting, both links, no "strong fit", no
  leading years, no banned phrasing.
- People are only ever picked from the fetched candidate list — the LLM cannot
  invent a person, and the company gate drops anyone not currently at the target
  company.
- The résumé gate blocks em dashes, tildes, banned phrasing, geometry changes,
  city-in-header, and a stale date on the configured employer.

## If LinkedIn changes its DOM

Parsers are versioned (`parsers/jobs_v1.py`, `people_v1.py`, `jd_v1.py`) with
fixtures. `./.venv/bin/python -m cli check <parser>` contract-tests one against
its latest fixture; when it fails, the repair procedure is in
`.agents/skills/linkedin-outreach/SKILL.md`.
