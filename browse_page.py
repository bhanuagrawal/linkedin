"""Drive the owner's Chrome through OpenCode Browse (the `browse` CLI + its extension).

Gives the pipeline the few Playwright `page` calls it uses (goto, evaluate,
wait_for_timeout, url, close), and runs scripts for the invite steps. Works the
same under any coding agent, because the code itself drives the browser.
"""
import json
import re
import subprocess
import time

_MARK = "@@result@@"


def _browse(*args: str, timeout: int = 90) -> str:
    proc = subprocess.run(["browse", *args], capture_output=True, text=True,
                          timeout=timeout, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip())[:300]
        raise RuntimeError(f"browse {args[0]} failed: {detail}")
    return proc.stdout


def tool(*command: str, timeout: int = 90, **args) -> dict:
    """Call a browse tool with JSON arguments and parse its JSON reply."""
    return json.loads(_browse(*command, "--json", json.dumps(args), timeout=timeout))


def tabs() -> list[dict]:
    return tool("tabs", "list")["tabs"]


def close_tab(tab: int) -> None:
    tool("tabs", "close", tab=tab)


def execute(body: str, tab: int | None = None) -> dict:
    """Run an async function body with Browse's Playwright-style `page`."""
    code = (f"const value = await (async () => {{\n{body}\n}})();\n"
            f"return '{_MARK}' + JSON.stringify(value === undefined ? null : value) + '{_MARK}';")
    args = {"code": code, "timeoutMs": 90000}
    if tab is not None:
        args["tab"] = tab
    out = _browse("execute", "--json", json.dumps(args), timeout=120)
    found = re.search(f"{_MARK}(.*?){_MARK}", out, re.S)
    if not found:
        raise RuntimeError(f"browse execute returned no result: {out.strip()[:300]}")
    return json.loads(found.group(1))


class BrowsePage:
    """One background tab, opened on the first goto."""

    def __init__(self):
        self.tab = None

    def goto(self, url: str, wait_until: str = "", timeout: int = 45000) -> None:
        args = {"url": url, "timeout": timeout}
        if self.tab is None:
            args["group"] = "job-outreach"
        else:
            args["tab"] = self.tab
        reply = tool("navigate", **args)
        self.tab = reply.get("tab", self.tab)

    def evaluate(self, expression: str, arg=None):
        args = {"tab": self.tab, "expression": expression, "timeout": 60000}
        if arg is not None:
            # browse calls a function with an argument as (element, arg).
            args["expression"] = f"(_el, a) => ({expression.strip()})(a)"
            args["arg"] = arg
        reply = tool("eval", **args)
        # The reply is the value itself; only an oversized one comes back wrapped.
        if isinstance(reply, dict) and reply.get("truncated") and reply.get("value") is None:
            raise RuntimeError(f"browse eval result truncated: {reply['truncated']}")
        return reply

    def wait_for_timeout(self, ms: int) -> None:
        time.sleep(ms / 1000)

    @property
    def url(self) -> str:
        return self.evaluate("() => location.href") if self.tab is not None else ""

    def close(self) -> None:
        if self.tab is not None:
            close_tab(self.tab)
            self.tab = None
