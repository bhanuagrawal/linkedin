"""Shared runtime: config, ledger, state, git, Browser-over-CDP helpers."""
import json
import os
import re
import subprocess
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# Deployment-friendly overrides: OUTREACH_HOME (data root), OUTREACH_CONFIG,
# OUTREACH_STATE_DIR, OUTREACH_LEDGER. Defaults keep the repo-local behaviour.
HOME = Path(os.environ.get("OUTREACH_HOME", str(ROOT)))


def _load_env_file() -> None:
    """Load KEY=VALUE lines from an optional repo-root .env (gitignored).

    A key already present in the real environment always wins, so shell exports
    are never shadowed. Missing file is fine.
    """
    path = Path(os.environ.get("OUTREACH_ENV_FILE", str(ROOT / ".env")))
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def _deep_merge(base: dict, over: dict) -> dict:
    """Merge `over` onto `base`; nested dicts merge, everything else replaces."""
    out = dict(base)
    for key, val in over.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = val
    return out


def _load_config() -> dict:
    """config.json plus an optional config.local.json overlay.

    Everything personal (name, portfolio, proof points, emails, Drive path,
    resume date rule) lives in config.local.json, which is gitignored. The
    tracked config.json stays shareable. The overlay sits next to the config
    file unless OUTREACH_CONFIG_LOCAL points elsewhere.
    """
    path = Path(os.environ.get("OUTREACH_CONFIG", str(ROOT / "config.json")))
    cfg = json.loads(path.read_text())
    local = Path(os.environ.get("OUTREACH_CONFIG_LOCAL", str(path.parent / "config.local.json")))
    if local.exists():
        cfg = _deep_merge(cfg, json.loads(local.read_text()))
    return cfg


_load_env_file()
CFG = _load_config()


def state_dir() -> Path:
    d = Path(os.environ.get("OUTREACH_STATE_DIR", str(HOME / CFG["paths"]["state_dir"])))
    d.mkdir(parents=True, exist_ok=True)
    return d


def ledger_path() -> Path:
    return Path(os.environ.get("OUTREACH_LEDGER", str(HOME / CFG["paths"]["ledger"])))

# ---------------------------------------------------------------------------
# LLM model factory — provider/model sirf ENV se (dekho ~/agentconfig/).
# Badalne ke liye: python3 ~/agentconfig/llmctl.py switch <provider>
# ---------------------------------------------------------------------------
ROLE_OF_KEY = {"orchestrator_model": "thinker", "worker_model": "llm",
               "evaluator_model": "llm", "draft_model": "nothink"}
# role -> env var that carries the qualified model id. `nothink` is a
# non-reasoning model used for mechanical drafting (fast, no hidden thinking);
# it shares the text provider's base_url/key, so only the id env differs.
ENV_OF_ROLE = {"thinker": "THINKER_LLM_MODEL", "llm": "LLM_MODEL",
               "nothink": "NOTHINK_LLM_MODEL"}


def make_llm(model_key: str = "worker_model", *, backend: str | None = None):
    """Model from ~/agentconfig/agentconfig.env (env vars).

    `backend` (ya LLM_BACKEND env) = claude-sub | openai-compat | fake ho to
    shared llm_backends se Chat lo aur `BackendModel` se agents.Model bana do.
    Warna purana OpenAI-compatible raasta hi chalega.
    """
    from agents import set_tracing_disabled

    set_tracing_disabled(True)
    role = ROLE_OF_KEY.get(model_key, "llm")
    env_name = ENV_OF_ROLE.get(role, "LLM_MODEL")
    qualified = os.environ.get(env_name) or os.environ["LLM_MODEL"]

    chosen = backend or os.environ.get("LLM_BACKEND", "").strip()
    if chosen:
        from llm_backends import get_chat
        from llm_backends.agents_adapter import BackendModel
        return BackendModel(get_chat(role, backend=chosen))

    from openai import AsyncOpenAI
    from agents import OpenAIChatCompletionsModel
    client = AsyncOpenAI(
        api_key=os.environ[os.environ["LLM_API_KEY_ENV"]],
        base_url=os.environ["LLM_BASE_URL"],
        default_headers=json.loads(os.environ.get("LLM_HEADERS_JSON", "{}")))
    return OpenAIChatCompletionsModel(model=qualified.split("/", 1)[-1],
                                      openai_client=client)


def extract_json(text: str) -> dict:
    """Parse a JSON object out of an LLM reply that may be wrapped in a markdown
    fence (```json …``` with or without the language tag) or have trailing prose.
    Bare JSON parses unchanged, so behavior is backward-compatible."""
    raw = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", raw, re.S)
    if fence:
        raw = fence.group(1).strip()
    if not raw.startswith("{"):
        i, j = raw.find("{"), raw.rfind("}")
        if i >= 0 and j > i:
            raw = raw[i:j + 1]
    return json.loads(raw)


def agent_config(role: str) -> dict:
    """Return one configurable agent definition from config.json."""
    return CFG["agents"][role]


def render_agent_prompt(role: str, **values) -> str:
    """Render a configured prompt with runtime values; missing values are errors."""
    cfg = agent_config(role)
    prompt = cfg["instructions"]
    if cfg.get("prompt_file"):
        prompt = (ROOT / cfg["prompt_file"]).read_text()
    # Replace only declared runtime placeholders. This preserves JSON examples
    # such as {"picks": [...]} inside the configurable prompt text.
    for key, value in values.items():
        prompt = prompt.replace("{" + key + "}", str(value))
    return prompt


# ---------------------------------------------------------------------------
# Ledger — append-only source of truth (same column format as career-ops ledger)
# ---------------------------------------------------------------------------
ROW_RE = re.compile(r"^\| 20\d\d-\d\d-\d\d \|")
HANDLE_RE = re.compile(r"in/([a-z0-9-]+)")


class Ledger:
    def __init__(self, path: str):
        self.path = ledger_path() if path == CFG["paths"]["ledger"] else ROOT / path
        if not self.path.exists():
            self.path.write_text(
                "# Outreach ledger — STAGED rows await manual send; verify afterwards.\n\n"
                "| Date | Company | Role | URL | Person | Note | Status | Check |\n"
                "|------|---------|------|-----|--------|------|--------|-------|\n")

    def append(self, company: str, role: str, url: str, person: str, note: str,
               status: str, check: str = "⬜") -> None:
        # The ledger is a Markdown pipe table — a raw "|" inside a cell splits the
        # row and silently corrupts parsing, so every cell is sanitized first.
        clean = lambda s: str(s).replace("|", "·")
        row = f"| {date.today().isoformat()} | {clean(company)} | {clean(role)} | {clean(url)} | {clean(person)} | {clean(note)} | {clean(status)} | {clean(check)} |"
        lines = self.path.read_text().splitlines()
        at = max((i for i, l in enumerate(lines) if ROW_RE.match(l)), default=-1)
        lines.insert(at + 1, row)
        self.path.write_text("\n".join(lines) + "\n")

    def handles(self) -> set[str]:
        return set(HANDLE_RE.findall(self.path.read_text()))

    def _rows(self) -> list[dict]:
        rows = []
        for line in self.path.read_text().splitlines():
            if not line.startswith("| 20"):
                continue
            c = [x.strip() for x in line.split("|")]
            if len(c) < 9:
                continue
            rows.append({"date": c[1], "company": c[2], "role": c[3],
                         "url": c[4], "person": c[5], "note": c[6],
                         "status": c[7], "check": c[8]})
        return rows

    def active_handles(self) -> set[str]:
        """Handles with unsent staged work that can be prepared/reused."""
        return {m.group(1).lower() for r in self._rows()
                if " STAGED " in f" {r['status']} "
                for m in [HANDLE_RE.search(r["url"])] if m}

    def sent_handles(self) -> set[str]:
        return {m.group(1).lower() for r in self._rows()
                if " SENT " in f" {r['status']} "
                for m in [HANDLE_RE.search(r["url"])] if m}

    def recent_sent_handles(self, days: int = 90) -> set[str]:
        """Person-level sent gate; staged-but-unsent rows do not block retries."""
        from datetime import timedelta
        cutoff = date.today() - timedelta(days=days)
        out = set()
        for r in self._rows():
            if " SENT " not in f" {r['status']} ":
                continue
            try:
                if date.fromisoformat(r["date"]) < cutoff:
                    continue
            except ValueError:
                continue
            m = HANDLE_RE.search(r["url"])
            if m:
                out.add(m.group(1).lower())
        return out

    def staged(self) -> list[dict]:
        return [{k: r[k] for k in ("company", "role", "url", "person", "note", "status")}
                for r in self._rows() if " STAGED " in f" {r['status']} "]

    def mark_sent(self, person: str) -> None:
        lines = self.path.read_text().splitlines()
        hit = False
        for i, line in enumerate(lines):
            if line.startswith("| 20") and " STAGED " in line and person.split("(")[0].strip() in line:
                lines[i] = re.sub(r" STAGED [^|]*\|", " SENT — verified |", line, count=1)
                hit = True
        if hit:
            self.path.write_text("\n".join(lines) + "\n")

    def update_staged_note(self, handle: str, note: str) -> bool:
        """Replace only the note payload for one unsent staged row."""
        lines = self.path.read_text().splitlines()
        token = f"/in/{handle}/"
        for i, line in enumerate(lines):
            if token not in line or " STAGED " not in f" {line} ":
                continue
            cols = line.split("|")
            if len(cols) < 9:
                continue
            label = "Consideration" if "Consideration" in cols[6] else "Referral"
            ptype = "recruiter" if label == "Consideration" else "engineer"
            cols[6] = (f" {label} — {ptype} connect note drafted ({len(note)} chars): "
                       f'"{note}" ')
            lines[i] = "|".join(cols)
            self.path.write_text("\n".join(lines) + "\n")
            return True
        return False


# ---------------------------------------------------------------------------
# State: seen job ids + seen people handles
# ---------------------------------------------------------------------------
class State:
    def __init__(self, state_dir: str):
        self.dir = globals()["state_dir"]() if state_dir == CFG["paths"]["state_dir"] else ROOT / state_dir
        (self.dir / "incidents").mkdir(parents=True, exist_ok=True)
        self.seen_reqs = self.dir / "seen-reqs.txt"
        self.seen_handles = self.dir / "seen-handles.txt"

    def _read(self, p: Path) -> set:
        return {l.strip() for l in p.read_text().splitlines() if l.strip()} if p.exists() else set()

    def ids(self) -> set:
        return self._read(self.seen_reqs)

    def handles(self) -> set:
        return self._read(self.seen_handles)

    def mark(self, path: Path, values: list[str]) -> None:
        with open(path, "a") as f:
            f.write("\n".join(sorted(set(values))) + "\n")

    def incident(self, stage: str, detail: dict) -> Path:
        p = self.dir / "incidents" / f"{date.today().isoformat()}-{stage}.json"
        p.write_text(json.dumps({"stage": stage, **detail}, indent=1, default=str))
        return p


class RunLog:
    """Append-only per-run log at state/runs/<run_id>.log — tail-able by any caller
    (works for MCP clients that don't render progress notifications)."""

    def __init__(self, state_dir: str, run_id: str):
        d = (globals()["state_dir"]() if state_dir == CFG["paths"]["state_dir"] else ROOT / state_dir) / "runs"
        d.mkdir(parents=True, exist_ok=True)
        self.path = d / f"{run_id}.log"

    def append(self, msg: str) -> None:
        with open(self.path, "a") as f:
            f.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")


def git_commit(message: str) -> bool:
    if not CFG["git"].get("autocommit"):
        return False
    try:
        subprocess.run(["git", "add", "-A"], cwd=ROOT, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", message], cwd=ROOT, check=True, capture_output=True)
        return True
    except subprocess.CalledProcessError:
        return False


def parse_job_url(url: str) -> str:
    """Extract the numeric LinkedIn job id from any job URL form."""
    m = re.search(r"(\d{8,})", url)
    if not m:
        raise ValueError(f"no job id in URL: {url}")
    return m.group(1)


_GREENHOUSE_RE = re.compile(
    r"(?:job-)?boards\.greenhouse\.io/([A-Za-z0-9_-]+)/jobs/(?:view/)?(\d+)")


def greenhouse_job(url: str) -> tuple[str, str] | None:
    """(board, job_id) when the URL is a Greenhouse job-board link, else None."""
    m = _GREENHOUSE_RE.search(url or "")
    return (m.group(1), m.group(2)) if m else None


_ZOHO_RE = re.compile(
    r"([A-Za-z0-9_-]+)\.zohorecruit\.(?:in|com|eu|com\.au|co\.nz|com\.br|ca)/jobs/Careers/(\d+)")

def zoho_job(url: str) -> tuple[str, str] | None:
    """(portal, job_id) when the URL is a Zoho Recruit careers link, else None."""
    m = _ZOHO_RE.search(url or "")
    return (m.group(1), m.group(2)) if m else None


_CLANX_RE = re.compile(r"jobs\.clanx\.ai/(?:[a-z]{2}/)?o/([A-Za-z0-9_-]+)")

def clanx_job(url: str) -> str | None:
    """The ClanX posting slug when the URL is a jobs.clanx.ai link, else None.

    ClanX pages are Recruitee-backed and carry a JSON-LD JobPosting, so they are
    fetched over plain HTTP like Greenhouse/Zoho (scrape.fetch_job_clanx).
    """
    m = _CLANX_RE.search(url or "")
    return m.group(1) if m else None


_RECRUITER_RE = re.compile(
    r"recruit|talent|staffing|human resources|\bhr\b|\bta\b|sourcer|people partner")


def person_type(headline: str) -> str:
    """'recruiter' when the headline reads like TA/HR, else 'engineer'.

    Drives the note variant: engineers get a referral ask, recruiters a
    consideration ask (learnings: linkedin-outreach-workflow.md).
    """
    return "recruiter" if _RECRUITER_RE.search((headline or "").lower()) else "engineer"
