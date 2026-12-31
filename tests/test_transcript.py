"""What was said in a session, from lines as Claude Code writes them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from einherjar_cli.keeper.reading import last_said, write_page
from einherjar_cli.keeper.service import PROJECT_PROMPT, WRAP_PROMPT
from einherjar_cli.keeper.talk import (
    BACK_HINT,
    CALLER_SPEAKS,
    NOTE_PROMPT,
    SPOKEN,
    USER_SPEAKS,
)
from einherjar_cli.keeper.transcript import Rows, Transcript, call_text


def row(kind: str, content: object, at: str = "", **more) -> str:
    return json.dumps({"type": kind, "timestamp": at, "message": {"content": content}, **more})


def text(words: str) -> list[dict]:
    return [{"type": "text", "text": words}]


def take(*lines: str) -> list[tuple]:
    rows = Rows()
    return [(each.who, each.text) for line in lines for each in rows.take(line)]


def test_who_said_it() -> None:
    assert take(
        row("user", "Build it."),
        row("assistant", text("I begin.")),
        row("user", f"{USER_SPEAKS}\n{SPOKEN}How far?\n\n{SPOKEN}Tell me.\n\n{BACK_HINT}"),
        row("assistant", text("Half.")),
        row("user", "And now?"),
        row("user", NOTE_PROMPT),
        row("assistant", text('{"text": "x"}')),
        row("user", f"{CALLER_SPEAKS}\nGo on."),
        row("user", f"{USER_SPEAKS}\nHi."),
        row("user", WRAP_PROMPT),
    ) == [
        ("other", "Build it."),
        ("agent", "I begin."),
        ("user", "How far?\n\nTell me."),
        ("agent", "Half."),
        ("user", "And now?"),
        ("other", "Go on."),
        ("user", "Hi."),
        ("other", WRAP_PROMPT),
    ]
    assert take(row("user", f"{USER_SPEAKS}\nHi."), row("user", PROJECT_PROMPT))[1][0] == "other"


def test_what_claude_code_puts_there_itself_was_not_said() -> None:
    command = "<command-name>/compact</command-name>\n<command-args>now</command-args>"
    assert take(
        "half a li",
        "[]",
        row("system", "x"),
        row("user", "<task-notification>\n<task-id>1</task-id>"),
        row("user", "Hidden", isMeta=True),
        row("user", "Summary", isCompactSummary=True),
        row("assistant", text("Of a subagent"), isSidechain=True),
        row("user", [{"type": "tool_result", "content": "secret"}]),
        row("assistant", [{"type": "thinking", "thinking": "hm"}]),
        row("user", text("[Request interrupted by user]")),
        row("user", "Look.<system-reminder>\nx</system-reminder>"),
        row("user", command),
        row("user", "<local-command-stdout>Compacted </local-command-stdout>"),
    ) == [("other", "Look."), ("other", "/compact now"), ("agent", "Compacted")]


def test_an_odd_row_is_left_out_and_the_next_one_is_read() -> None:
    odd = [
        row("user", "x", at=5),
        row("assistant", [{"type": "text"}]),
        row("assistant", [{"type": "text", "text": 7}]),
        row("assistant", [{"type": "tool_use"}]),
        row("user", 5),
        json.dumps({"type": "user", "message": "x"}),
        json.dumps({"subtype": "compact_boundary", "timestamp": 5}),
    ]
    first, last = (
        row("user", "One", "2026-12-31T04:00:01Z"),
        row("user", "Two", "2026-12-31T04:00:02Z"),
    )
    assert take(first, *odd, last) == [("other", "One"), ("other", "Two")]


def test_what_a_trim_writes_again_was_said_once() -> None:
    first = [
        row("user", "One", "2026-12-31T04:00:01Z"),
        row("assistant", text("Two"), "2026-12-31T04:00:02Z"),
    ]
    trim = json.dumps(
        {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-12-31T04:00:09Z"}
    )
    note = row("user", "[joro-context] An older part stood here.", "2026-12-31T04:00:08Z")
    new = row("assistant", text("Three"), "2026-12-31T04:00:10Z")
    said = [("other", "One"), ("agent", "Two"), ("agent", "Three")]
    assert take(*first, trim, first[0], note, first[1], new) == said
    # A session that begins with one has it only here.
    assert take(trim, *first) == said[:2]


@pytest.mark.parametrize(
    ("given", "shown"),
    [
        ({"command": "git push", "description": "x"}, "git push"),
        ({"file_path": "a.ts", "api_key": "abc"}, '{"file_path": "a.ts", "api_key": "[hidden]"}'),
        (
            {"env": {"Token": ["a", "b"], "n": 1}},
            '{"env": {"Token": ["[hidden]", "[hidden]"], "n": 1}}',
        ),
        ({"command": "API_TOKEN='a b' run"}, "API_TOKEN=[hidden] run"),
        (
            {"command": "curl -H 'Authorization: Bearer abc.def' x"},
            "curl -H 'Authorization: [hidden]' x",
        ),
        ({"command": "login --password hunter2 -v"}, "login --password [hidden] -v"),
        ({"command": "psql postgres://me:pw@host/db"}, "psql postgres://me:[hidden]@host/db"),
        ({"command": f"echo sk-{'a1' * 12}"}, "echo [hidden]"),
        ({"content": "export X=ghp_abcdefghijklmnopqrst"}, '{"content": "export X=[hidden]"}'),
        ({"command": "curl -u me:pw https://x"}, "curl -u me:[hidden] https://x"),
        ({"command": 'curl --user "me:p w" x'}, 'curl --user "me:[hidden]" x'),
        ({"command": "curl -sume:pw x"}, "curl -sume:[hidden] x"),
        ({"script": "curl -u 'me:pw' x"}, '{"script": "curl -u \'me:[hidden]\' x"}'),
        ({"command": "sshpass -p pw ssh me@x"}, "sshpass -p [hidden] ssh me@x"),
        ({"command": "mysql -u me -ppw db"}, "mysql -u me -p[hidden] db"),
        ({"command": "git push -u origin main:next"}, "git push -u origin main:next"),
        ({"command": "git log --oneline"}, "git log --oneline"),
        (None, "{}"),
    ],
)
def test_credentials_are_not_shown(given: object, shown: str) -> None:
    assert call_text(given) == shown


def test_a_long_call_is_short() -> None:
    assert call_text({"command": "x" * 2500}).endswith("x … and 500 characters more")


def test_a_growing_file_is_read_on(tmp_path: Path) -> None:
    folder = tmp_path / "projects" / "p"
    folder.mkdir(parents=True)
    session = Transcript("abc", tmp_path, number=7)
    assert session.new() == []
    file = folder / "abc.jsonl"
    whole, half = row("user", "Größer"), row("assistant", text("Two"))
    file.write_bytes(f"{whole}\n{half[:20]}".encode())
    assert [(each.number, each.text) for each in session.new()] == [(8, "Größer")]
    assert session.new() == []
    with file.open("a", encoding="utf-8") as more:
        more.write(half[20:])
    assert [(each.number, each.text) for each in session.new()] == [(9, "Two")]
    with file.open("a", encoding="utf-8") as more:
        more.write(f"\n{row('user', 'Three')}\n")
    assert [each.text for each in session.new()] == ["Three"]
    assert last_said(tmp_path, "abc") == "Two" and last_said(tmp_path, "none") == ""


def test_the_page_shows_markdown_and_nothing_that_acts(tmp_path: Path) -> None:
    folder = tmp_path / "projects" / "p"
    folder.mkdir(parents=True)
    words = (
        "**Bold** and <img src=x onerror=alert(1)>\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n"
        "```py\nprint('<b>')\n```\n\n![p](https://e.example/x.png) [l](javascript:alert(1))"
    )
    call = [{"type": "tool_use", "name": "Bash", "input": {"command": "echo <i> **x**"}}]
    lines = [row("user", "Do *it*"), row("assistant", text(words)), row("assistant", call)]
    (folder / "abc.jsonl").write_text("\n".join(lines), encoding="utf-8")
    page = write_page("abc", "A <title>", "Bash: rm **x**", tmp_path).read_text(encoding="utf-8")
    for part in ("<strong>Bold</strong>", "<td>1</td>", "print('&lt;b&gt;')", "Do <em>it</em>"):
        assert part in page
    assert "Bash echo &lt;i&gt; **x**" in page and "Bash: rm **x**" in page
    assert "<img" not in page and 'href="javascript' not in page and "A &lt;title&gt;" in page
