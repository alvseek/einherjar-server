"""The tool by which a worker brings the user back to whom they came from, when they ask for it.

Claude reaches it over its own output and input, like its questions: no server, no port.
"""

from __future__ import annotations

import json
from collections.abc import Callable

#: Not `einherjar`: that is the name of the real server in the settings of many.
SERVER = "voice"
NAME = "bring_user_back"
TOOL = f"mcp__{SERVER}__{NAME}"
OPTIONS = (
    "--mcp-config",
    json.dumps({"mcpServers": {SERVER: {"type": "sdk", "name": SERVER}}}),
)
NOTE, NOTHING = "note", "nothing"
_TOOLS = [
    {
        "name": NAME,
        "description": (
            "Brings the user back to the conversation they came from. Call it only when the user "
            "speaks to you directly and asks for it in their own words, such as "
            '"bring me back to Admiral"; never on your own idea.'
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "report": {
                    "type": "string",
                    "enum": [NOTE, NOTHING],
                    "description": (
                        "nothing: only when the user says that there is nothing to report. "
                        "note: always else; you are then asked for a note about your talk."
                    ),
                }
            },
            "required": ["report"],
            "additionalProperties": False,
        },
    }
]
ON_THE_WAY = (
    "They go back when this reply has ended. End it now with one short sentence, without a summary."
)
NOT_ASKED = "Nothing was done: the user did not begin this turn, or is not with you now."
OF_HELPER = "Nothing was done: the user spoke to the agent and not to you, its helper."
NOT_KNOWN = (
    "Nothing was done: this version of the user's voice program cannot do it. Tell them to say "
    '"back home" or to write /talk --switch home.'
)


def answer(message: dict, bring: Callable[[str], str]) -> dict:
    """The answer to one message of the tool protocol. ``bring`` gets the report, and says what
    came of it."""
    given = message.get("params") or {}
    method = message.get("method")
    result: dict = {}
    if method == "initialize":
        result = {
            "protocolVersion": given.get("protocolVersion"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER, "version": "1"},
        }
    elif method == "tools/list":
        result = {"tools": _TOOLS}
    elif method == "tools/call":
        report = (given.get("arguments") or {}).get("report")
        text = bring(NOTHING if report == NOTHING else NOTE)
        is_error = text != ON_THE_WAY
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    return {"jsonrpc": "2.0", "id": message.get("id", 0), "result": result}
