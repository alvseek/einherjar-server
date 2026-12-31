"""One open Claude Code: messages in, answers and questions out.

Claude runs with ``--input-format stream-json``, the way its own editor extension runs it, so it
stays open between messages, can be interrupted, and asks for permission instead of refusing.
Everything it says arrives on one reader thread and is handed to the listener in order.
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import threading
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from einherjar_cli.keeper import gate, way_home
from einherjar_cli.keeper.asking import whole_text
from einherjar_cli.keeper.job import Tree, start_options
from einherjar_cli.keeper.repository import SHELL_TOOLS

#: Options that keep Claude open and let it ask. The caller adds the session and its limits.
OPEN_OPTIONS = (
    "--print",
    "--input-format",
    "stream-json",
    "--output-format",
    "stream-json",
    "--verbose",
    "--permission-prompt-tool",
    "stdio",
    # What it does within a turn, and which words it has taken in.
    "--include-partial-messages",
    "--replay-user-messages",
)


#: Tools that name files. Every use of them asks, because in its ``auto`` mode Claude may decide by
#: itself to work outside its folder. The keeper lets the routine ones pass at once.
FILE_TOOLS = ("Read", "Edit", "Write", "NotebookEdit", "Glob", "Grep")

#: Reasons to ask that are a doubt about this one call: a look at it, or Claude Code's judgement.
_DOUBTS = ("hook", "classifier")
_COMMAND_SAYS = "<local-command-stdout>"

#: What a tool call is about, by the names that its input can give it.
_SUBJECTS = ("command", "file_path", "notebook_path", "url", "path")
#: The longest subject in the short name of a call.
_SHORT = 40


class ClaudeClosed(RuntimeError):
    """Claude is no longer there to take a message."""


@dataclass(frozen=True)
class Reply:
    """The end of one turn."""

    text: str
    session_ref: str
    is_error: bool = False
    was_interrupted: bool = False
    #: The model declined to answer.
    is_refusal: bool = False
    #: Tools that succeeded during the turn, in order.
    done: tuple[str, ...] = ()


@dataclass(frozen=True)
class Question:
    """Claude waits for permission to use a tool."""

    request_id: str
    tool: str
    input: dict
    reason: str
    #: What Claude offers to remember with a yes.
    offers: tuple[dict, ...] = ()
    #: Nothing but this program's own rule made Claude ask: the file is within its limits.
    is_routine: bool = False
    #: A subagent asks. In the background it can go on asking after Claude's own turn has ended.
    is_of_subagent: bool = False
    #: That subagent. Empty: Claude itself.
    agent: str = ""
    #: Claude Code has refused this already. A yes lets the worker try exactly this again, once.
    is_refused: bool = False
    #: The scripts that it would run. A yes is for them as they were then.
    seen: gate.Seen | None = field(default=None, repr=False)
    #: What a person names to answer this question and no other one.
    id: str = field(default_factory=lambda: secrets.token_hex(3))

    @property
    def folders(self) -> tuple[str, ...]:
        return tuple(
            folder
            for offer in self.offers
            if offer.get("type") == "addDirectories"
            for folder in offer.get("directories", ())
        )

    def describe(self) -> str:
        """What is asked, in one line for a person."""
        subject = next(
            (str(self.input[key]) for key in _SUBJECTS if self.input.get(key)),
            json.dumps(self.input, ensure_ascii=False),
        )
        return f"{self.tool}: {subject}"

    def whole(self) -> str:
        """Everything that a yes allows."""
        return whole_text(self.tool, self.input)


@dataclass(frozen=True)
class Call:
    """A tool call that has begun and has no result yet."""

    tool: str
    #: For a person, such as ``Read first.png``.
    name: str
    is_of_subagent: bool = False


class Listener(Protocol):
    def heard(self, unfinished: tuple[str, ...]) -> None:
        """Claude said something about its work. ``unfinished``: the tool calls that still run."""

    def busy(self) -> None: ...
    def taken(self, key: str) -> None:
        """The message that was sent with this key is in a turn now."""

    def said(self, text: str) -> None:
        """Claude itself said this, also between two tools."""

    def works(self, now: str, name: str | None = None, count: int | None = None) -> None:
        """``asked``, ``thinks``, ``writes``, ``wants``, ``tool`` or ``again``."""

    def answered(self, lifetime: int | None) -> None:
        """The last request has its answer. Seconds that the prompt cache lives, if known."""

    def wants_home(self, report: str) -> str:
        """It used the tool that brings the user back. Returns what the tool answers."""

    def replied(self, reply: Reply) -> None: ...
    def asked(self, question: Question) -> None: ...
    def withdrawn(self, request_id: str) -> None: ...
    def ended(self, detail: str) -> None: ...


class OpenClaude:
    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: Mapping[str, str],
        listener: Listener,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        tree: Callable[[subprocess.Popen], Tree] = Tree,
        through: gate.Gate | None = None,
    ) -> None:
        """Without ``through``, what Claude Code refuses stays refused and nobody is asked."""
        self._listener = listener
        self._gate = through
        self._interrupts: set[str] = set()
        self._writing = threading.Lock()
        self._errors: deque[str] = deque(maxlen=20)
        self._interrupted = False
        #: Claude's own turn runs. Its subagents in the background can work without one.
        self._in_turn = False
        self._calls: dict[str, Call] = {}
        self._done: list[str] = []
        #: The tool whose call is being written.
        self._wanted = ""
        self._process = popen(
            list(argv),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **start_options(),
        )
        self._tree = tree(self._process)
        self._stderr = threading.Thread(target=self._read_errors, daemon=True)
        self._stderr.start()
        if through is not None:
            with suppress(ClaudeClosed):  # Its end is told by itself.
                self._request({**gate.INITIALIZE, "sdkMcpServers": [way_home.SERVER]})
        threading.Thread(target=self._read, name="claude", daemon=True).start()

    # --- to Claude ----------------------------------------------------------------------

    def send(self, text: str, key: str | None = None) -> None:
        """``key``, a UUID, comes back in ``taken``."""
        self._in_turn = True
        message = {"type": "user", "message": {"role": "user", "content": text}}
        self._write({**message, "uuid": key} if key else message)

    def interrupt(self) -> None:
        self._interrupted = True
        self._interrupts.add(self._request({"subtype": "interrupt"}))

    def _request(self, request: dict) -> str:
        key = str(uuid.uuid4())
        self._write({"type": "control_request", "request_id": key, "request": request})
        return key

    def allow(self, question: Question) -> None:
        if question.is_refused:
            self._answer_refused(question, gate.Answer(is_yes=True, seen=question.seen))
            return
        if self._gate and self._gate.has_changed(question.tool, question.input, question.seen):
            self._decide(question.request_id, {"behavior": "deny", "message": gate.CHANGED})
            return
        # Claude offers to write some rules into the project's settings. A yes given here holds for
        # this open session only.
        remembered = [{**offer, "destination": "session"} for offer in question.offers]
        self._decide(
            question.request_id,
            {
                "behavior": "allow",
                "updatedInput": question.input,
                "updatedPermissions": remembered,
            },
        )

    def deny(self, question: Question, reason: str) -> None:
        if question.is_refused:
            self._answer_refused(question, gate.Answer(is_yes=False, reason=reason))
            return
        self._decide(question.request_id, {"behavior": "deny", "message": reason})

    def _answer_refused(self, question: Question, answer: gate.Answer) -> None:
        """Also a no is told at the second try, because only there it can carry its reason."""
        self._gate.keep(question.agent, question.tool, question.input, answer)
        self._decide(question.request_id, gate.TRY_AGAIN)

    def close(self, seconds: float = 10) -> None:
        """Let Claude end by itself, and end it when it does not."""
        with suppress(OSError, ValueError):
            self._process.stdin.close()
        try:
            self._process.wait(seconds)
        except subprocess.TimeoutExpired:
            self.kill()

    def kill(self) -> None:
        self._tree.end()
        with suppress(subprocess.TimeoutExpired):
            self._process.wait(5)

    def _decide(self, request_id: str, decision: dict) -> None:
        self._write(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": request_id,
                    "response": decision,
                },
            }
        )

    def _write(self, message: dict) -> None:
        line = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            with self._writing:
                self._process.stdin.write(line)
                self._process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise ClaudeClosed("Claude has ended") from exc

    # --- from Claude --------------------------------------------------------------------

    def _read_errors(self) -> None:
        for line in self._process.stderr:
            self._errors.append(line.decode("utf-8", errors="replace").rstrip())

    def _read(self) -> None:
        for line in self._process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                # A start that fails says so in plain text.
                self._errors.append(line.decode("utf-8", errors="replace").rstrip())
                continue
            if isinstance(message, dict):
                # When Claude closes before an answer, the reader still has to come to its end.
                with suppress(ClaudeClosed):
                    self._take(message)
        code = self._process.wait()
        self._stderr.join(2)
        detail = "\n".join(line for line in self._errors if line) or f"exit code {code}"
        self._listener.ended(detail)

    def _take(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "control_request":
            self._take_request(message)
        elif kind == "control_cancel_request":
            self._listener.withdrawn(message.get("request_id", ""))
        elif kind == "control_response":
            # Without a turn of its own there is no result either: only this says that it stopped.
            key = (message.get("response") or {}).get("request_id")
            is_ours = key in self._interrupts
            self._interrupts.discard(key)
            if is_ours and self._interrupted and not self._in_turn:
                self._interrupted = False
                self._listener.replied(Reply("", "", is_error=True, was_interrupted=True))
        elif kind == "assistant":
            is_of_subagent = message.get("parent_tool_use_id") is not None
            if not is_of_subagent:
                self._in_turn = True
                if usage := (message.get("message") or {}).get("usage"):
                    self._listener.answered(_cache_lifetime(usage))
            for block in _blocks(message):
                if block.get("type") == "text" and not is_of_subagent:
                    self._say(block.get("text", ""))
                if block.get("type") == "tool_use":
                    tool = block["name"]
                    name = _short_name(tool, block.get("input") or {})
                    self._calls[block["id"]] = Call(tool, name, is_of_subagent)
            self._tell_calls()
            self._listener.busy()
            if not is_of_subagent:
                self._tell_tools()
        elif kind == "user" and message.get("isReplay"):
            content = (message.get("message") or {}).get("content")
            # What a command of Claude Code answers, such as /compact.
            if isinstance(content, str) and content.startswith(_COMMAND_SAYS):
                self._say(
                    content.removeprefix(_COMMAND_SAYS).removesuffix("</local-command-stdout>")
                )
            self._listener.taken(message.get("uuid", ""))
        elif kind == "command_lifecycle":
            if message.get("state") == "started":
                self._listener.taken(message.get("command_uuid", ""))
        elif kind == "system":
            if message.get("subtype") == "status" and message.get("status") == "requesting":
                self._listener.works("asked")
            elif message.get("subtype") == "api_retry":
                self._listener.works("again", count=max(int(message.get("attempt") or 1), 1))
        elif kind == "stream_event":
            if message.get("parent_tool_use_id") is None:
                self._take_piece(message.get("event") or {})
        elif kind == "user":
            for block in _blocks(message):
                if block.get("type") == "tool_result":
                    call = self._calls.pop(block.get("tool_use_id"), None)
                    if call and not call.is_of_subagent and not block.get("is_error"):
                        self._done.append(call.tool)
            self._tell_calls()
            if message.get("parent_tool_use_id") is None:
                self._tell_tools()
        elif kind == "result":
            self._finish(message)

    def _say(self, text: str) -> None:
        if text.strip():
            self._listener.said(text.strip())

    def _take_piece(self, event: dict) -> None:
        """A piece of the answer, as it arrives."""
        piece = event.get("content_block") or event.get("delta") or {}
        kind = piece.get("type", "")
        if kind.startswith("thinking"):
            self._listener.works("thinks")
        elif kind.startswith("text"):
            self._listener.works("writes")
        elif kind == "tool_use":
            self._wanted = piece.get("name", "")
            self._listener.works("wants", self._wanted, len(self._own_calls()) + 1)
        elif kind == "input_json_delta" and self._wanted:
            self._listener.works("wants", self._wanted, len(self._own_calls()) + 1)

    def _own_calls(self) -> list[Call]:
        return [call for call in self._calls.values() if not call.is_of_subagent]

    def _tell_tools(self) -> None:
        if calls := self._own_calls():
            self._listener.works("tool", calls[-1].tool, len(calls))

    def _tell_calls(self) -> None:
        # Other kinds of messages do not count as work: some come by the clock while a tool hangs.
        self._listener.heard(tuple(call.name for call in self._calls.values()))

    def _finish(self, message: dict) -> None:
        text = message.get("result")
        is_error = bool(message.get("is_error")) or message.get("subtype") != "success"
        if text is None:
            errors = message.get("errors") or []
            text = "\n".join(map(str, errors))
        reply = Reply(
            text=text,
            session_ref=message.get("session_id", ""),
            is_error=is_error,
            was_interrupted=self._interrupted and is_error,
            is_refusal=message.get("stop_reason") == "refusal",
            done=tuple(self._done),
        )
        self._interrupted = self._in_turn = False
        self._calls.clear()
        self._done.clear()
        if self._gate is not None:
            self._gate.forget()
        self._tell_calls()
        self._listener.replied(reply)

    def _take_request(self, message: dict) -> None:
        request = message.get("request", {})
        request_id = message.get("request_id", "")
        if request.get("subtype") == "hook_callback" and self._gate is not None:
            self._take_hook(request_id, request)
            return
        if (
            request.get("subtype") == "mcp_message"
            and request.get("server_name") == way_home.SERVER
        ):
            answer = way_home.answer(request.get("message") or {}, self._listener.wants_home)
            self._decide(request_id, {"mcp_response": answer})
            return
        if request.get("subtype") != "can_use_tool":
            self._write(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "error",
                        "request_id": request_id,
                        "error": f"not supported: {request.get('subtype')}",
                    },
                }
            )
            return
        tool, given = request.get("tool_name", ""), request.get("input") or {}
        agent = request.get("agent_id") or ""
        kind = request.get("decision_reason_type")
        # Where somebody has doubts about one call, a yes is for that call only.
        offers = tuple(request.get("permission_suggestions") or ()) if kind not in _DOUBTS else ()
        if kind == "workingDir" and not offers:
            offers = ({"type": "addDirectories", "directories": [_folder_of(given)]},)
        self._listener.asked(
            Question(
                request_id=request_id,
                tool=tool,
                input=given,
                reason=request.get("decision_reason") or request.get("description") or "",
                offers=offers,
                is_routine=tool in FILE_TOOLS and _only_our_rule(request),
                is_of_subagent=bool(agent),
                agent=agent,
                seen=self._gate.seen(agent, tool, given) if self._gate else None,
            )
        )

    def _take_hook(self, request_id: str, request: dict) -> None:
        told = request.get("input") or {}
        tool, given = told.get("tool_name", ""), told.get("tool_input") or {}
        agent = told.get("agent_id") or ""
        if request.get("callback_id") == gate.REFUSED:
            why = gate.why_refused(told.get("reason", ""))
            question = Question(
                request_id=request_id,
                tool=tool,
                input=given,
                reason=why,
                is_of_subagent=bool(agent),
                agent=agent,
                is_refused=True,
                seen=self._gate.see(tool, given, told.get("cwd", "")),
            )
            self._listener.asked(question)
            return
        if agent and tool == way_home.TOOL:
            self._decide(request_id, gate.decision("deny", way_home.OF_HELPER))
            return
        answer = self._gate.take(agent, tool, given)
        if answer is not None or tool not in SHELL_TOOLS:
            self._decide(request_id, answer or {})
            return

        def look() -> None:
            # Claude Code goes on without an answer when it gets none, so there is always one.
            doubt = self._gate.doubt(agent, tool, given, told.get("cwd", ""))
            with suppress(ClaudeClosed):
                self._decide(request_id, gate.decision("ask", doubt) if doubt else {})

        threading.Thread(target=look, daemon=True).start()


def _cache_lifetime(usage: dict) -> int | None:
    """Told only by a request that wrote something into the cache."""
    written = usage.get("cache_creation") or {}
    if written.get("ephemeral_1h_input_tokens"):
        return 3600
    return 300 if written.get("ephemeral_5m_input_tokens") else None


def _short_name(tool: str, given: dict) -> str:
    """A call in a few words, and never more of its input than a question about it shows."""
    key = next((key for key in _SUBJECTS if given.get(key)), None)
    if key is None:
        return tool
    subject = " ".join(str(given[key]).split())
    if key not in ("command", "url"):
        subject = re.split(r"[\\/]", subject.rstrip("\\/"))[-1] or subject
    if len(subject) > _SHORT:
        subject = subject[: _SHORT - 1] + "…"
    return f"{tool} {subject}"


def _only_our_rule(request: dict) -> bool:
    """Whether Claude asks only because every file access has to.

    It names another cause when there is one: a path outside the allowed folders, a file that
    guards its own settings, or a rule of the project or the user.
    """
    sources = {
        request.get("decision_reason_rule_source"),
        (request.get("matched_ask_rule") or {}).get("source"),
    }
    is_ruled = request.get("decision_reason_type") in (None, "rule")
    return is_ruled and sources <= {None, "flagSettings"} and sources != {None}


def _folder_of(given: dict) -> str:
    """The folder to allow for a path: the repository it is in, else the folder that holds it."""
    named = given.get("file_path") or given.get("notebook_path") or given.get("path") or "."
    path = Path(named)
    folder = path if path.is_dir() else path.parent
    for parent in (folder, *folder.parents):
        if (parent / ".git").exists():
            return str(parent)
    return str(folder)


def _blocks(message: dict) -> list[dict]:
    content = (message.get("message") or {}).get("content")
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict)]
