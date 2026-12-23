"""Fit assessment — is this posting actually an Android/mobile/Kotlin role?

The old gate was a keyword match on the TITLE only (evals.fit_title), so a generic
title like "Software Engineer 2" got dropped even when the description was clearly
Android. This module decides fit intelligently from the FULL description, layered
per the house principle (LLM proposes, code validates):

  1. deterministic hard-reject on the title (cheap, no LLM): intern/fresher/BPO…
  2. LLM FitAssessor reads title + company + location + description and returns JSON
  3. code cross-check: the LLM may only say "fit" if a real stack signal
     (must_mention_any) appears in title+description — hallucination guard
  4. any LLM failure falls back to the old keyword filter, so a run never breaks
"""
import asyncio
import json

from core import CFG, agent_config, make_llm, render_agent_prompt
from evals import fit_title


def _agent():
    """Fresh agent (fresh LLM client) per call — never share a client across loops."""
    from agents import Agent, ModelSettings
    cfg = agent_config("fit")
    llm = make_llm(cfg.get("model_key", "worker_model"))
    return Agent(
        name=cfg["name"],
        model=llm,
        model_settings=ModelSettings(
            temperature=CFG["llm"].get("temperature", {}).get(cfg.get("temperature_key", "fit"), 0.0),
            max_tokens=CFG["llm"].get("max_tokens")),
        instructions=render_agent_prompt("fit"),
    )


def _hard_reject(title: str) -> str | None:
    t = (title or "").lower()
    for tok in CFG["fit"].get("hard_reject", []):
        if tok in t:
            return f"hard reject: {tok}"
    return None


def _stack_mentioned(title: str, description: str) -> bool:
    text = f"{title}\n{description}".lower()
    return any(tok in text for tok in CFG["fit"].get("must_mention_any", []))


def _parse(raw: str) -> dict | None:
    # The model often wraps the object in a ```json fence or adds prose around it.
    text = raw or ""
    try:
        data = json.loads(text[text.find("{"):text.rfind("}") + 1])
    except Exception:
        return None
    if not isinstance(data, dict) or "fit" not in data:
        return None
    return {
        "fit": bool(data.get("fit")),
        "score": int(data.get("score", 0) or 0),
        "family": str(data.get("family", "other")),
        "reason": str(data.get("reason", ""))[:160],
        "signals": [str(s)[:40] for s in (data.get("signals") or [])][:4],
    }


async def assess_async(title: str, description: str = "", company: str = "", location: str = "") -> dict:
    """LLM fit verdict with a deterministic guardrail. Never raises."""
    reject = _hard_reject(title)
    if reject:
        return {"fit": False, "source": "hard_reject", "score": 0, "family": "other",
                "reason": reject, "signals": []}

    prompt = (f"JOB TITLE: {title}\nCOMPANY: {company}\nLOCATION: {location}\n"
              f"DESCRIPTION:\n{(description or '(no description captured)')[:3500]}\n\n"
              'Return ONLY JSON: {"fit": bool, "score": 0-100, "family": "android|mobile|'
              'kotlin|ios|flutter|react_native|other", "reason": "<=25 words", '
              '"signals": ["<=4 short strings from the posting"]}')
    try:
        from agents import Runner
        res = await Runner.run(_agent(), prompt, max_turns=agent_config("fit").get("max_turns", 3))
        verdict = _parse(res.final_output or "")
    except Exception as e:
        verdict = None
        err = str(e)[:120]
    if verdict is None:
        drop = fit_title(title)
        return {"fit": not drop, "source": "fallback", "score": 0, "family": "other",
                "reason": drop or "keyword fallback: stack in title", "signals": []}

    verdict["source"] = "llm"
    if verdict["fit"] and not _stack_mentioned(title, description):
        # LLM said fit but nothing in the posting backs it up — override.
        verdict.update(fit=False, source="guardrail",
                       reason=f"no stack signal in title/description ({verdict['family']})")
    return verdict


def assess(title: str, description: str = "", company: str = "", location: str = "") -> dict:
    """Sync wrapper — safe from any caller (sync tool thread or a running loop)."""
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(lambda: asyncio.run(assess_async(title, description, company, location))).result()
