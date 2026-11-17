---
name: resume
description: Create or tailor a one-page resume as CODE, not a hand-written .tex. Use when asked to "make a resume", "tailor my CV", "resume for <company>", "generate the generic/KMP resume", "build a resume from this JD", or "check this resume". Renders from structured data (resume_cv.json), compiles with pdflatex, trims text to one page, blocks every house rule (no em dashes/tildes, no POS, correct dates), builds Gmail + Outlook twins, and files them to Google Drive.
---

# Resume (CLI-first, code-based)

This replaces the old career-ops flow where an LLM hand-wrote
`output/cv-…-{company}-{date}.tex` and the rules lived only in prose (which is how
the Cloud Analogy resume shipped 8 em dashes). Here the content is data, the
LaTeX is rendered by code from a frozen template, and the gates block violations
before anything is filed. **The LLM only proposes an ordering/emphasis plan; code
validates it and renders.**

**Run from the repo root** with the project venv:

```bash
./.venv/bin/python -m cli resume <command>
```

## Build a resume

```bash
# Generic (two cities on file), no JD needed but a JD tailors it:
./.venv/bin/python -m cli resume build --company generic:noida
./.venv/bin/python -m cli resume build --company generic:bangalore

# Tailored for a company, from a JD (file or inline text):
./.venv/bin/python -m cli resume build --company acme --jd-file /tmp/jd.txt
./.venv/bin/python -m cli resume build --company acme --jd "…full posting…"
./.venv/bin/python -m cli resume build --company acme --steer "lead with performance work"

# Category variants:
./.venv/bin/python -m cli resume build --company kmp:bangalore     # Kotlin Multiplatform
./.venv/bin/python -m cli resume build --company all-roles:noida   # broader than mobile
./.venv/bin/python -m cli resume build --company reduced --variant reduced  # overqualified roles

# Offline / test (no LLM, do not touch Drive):
./.venv/bin/python -m cli resume build --company generic:noida --no-llm --no-drive
```

It prints progress lines, then a JSON result
(`status, variant, city, pages, bottom_whitespace_in, trimmed, gmail_pdf,
outlook_pdf, drive`). **Paste the progress lines into chat as they run.**

### Slugs and where files land
`--company` picks both the content variant and the Drive folder. **Filenames are
never suffixed — folders carry the meaning.**

| `--company` | content | Drive destination | filename |
|---|---|---|---|
| `generic:noida` / `generic:bangalore` | generic | `resume-careerops/generic/<city>/` | `file_names.variant` |
| `kmp:<city>` | kmp | `resume-careerops/kmp/<city>/` | `file_names.variant` |
| `all-roles:<city>` | all-roles | `resume-careerops/all-roles/<city>/` | `file_names.variant` |
| `reduced` | reduced | `resume-careerops/reduced/<city>/` | `file_names.variant` |
| `<company>` | generic unless `--variant` | `resume-careerops/by-company/<company>/` | `file_names.company` |

Both emails are always produced: your Gmail address at the base path and your
Outlook address nested under `outlook/` (both from `config.local.json`). Resumes
are filed to **Google Drive only** — this repo does **not** commit or push résumé
PDFs to GitHub.

## Rules enforced in CODE (never worked around)
- **Jake Gutierrez LaTeX, always one page.** The preamble is frozen; geometry
  (`\addtolength`, margins, font size, `\fitgap`) cannot be changed by the
  builder. If it overflows, the pipeline **trims text** (lowest-priority bullet
  first) and recompiles until it fits. `cli resume check` fails a hand-edited
  `.tex` that moved the geometry.
- **No em dashes, no tildes.** The renderer escapes content, so it cannot emit
  them; the gate still checks the compiled PDF text.
- **Banned phrasing:** `POS`, `full revamp`, `managed-devices`, `responsible for`,
  `helped`, `worked on`, `assisted`, `participated in`.
- **Section order + header:** Summary, Experience, Projects, Technical Skills,
  Education; header is one line, phone · email · LinkedIn · GitHub, **no city**.
  The presented location lives on the current-employer entry only.
- **Current-employer dates:** one explicit end date, identical on every variant,
  set in `config.json` → `resume.date_rule` (the role ended; BGV catches drift).
  Leave `date_rule.company` empty to switch the check off.
- **Location flip:** the current-employer entry shows your default city;
  `--city <variant>` flips only that entry. No other entry's location changes.
- **KMP framing only on KMP resumes.** The `Service Cloud = KMP` bullet and the
  Cross-Platform skills line exist only in the `kmp` variant.
- **Reduced variant only when explicitly asked** (`--variant reduced`): the oldest role reads
  as Backend (Java/Spring Boot), the previous employer drops its lead title.
- **No invented facts.** The LLM summary is rejected if it cites a number that
  isn't in `resume_cv.json`; bullets are chosen by id, never written freehand.

## Check / debug
```bash
./.venv/bin/python -m cli resume check <file.tex|file.pdf> [--variant generic]
./.venv/bin/python -m cli resume gate      # the gate's own regression tests
./.venv/bin/python -m cli resume variants  # variants + content counts
./.venv/bin/python -m cli resume cv        # dump the structured CV data
./.venv/bin/python -m cli resume plan --variant kmp --jd-file /tmp/jd.txt   # inspect the plan
```

## Editing content
Content lives in **`resume_cv.json`** (bullets, tags, variant gating, dates);
knobs live in **`config.json` → `resume`** and, for anything personal, in the
gitignored **`config.local.json`** (emails, Drive path, date rule). Change those,
not the `.tex`. The frozen template is `templates/cv-jake.tex`; **never edit its
geometry**.
