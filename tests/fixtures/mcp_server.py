"""A deterministic, local stdio server for integration tests"""
from __future__ import annotations

import json
import os
import sys
import time


TOOLS = [
    {"name": name, "description": name + " test tool", "inputSchema": {
        "type": "object", "properties": {"value": {"type": "integer"}},
        "required": ["value"], "additionalProperties": False,
    }}
    for name in ("increment", "fail", "slow", "crash")
]


def main() -> None:
    count = 0
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message.get("method")
        if method == "initialize":
            result = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}}, "serverInfo": {"name": "relay-test", "version": "1"},
            }
        elif method == "tools/list":
            if message.get("params", {}).get("cursor") == "second":
                result = {"tools": TOOLS[2:]}
            else:
                result = {"tools": TOOLS[:2], "nextCursor": "second"}
        elif method == "tools/call":
            name = message["params"]["name"]
            if name == "crash":
                return
            call_log = os.environ.get("RELAY_TEST_MCP_CALL_LOG")
            if call_log:
                with open(call_log, "a", encoding="utf-8") as output:
                    output.write(name + "\n")
            if name == "slow":
                time.sleep(3)
            print(json.dumps({"jsonrpc": "2.0", "id": "roots", "method": "roots/list"}), flush=True)
            root_line = sys.stdin.readline()
            if not root_line:
                return
            root_response = json.loads(root_line)
            if root_response.get("id") != "roots" or "result" not in root_response:
                return
            count += 1
            content = {"count": count, "value": message["params"]["arguments"]["value"],
                       "cwd": os.getcwd(), "pid": os.getpid(), "roots": root_response["result"]["roots"]}
            result = {"content": [{"type": "text", "text": json.dumps(content)}],
                      "structuredContent": content, "isError": name == "fail"}
        elif method == "ping":
            result = {}
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"],
                              "error": {"code": -32601, "message": "Unknown method"}}), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)


if __name__ == "__main__":
    main()
