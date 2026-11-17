"""Parser-Doctor: self-heals broken LinkedIn parsers.

Flow: contract failure on non-empty input -> capture fixture (done in parsers.run)
-> doctor agent writes the NEXT version of the parser -> sandboxed test against
the fixture -> promote (write parsers/{name}_vN.py + flip active.json + commit).

Sandbox: generated code runs with only `re` and `json` available (no builtins,
no network, no file access). It parses text; nothing else.
"""
import asyncio
import json
import re
from pathlib import Path

from core import CFG

DIR = Path(__file__).resolve().parent
PARSERS = DIR / "parsers"


def _next_version(name: str) -> str:
    versions = [int(m.group(1)) for f in PARSERS.glob(f"{name}_v*.py")
                if (m := re.match(rf"{name}_v(\d+)\.py", f.name))]
    return f"{name}_v{max(versions, default=1) + 1}"


def run_sandboxed(code: str, inp):
    """Exec generated parser code with only re/json; call parse(input)."""
    ns: dict = {"re": re, "json": json, "__builtins__": {}}
    exec(code, ns)  # noqa: S102 — sandboxed: no builtins, no io, no net
    return ns["parse"](inp)


def run_sync(coro, timeout_s: float = 90.0):
    """Run a coroutine from sync code with a hard deadline (thread + join timeout)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(asyncio.wait_for(coro, timeout_s))
    box = {}

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        box["out"] = loop.run_until_complete(asyncio.wait_for(coro, timeout_s))
    import threading
    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout_s + 5)
    if "out" not in box:
        raise TimeoutError(f"heal attempt exceeded {timeout_s}s")
    return box["out"]


SCHEMAS = {
    "jobs": "list[{id: '10-digit string', title: str, company: str, location: str, posted: 'YYYY-MM-DD'}] "
            "(input: list[str] of HTML pages; empty strings are normal — skip them)",
    "jd": "{title: str, company: str, location: str, posted: str, description: str} "
          "(input: {title: document.title like 'Job | Company | LinkedIn', body: page text slice, "
          "desc: about-section text, closed: bool})",
    "people": "list[{name: str, headline: str, degree: '1st'|'2nd'|'3rd+', url: str}] "
              "(input: {cards: [{url, text}], company: str}; card text is '|'-separated "
              "segments: name, degree marker, headline, location, ...)",
}

def _heal_fail_count(name: str) -> int:
    from core import State
    p = State(CFG["paths"]["state_dir"]).dir / "heal-fails.json"
    try:
        return json.loads(p.read_text()).get(name, 0)
    except Exception:
        return 0


def _record_heal_fail(name: str) -> int:
    from core import State
    p = State(CFG["paths"]["state_dir"]).dir / "heal-fails.json"
    try:
        d = json.loads(p.read_text())
    except Exception:
        d = {}
    d[name] = d.get(name, 0) + 1
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, indent=1))
    return d[name]


def heal(name: str, inp, contract_error: str, attempts: int | None = None, deadline_s: float | None = None):
    """Generate, test, promote the next parser version. Returns (output, version, error).

    Escalation policy: after 3 cumulative failures for a parser, stop auto-healing —
    raise 'human needed' (incident + fixture already recorded by parsers.run).
    """
    from core import CFG as _CFG
    attempts = attempts if attempts is not None else int(_CFG.get("doctor", {}).get("attempts", 2))
    deadline_s = deadline_s if deadline_s is not None else float(_CFG.get("doctor", {}).get("deadline_s", 150))
    fails = _heal_fail_count(name)
    if fails >= int(_CFG.get("doctor", {}).get("max_cumulative_failures", 3)):
        raise RuntimeError(
            f"parser {name}: {fails} self-heal failures already recorded — HUMAN NEEDED. "
            f"Fixture + incident are in state/; fix parsers/{name}_*.py manually.")
    from agents import Agent, Runner
    from core import CFG, agent_config, git_commit, make_llm, render_agent_prompt

    version = _next_version(name)
    active = json.loads((PARSERS / "active.json").read_text())
    current_file = PARSERS / f"{active[name]}.py"
    current_src = current_file.read_text()
    fixture = json.dumps({"input": inp}, indent=1, default=str)[:6000]

    doctor_cfg = agent_config("doctor")

    def _doctor():
        # fresh agent+client per attempt: clients bind to their event loop
        from agents import ModelSettings
        return Agent(
            name=doctor_cfg["name"],
            model=make_llm(doctor_cfg.get("model_key", "worker_model")),
            model_settings=ModelSettings(max_tokens=CFG["llm"].get("max_tokens")),
            instructions=doctor_cfg["instructions"])

    prompt = doctor_cfg["prompt_template"].format(
        parser_name=name, schema=SCHEMAS[name], version=current_file.stem,
        error=contract_error, current=current_src, fixture=fixture)

    last_err = "no attempts"
    for _ in range(attempts):
        try:
            res = run_sync(Runner.run(_doctor(), prompt, max_turns=doctor_cfg.get("max_turns", 4)), timeout_s=deadline_s)
        except (TimeoutError, Exception) as e:
            last_err = f"llm call failed: {str(e)[:120]}"
            continue
        raw = (res.final_output or "").strip()
        m = re.search(r"```(?:python)?\s*(.*?)```", raw, re.DOTALL)
        if not m:
            last_err = "doctor returned no code block"
            prompt += "\n\nYour previous reply had no ```python code block. Return ONLY the code block."
            continue
        code = m.group(1)
        try:
            out = run_sandboxed(code, inp)
        except Exception as e:
            last_err = f"sandbox exec failed: {e}"
            prompt += f"\n\nYour previous code failed: {last_err}. Fix it."
            continue
        from parsers import CONTRACTS
        err = CONTRACTS[name](out, inp)
        if err:
            last_err = f"contract failed: {err}"
            prompt += f"\n\nYour previous code ran but failed the output contract: {err}. Fix it."
            continue
        # promote
        (PARSERS / f"{version}.py").write_text(code + "\n")
        active = json.loads((PARSERS / "active.json").read_text())
        active[name] = version
        (PARSERS / "active.json").write_text(json.dumps(active, indent=1) + "\n")
        git_commit(f"self-heal: promote {version} ({contract_error[:60]})")
        return out, version, None
    fails_now = _record_heal_fail(name)
    return None, None, f"{last_err} (heal failure #{fails_now} for {name})"
