"""A stand-in for an open Claude Code. What it does is told by the message it gets."""

import json
import os
import shlex
import subprocess
import sys
import threading
import time
import uuid
from datetime import UTC, datetime

if "json" in sys.argv:
    # One question and one answer, as for the look at a script. The text itself says what comes.
    asked = sys.stdin.buffer.read().decode()
    if "BROKEN" in asked:
        sys.exit("the fake is not signed in")
    if "SLOW" in asked:
        time.sleep(20)
    text = "Well, maybe." if "UNSURE" in asked else "ALLOW: it only prints."
    if "rmtree" in asked:
        text = "ASK: tidy.py deletes ../neighbour"
    if log := os.environ.get("FAKE_LOOKS"):
        with open(log, "a", encoding="utf-8") as file:
            file.write(json.dumps([sys.argv[1:], asked]) + "\n")
    print(json.dumps({"result": text, "is_error": False}))
    sys.exit()

session = next(
    (sys.argv[i + 1] for i, a in enumerate(sys.argv) if a in ("--session-id", "--resume")), "none"
)
heard = []


def content(option):
    if option not in sys.argv:
        return None
    given = sys.argv[sys.argv.index(option) + 1]
    if given.startswith("{"):
        return given
    with open(given, "rb") as file:
        return file.read().decode()


# Read at the start, as Claude Code does.
files = {"system": content("--system-prompt-file"), "mcp": content("--mcp-config")}
decisions = {}
arrived = threading.Condition(threading.RLock())
stopped = threading.Event()
speaking = threading.Lock()
asking = []
#: Every question there was. A quick answer can take one out of `asking` before anybody looks.
asked = set()


def say(**message):
    with speaking:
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


def ask(
    request_id,
    offers=None,
    tool="Write",
    path="/elsewhere/a.txt",
    command=None,
    agent=None,
    given=None,
    **why,
):
    why = why or {"decision_reason": "Path is outside allowed working directories"}
    asking.append(request_id)
    asked.add(request_id)
    say(
        type="control_request",
        request_id=request_id,
        request={
            **({"agent_id": agent} if agent else {}),
            "subtype": "can_use_tool",
            "tool_name": tool,
            "input": given or ({"command": command} if command else {"file_path": path}),
            "permission_suggestions": offers,
            **why,
        },
    )
    with arrived:
        arrived.wait_for(lambda: request_id in decisions or request_id not in asking)
        if request_id in asking:
            asking.remove(request_id)
    return decisions.get(request_id)


hooks = {}


def call_hook(event, tool, given, **more):
    """What the keeper answers. None: it wants no such hook, or the question was taken back."""
    if event not in hooks:
        return None
    request_id = uuid.uuid4().hex
    told = {"hook_event_name": event, "tool_name": tool, "tool_input": given, "cwd": os.getcwd()}
    asking.append(request_id)
    request = {
        "subtype": "hook_callback",
        "callback_id": hooks[event][0]["hookCallbackIds"][0],
        "input": {**told, **more},
    }
    say(type="control_request", request_id=request_id, request=request)
    with arrived:
        arrived.wait_for(lambda: request_id in decisions or request_id not in asking)
        if request_id in asking:
            asking.remove(request_id)
    return decisions.get(request_id)


def attempt(command, is_refused, agent=None, reason="[Unwanted Actions]"):
    """One try of a command, as Claude Code goes about it: ran, or why not."""
    given = {"command": command, "description": uuid.uuid4().hex}  # Other words at each try.
    more = {"agent_id": agent} if agent else {}
    said = (call_hook("PreToolUse", "Bash", given, **more) or {}).get("hookSpecificOutput", {})
    if said.get("permissionDecision") == "deny":
        return said["permissionDecisionReason"]
    if said.get("permissionDecision") == "ask":
        offer = {"type": "addRules", "rules": [{"toolName": "Bash", "ruleContent": "x"}]}
        why = {"decision_reason_type": "hook", "decision_reason": said["permissionDecisionReason"]}
        answer = ask(uuid.uuid4().hex, [offer], tool="Bash", command=command, agent=agent, **why)
        if answer is None:
            return None
        if answer["behavior"] != "allow":
            return answer["message"]
        return f"ran, {len(answer.get('updatedPermissions') or ())} remembered"
    if said.get("permissionDecision") == "allow" or not is_refused:
        return "ran"
    if "PermissionDenied" not in hooks:
        return "refused"
    answer = call_hook("PermissionDenied", "Bash", given, reason=reason, **more)
    if answer is None:
        return None
    return "again" if answer.get("hookSpecificOutput", {}).get("retry") else "refused"


def ask_all(paths):
    """Ask for every path at once, as Claude does for several tools in one step."""
    answers = {}

    def one(path):
        answers[path] = ask(path, tool="Read", path=path)

    threads = [threading.Thread(target=one, args=(path,)) for path in paths]
    for path, thread in zip(paths, threads):
        asked.discard(path)
        thread.start()
        while path not in asked:
            time.sleep(0.001)
    for thread in threads:
        thread.join()
    return {path: answers[path] and answers[path]["behavior"] for path in paths}


def ask_behind(path):
    """A subagent in the background. When it is done, Claude goes on by itself."""
    decision = ask(path, tool="Read", path=path, agent="a1")
    if decision is not None:
        say(type="assistant", message={"content": []})
        finish(f"{path}: {decision['behavior']}")


def take_back(request_ids):
    """Cancel questions. Claude names each of them, also when it is interrupted."""
    with arrived:
        for request_id in request_ids:
            asking.remove(request_id)
            say(type="control_cancel_request", request_id=request_id)
        arrived.notify_all()


BACK = "bring_user_back"
#: What the keeper's own tool answered.
came_back = []


def use_voice(method, params):
    """One message to the tools that the keeper itself offers."""
    request_id = uuid.uuid4().hex
    message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    request = {"subtype": "mcp_message", "server_name": "voice", "message": message}
    say(type="control_request", request_id=request_id, request=request)
    with arrived:
        arrived.wait_for(lambda: request_id in decisions)
    return decisions[request_id]["mcp_response"]["result"]


def keep(kind, content):
    """Into the session's file, when a test has made the folder for it."""
    folder = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR", ""), "projects", "kept")
    if os.path.isdir(folder):
        now = datetime.now(UTC).isoformat()
        row = {"type": kind, "timestamp": now, "message": {"content": content}}
        with open(os.path.join(folder, f"{session}.jsonl"), "a", encoding="utf-8") as file:
            file.write(json.dumps(row) + "\n")


#: What to do for a text, as `learn` was told.
scripts = {}


def play(steps):
    """[["say", text], ["ask", command], ["tool", name], ["hang"], ["end", text],
    ["call", tool, input], ["asks to go", report, agent], ["cached", seconds]]"""
    say(type="system", subtype="status", status="requesting")
    for what, *more in steps:
        if what == "say":
            piece = {"type": "content_block_delta", "delta": {"type": "text_delta"}}
            say(type="stream_event", event=piece)
            say(type="assistant", message={"content": [{"type": "text", "text": more[0]}]})
            keep("assistant", [{"type": "text", "text": more[0]}])
        elif what == "asks to go":
            if len(more) > 1:  # A subagent does.
                name = f"mcp__voice__{BACK}"
                said = call_hook("PreToolUse", name, {"report": more[0]}, agent_id=more[1])
                said = (said or {}).get("hookSpecificOutput", {})
                if said.get("permissionDecision") == "deny":
                    came_back.append(said["permissionDecisionReason"])
                    continue
            given = {"name": BACK, "arguments": {"report": more[0]}}
            came_back.append(use_voice("tools/call", given))
        elif what == "cached":
            name = "ephemeral_1h_input_tokens" if more[0] == 3600 else "ephemeral_5m_input_tokens"
            say(type="assistant", message={"content": [], "usage": {"cache_creation": {name: 9}}})
        elif what == "ask":
            if ask(uuid.uuid4().hex, tool="Bash", command=more[0]) is None:
                return finish(None, "error_during_execution")
        elif what == "call":
            if ask(uuid.uuid4().hex, tool=more[0], given=more[1]) is None:
                return finish(None, "error_during_execution")
        elif what == "tool":
            block = {"type": "tool_use", "id": uuid.uuid4().hex, "name": more[0], "input": {}}
            say(type="assistant", message={"content": [block]})
        elif what == "hang":
            stopped.wait()
            return finish(None, "error_during_execution")
        elif what == "die":
            os._exit(3)
        elif what == "end":
            return finish(more[0], *more[1:])


def turn(text):
    global session
    heard_text = text
    keep("user", text)
    text = text.partition("\n\n[Only if they ask")[0]
    if text.startswith("[The user has left"):
        heard.append("note")
        return play(scripts.get("note", [["end", "They talked."]]))
    # Who speaks, and that it was spoken, are for the agent to read.
    if text.startswith("[The "):
        text = text.partition("\n")[2]
    text = text.removeprefix("[spoken] ")
    if text in scripts:
        heard.append(heard_text)
        return play(scripts[text])
    say(type="assistant", message={"content": [{"type": "text", "text": "..."}]})
    word, _, rest = text.partition(" ")
    if word == "/clear":
        session = str(uuid.uuid4())
        heard.clear()
        return finish("")
    heard.append(heard_text)
    if word == "learn":
        scripts.update(json.loads(rest))
        return finish("")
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
    if word in ("refuse", "run", "run-behind"):
        # refuse <json: the commands that are tried one after the other>: all are refused at first
        is_refused, agent = word == "refuse", "a1" if word == "run-behind" else None
        found = []
        for command in json.loads(rest):
            found.append(attempt(command, is_refused, agent))
            if found[-1] is None:
                return finish(None, "error_during_execution")
        return finish(json.dumps(found))
    if word == "several":
        # several <paths>: a question for each, all open at the same time
        answers = ask_all(rest.split())
        if None in answers.values():
            return finish(None, "error_during_execution")
        return finish(json.dumps(answers))
    if word == "behind":
        # behind <path> [more words]: the question comes from the background
        path, _, more = rest.partition(" ")
        asked.discard(path)
        threading.Thread(target=ask_behind, args=(path,)).start()
        while path not in asked:
            time.sleep(0.001)
        return turn(more) if more else finish("started")
    if word == "withdraw":
        # withdraw <paths>: asks for all, and takes the first question back by itself
        paths = rest.split()
        threading.Timer(0.3, take_back, args=(paths[:1],)).start()
        return finish(json.dumps(ask_all(paths)))
    if word == "because":
        # because <tool> <path> <json: why>
        tool, path, why = rest.split(" ", 2)
        decision = ask(uuid.uuid4().hex, tool=tool, path=path, **json.loads(why))
        return finish(json.dumps(decision))
    if word == "hang":
        # hang <json: the calls to begin, each with id, name, input, and "of" for a subagent's>
        for call in json.loads(rest):
            block = {"type": "tool_use", **{key: call[key] for key in ("id", "name", "input")}}
            say(type="assistant", message={"content": [block]}, parent_tool_use_id=call.get("of"))
        # A message that comes by the clock, and says nothing about the work.
        say(type="tool_progress", tool_use_id="1", elapsed_time_seconds=30)
        stopped.wait()
        return finish(None, "error_during_execution")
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
    if word == "tools":
        given = {"protocolVersion": "2025-06-18"}
        found = [use_voice("initialize", given), use_voice("tools/list", {}), came_back]
        return finish(json.dumps(found))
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
            text, key = queue.pop(0)
        if text is None:
            return
        if key:
            say(type="command_lifecycle", command_uuid=key, state="started")
        stopped.clear()
        turn(text)


worker = threading.Thread(target=work)
worker.start()
for line in sys.stdin.buffer:
    message = json.loads(line)
    with arrived:
        if message["type"] == "user":
            queue.append((message["message"]["content"], message.get("uuid")))
        elif message["type"] == "control_response":
            response = message["response"]
            decisions[response["request_id"]] = response.get("response")
        elif message["request"]["subtype"] == "initialize":
            hooks.update(message["request"]["hooks"])
            answer = {"subtype": "success", "request_id": message["request_id"], "response": {}}
            say(type="control_response", response=answer)
        elif message["request"]["subtype"] == "interrupt":
            take_back(list(asking))
            answer = {"subtype": "success", "request_id": message["request_id"]}
            say(type="control_response", response=answer)
            stopped.set()
        arrived.notify_all()
with arrived:
    queue.append((None, None))
    arrived.notify_all()
