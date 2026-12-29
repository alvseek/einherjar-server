"""A stand-in for Munnin over stdio, with just what a wrap-up needs. Its calls go to a file."""

import json
import sys

TEXT = {"type": "string"}
TOOLS = {
    "read_procedure": {"name": TEXT},
    "create_episode": {"agent_id": TEXT, "title": TEXT, "body": TEXT},
}
WRAP_UP = (
    "Save this session: call mcp__munnin__create_episode once, with agent_id 'tester', a short "
    "title, and a body that says in one sentence what was done. Then reply with SAVED."
)


def respond(request):
    method = request["method"]
    if method == "initialize":
        return {
            "protocolVersion": request["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "munnin", "version": "test"},
        }
    if method == "tools/list":
        return {
            "tools": [
                {
                    "name": name,
                    "description": name.replace("_", " "),
                    "inputSchema": {"type": "object", "properties": fields},
                }
                for name, fields in TOOLS.items()
            ]
        }
    if method == "tools/call":
        call = request["params"]
        with open(sys.argv[1], "a", encoding="utf-8") as log:
            log.write(json.dumps(call) + "\n")
        text = WRAP_UP if call["name"] == "read_procedure" else '{"uuid": "e1"}'
        return {"content": [{"type": "text", "text": text}]}
    return {}


for line in sys.stdin:
    message = json.loads(line)
    if "id" in message and "method" in message:
        answer = {"jsonrpc": "2.0", "id": message["id"], "result": respond(message)}
        print(json.dumps(answer), flush=True)
