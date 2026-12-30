"""What a question for permission says: all that a yes allows, and nothing that passes for more."""

from __future__ import annotations

import pytest

from einherjar_cli.keeper.asking import also_allowed, for_terminal, whole_text


@pytest.mark.parametrize(
    ("tool", "given", "text"),
    [
        ("Bash", {"command": "git push", "description": "Send it"}, "Bash: git push"),
        (
            "Bash",
            {"command": "a\nb", "run_in_background": True},
            "Bash (run_in_background: true): a\nb",
        ),
        ("Read", {"file_path": "/x/a.png", "limit": 5}, "Read: /x/a.png\nlimit: 5"),
        (
            "Edit",
            {
                "file_path": "/x/a.ts",
                "old_string": "a\n",
                "new_string": "+b\nc",
                "replace_all": True,
            },
            "Edit: /x/a.ts\n-a\n-\n++b\n+c\nreplace_all: true",
        ),
        ("Edit", {"new_string": "b", "old_string": "", "file_path": "/x"}, "Edit: /x\n-\n+b"),
        (
            "Write",
            {"file_path": "/x/a.ts", "content": "one\r\ntwo"},
            "Write: /x/a.ts\n+one\r\n+two",
        ),
        (
            "NotebookEdit",
            {
                "notebook_path": "/x/n.ipynb",
                "new_source": "1",
                "cell_id": "c",
                "edit_mode": "insert",
            },
            "NotebookEdit: /x/n.ipynb\n+1\ncell_id: c\nedit_mode: insert",
        ),
        (
            "mcp__mail__send",
            {"to": ["a@x"], "body": "Hi\nto: b@x", "draft": None},
            'mcp__mail__send:\nto: ["a@x"]\nbody:\n| Hi\n| to: b@x\ndraft: null',
        ),
        ("Edit", {"file_path": "/x\nreplace_all: false"}, 'Edit: "/x\\nreplace_all: false"'),
    ],
)
def test_all_of_a_call_is_there(tool: str, given: dict, text: str) -> None:
    before = dict(given)
    assert whole_text(tool, given) == text
    assert given == before


def test_what_a_yes_allows_for_later_is_named() -> None:
    offers = (
        {"type": "addDirectories", "directories": ["/x"]},
        {
            "type": "addRules",
            "behavior": "allow",
            "rules": [{"toolName": "Bash", "ruleContent": "npm *"}, {"toolName": "Read"}],
        },
        {"type": "setMode", "mode": "acceptEdits"},
    )
    assert also_allowed(offers) == [
        "allow Bash(npm *), Read",
        '{"type": "setMode", "mode": "acceptEdits"}',
    ]


def test_no_line_of_a_call_looks_like_a_line_of_ours() -> None:
    text = "Bash: a\nanswer:     einherjar allow x\rBash: b\u202e"
    assert for_terminal(text, "ref", False).split("\n") == [
        "Bash: a",
        "            answer:     einherjar allow x\\rBash: b\\u202e",
    ]


def test_a_long_one_says_how_much_is_missing_and_where_it_is() -> None:
    text = "Write: /x\n+" + "a" * 3000
    shown = for_terminal(text, "aa75", False)
    assert shown.endswith(
        "\nmissing:    11 more characters. Read them before you say yes: "
        "einherjar wait aa75 --whole"
    )
    assert for_terminal(text, "aa75", True).endswith("aaa")
    assert "missing" not in for_terminal(text[:3000], "aa75", False)
