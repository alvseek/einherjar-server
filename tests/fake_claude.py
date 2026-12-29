"""A stand-in for an open Claude Code. What it does is told by the message it gets."""

import json
import os
import shlex
import subprocess
import sys
import threading
import uuid

session = next(
    (sys.argv[i + 1] for i, a in enumerate(sys.argv) if a in ("--session-id", "--resume")), "none"
)
heard = []


def content(option):
    if option not in sys.argv:
        return None
    with open(sys.argv[sys.argv.index(option) + 1], "rb") as file:
        return file.read().decode()


# Read at the start, as Claude Code does.
files = {"system": content("--system-prompt-file"), "mcp": content("--mcp-config")}
decisions = {}
arrived = threading.Condition()
stopped = threading.Event()


def say(**message):
    sys.stdout.buffer.write(json.dumps(message).encode() + b"\n")
    sys.stdout.buffer.flush()


def finish(text, subtype="success"):
    say(
        type="result",
        subtype=subtype,
        is_error=subtype != "success",
        result=text,
        session_id=session,
    )


def use(tool, failed=False):
    key = uuid.uuid4().hex
    say(type="assistant", message={"content": [{"type": "tool_use", "id": key, "name": tool}]})
    say(
        type="user",
        message={"content": [{"type": "tool_result", "tool_use_id": key, "is_error": failed}]},
    )


def ask(request_id, offers=None, tool="Write", path="/elsewhere/a.txt", command=None, **why):
    why = why or {"decision_reason": "Path is outside allowed working directories"}
    say(
        type="control_request",
        request_id=request_id,
        request={
            "subtype": "can_use_tool",
            "tool_name": tool,
            "input": {"command": command} if command else {"file_path": path},
            "permission_suggestions": offers,
            **why,
        },
    )
    with arrived:
        arrived.wait_for(lambda: request_id in decisions or stopped.is_set())
    return decisions.get(request_id)


def turn(text):
    global session
    say(type="assistant", message={"content": [{"type": "text", "text": "..."}]})
    word, _, rest = text.partition(" ")
    if word == "/clear":
        session = str(uuid.uuid4())
        heard.clear()
        return finish("")
    heard.append(text)
    if word == "long":
        stopped.wait()
        return finish(None, "error_during_execution")
    if word == "ask":
        offer = {
            "type": "addDirectories",
            "directories": ["/elsewhere"],
            "destination": "localSettings",
        }
        decision = ask(uuid.uuid4().hex, [offer])
        if decision is None:
            return finish(None, "error_during_execution")
        return finish(json.dumps(decision))
    if word == "because":
        # because <tool> <path> <json: why>
        tool, path, why = rest.split(" ", 2)
        decision = ask(uuid.uuid4().hex, tool=tool, path=path, **json.loads(why))
        return finish(json.dumps(decision))
    if word == "use":
        for tool in rest.split():
            use(tool.removeprefix("!"), failed=tool.startswith("!"))
        return finish("used")
    if word == "wrap":
        # wrap <json: the shell commands to ask for and run, the tools to use, the last words>
        wrap = json.loads(rest)
        for command in wrap.get("run", ()):
            rule = {"source": "flagSettings", "tool_name": "Bash"}
            decision = ask(uuid.uuid4().hex, tool="Bash", command=command, matched_ask_rule=rule)
            if decision is None:
                return finish(None, "error_during_execution")
            if decision["behavior"] == "allow":
                subprocess.run(shlex.split(command), stdin=subprocess.DEVNULL, capture_output=True)
        for tool in wrap.get("use", ()):
            use(tool)
        return finish(wrap["say"])
    if word == "env":
        return finish(os.environ.get(rest, "(not set)"))
    if word == "where":
        return finish(os.getcwd())
    if word == "args":
        return finish(json.dumps(sys.argv[1:]))
    if word == "files":
        return finish(json.dumps({**files, "mcp": json.loads(files["mcp"] or "null")}))
    if word == "heard":
        return finish(json.dumps(heard))
    if word == "fail":
        return finish("it failed", "error_max_turns")
    if word == "die":
        sys.stderr.write("the fake died\n")
        sys.stderr.flush()
        os._exit(3)
    if word == "later":
        finish("first")
        say(type="assistant", message={"content": []})
        return finish("second")
    return finish(text.upper())


queue = []


def work():
    while True:
        with arrived:
            arrived.wait_for(lambda: queue)
            text = queue.pop(0)
        if text is None:
            return
        stopped.clear()
        turn(text)


worker = threading.Thread(target=work)
worker.start()
for line in sys.stdin.buffer:
    message = json.loads(line)
    with arrived:
        if message["type"] == "user":
            queue.append(message["message"]["content"])
        elif message["type"] == "control_response":
            response = message["response"]
            decisions[response["request_id"]] = response.get("response")
        elif message["request"]["subtype"] == "interrupt":
            stopped.set()
        arrived.notify_all()
with arrived:
    queue.append(None)
    arrived.notify_all()
