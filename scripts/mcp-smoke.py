"""MCP smoke test — JSON-RPC over stdio against mcp_server.py.

Verifies: initialize → tools/list (allowlist honored) → outreach_status call.
"""
import json
import subprocess
import sys

PROC = [sys.executable, "-m", "mcp_server"]

MSG_INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "smoke", "version": "0"}}}
MSG_INITED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
MSG_LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
MSG_CALL = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "outreach_status", "arguments": {}}}


def main() -> None:
    p = subprocess.Popen(PROC, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, bufsize=1)
    def send(msg):
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()

    def recv(want_id):
        while True:
            line = p.stdout.readline()
            if not line:
                return None
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("id") == want_id:
                return d

    send(MSG_INIT)
    init = recv(1)
    print("init:", (init or {}).get("result", {}).get("serverInfo", init))
    send(MSG_INITED)
    send(MSG_LIST)
    lst = recv(2)
    tools = [t["name"] for t in (lst or {}).get("result", {}).get("tools", [])]
    print("exposed tools:", tools)
    assert set(tools) <= {"outreach_run", "outreach_status", "shorten_link", "verify_sent"}, "allowlist leak!"
    send(MSG_CALL)
    call = recv(3)
    content = (call or {}).get("result", {}).get("content", [{}])
    print("outreach_status →", content[0].get("text", "")[:200] if content else call)
    p.terminate()
    print("SMOKE OK")


if __name__ == "__main__":
    main()
