"""Versioned LinkedIn parsers. Each file: parse(input) -> output (pure function).

Contracts (minimum viable output) live in CONTRACTS below. When a parser fails
its contract on non-empty input, doctor.py captures the fixture and generates
the next version, tests it against the fixture, and promotes it. Next run uses
the promoted version automatically.

active.json maps parser name -> active version file (git-committed so changes
are reviewable/revertible).
"""
import importlib.util
import json
from pathlib import Path

DIR = Path(__file__).resolve().parent


def active_name(name: str) -> str:
    return json.loads((DIR / "active.json").read_text())[name]


def load(name: str):
    mod_name = active_name(name)
    spec = importlib.util.spec_from_file_location(f"parsers.{mod_name}", DIR / f"{mod_name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.parse


# ---- contracts: return error string or None -------------------------------
def contract_jobs(out, inp):
    htmls = [h for h in (inp if isinstance(inp, list) else []) if h]
    if not any(htmls):
        return None  # empty upstream input — not a parser problem
    if not out or len(out) < 5:
        return f"parsed {len(out or [])} jobs from non-empty HTML — expected >=5"
    bad = [j for j in out if not (j.get("id", "").isdigit() and j.get("title"))]
    if bad:
        return f"{len(bad)} jobs missing id/title"
    return None


def contract_jd(out, inp):
    if not inp.get("title") and not inp.get("body"):
        return None  # nothing captured upstream
    if not out.get("title") or not out.get("company"):
        return "jd parse missing title/company"
    return None


def contract_people(out, inp):
    cards = inp.get("cards", []) if isinstance(inp, dict) else []
    if not cards:
        return None  # empty upstream input — search returned nothing, not a parser fault
    # The parser no longer filters by company (cards rarely show the full legal
    # name), so any non-empty card set must yield candidates. Empty output here is
    # a genuine parse failure worth self-healing.
    if not out:
        return f"0 candidates parsed from {len(cards)} non-empty cards"
    bad = [c for c in out if not c.get("name") or not c.get("degree") or not c.get("url")]
    if bad:
        return f"{len(bad)} candidates missing name/degree/url"
    return None


def contract_clanx(out, inp):
    if not (inp or {}).get("html"):
        return None  # empty upstream input — not a parser problem
    for key in ("title", "company", "description"):
        if not (out or {}).get(key):
            return f"clanx parse missing {key}"
    return None


CONTRACTS = {"jobs": contract_jobs, "jd": contract_jd, "people": contract_people,
             "clanx": contract_clanx}


def run(name: str, inp):
    """Load active parser, run, enforce contract. Returns (output, heal_info|None).

    heal_info is set when a self-heal happened: {error, version, fixture}.
    """
    from core import State
    parse = load(name)
    out = parse(inp)
    err = CONTRACTS[name](out, inp)
    if err is None:
        return out, None

    # contract failed on non-empty input — capture fixture, heal
    state = State(CFG_paths()["state_dir"])
    fixture = state.dir / "fixtures" / f"{name}-{date_stamp()}.json"
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_text(json.dumps({"input": inp, "error": err}, indent=1, default=str))
    state.incident(f"parser-{name}", {"error": err, "fixture": str(fixture)})

    import doctor
    new_out, new_ver, heal_err = doctor.heal(name, inp, err)
    if heal_err:
        raise RuntimeError(f"parser {name} failed contract ({err}) and self-heal failed: {heal_err}")
    return new_out, {"error": err, "promoted": new_ver, "fixture": str(fixture)}


def check_fixture(name: str) -> tuple[int, str]:
    """Run the active parser against its latest fixture. Returns (exit_code, report).

    Used by `cli check <name>` and the MCP `--check` bypass — the repair workflow.
    """
    from core import state_dir
    fixtures = sorted((state_dir() / "fixtures").glob(f"{name}-*.json"),
                      key=lambda p: p.stat().st_mtime, reverse=True)
    if not fixtures:
        return 2, f"no fixture for {name} — nothing to check"
    data = json.loads(fixtures[0].read_text())
    out = load(name)(data["input"])
    err = CONTRACTS[name](out, data["input"])
    report = (f"fixture: {fixtures[0].name}\n"
              f"output : {json.dumps(out)[:200]}\n"
              + ("PASS" if err is None else f"FAIL: {err}"))
    return (0 if err is None else 1), report


# avoid circular import helpers
def CFG_paths():
    from core import CFG
    return {"state_dir": CFG["paths"]["state_dir"]}


def date_stamp():
    import datetime
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
