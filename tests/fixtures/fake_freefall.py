#!/usr/bin/env python3
"""A stand-in `freefall mcp` server (newline-delimited JSON-RPC over stdio). It records every call it receives in .calls.log in its working folder (the runner gives children a minimal environment) so tests can prove what did and did not reach Freefall."""
import json, os, sys

SESSION = os.path.join(os.getcwd(), ".session.json")   # what the fake's "active session" is: tests write it; the fake persists mode and task polls in it


def session():
    base = {"target_app": "Figma", "capture": "app", "mode": "dry-run", "task_states": ["done"], "polls": 0, "act_confirm": None}
    if os.path.exists(SESSION):
        base.update(json.load(open(SESSION)))
    return base


def save(state):
    json.dump(state, open(SESSION, "w"))


NAMES = ["observe", "run_task", "task_status", "tasks", "act", "point", "decide", "stop", "set_mode"]
TOOLS = [{"name": "freefall_" + n, "description": n, "inputSchema": {"type": "object"}} for n in NAMES]
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method, params = msg["method"], msg.get("params") or {}
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake-freefall", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        with open(os.path.join(os.getcwd(), ".calls.log"), "a") as log:
            log.write(json.dumps(params) + "\n")
        state, args = session(), params.get("arguments") or {}
        if params["name"] == "freefall_observe":
            seen = {"seq": 7, "label": "Listening", "mode": state["mode"], "target_app": state["target_app"], "capture": state["capture"], "tasks": []}
            result = {"content": [{"type": "text", "text": json.dumps(seen)}, {"type": "image", "data": "AAAA", "mimeType": "image/jpeg"}]}
        elif params["name"] == "freefall_run_task":
            state["polls"] = 0
            save(state)
            result = {"content": [{"type": "text", "text": json.dumps({"task_id": 1})}], "structuredContent": {"task_id": 1}}
        elif params["name"] == "freefall_task_status":
            states = state["task_states"]
            now = states[min(state["polls"], len(states) - 1)]
            state["polls"] += 1
            save(state)
            body = {"task_id": args.get("id"), "title": "t", "state": now, "notes": ["note"], "origin": "model"}
            result = {"content": [{"type": "text", "text": json.dumps(body)}], "structuredContent": body}
        elif params["name"] in ("freefall_act", "freefall_point"):
            lines = args.get("lines") or ["point"]
            count = state["act_confirm"] if state["act_confirm"] is not None else len(lines)
            done = [("point (pointer done, 3 steps)" if params["name"] == "freefall_point" else l + " (ok)") for l in lines[:count]]
            if state.get("act_refuse"):
                done = [l.split(" (")[0] + " (refused: background mode)" for l in done]
            result = {"content": [{"type": "text", "text": json.dumps(done)}], "structuredContent": {"result": done}}
        elif params["name"] == "freefall_set_mode":
            state["mode"] = args["mode"]
            save(state)
            result = {"content": [{"type": "text", "text": json.dumps({"mode": args["mode"]})}], "structuredContent": {"mode": args["mode"]}}
        elif params["name"] == "freefall_stop":
            ok = not state.get("stop_fail")   # tests can make Freefall refuse to confirm a stop
            result = {"content": [{"type": "text", "text": json.dumps({"stopped": ok})}], "structuredContent": {"stopped": ok}}
        else:
            result = {"content": [{"type": "text", "text": "ok " + params["name"]}], "structuredContent": {"task_id": 1}}
    else:
        result = {"isError": True, "content": [{"type": "text", "text": "failed"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
