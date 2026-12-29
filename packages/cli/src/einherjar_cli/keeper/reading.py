"""One session as a page to read: what was said, and which tools were used."""

from __future__ import annotations

import html
import json
import os
import time
from pathlib import Path

from einherjar_cli.state.paths import config_dir

_KEEP_DAYS = 14
_STYLE = (
    "body{font:15px/1.5 system-ui,sans-serif;max-width:54rem;margin:2rem auto;padding:0 1rem;"
    "background:Canvas;color:CanvasText;color-scheme:light dark}"
    "section{margin:1rem 0;padding:.6rem 1rem;border-left:3px solid #888}"
    ".user{border-color:#629cfa}.tool{opacity:.7;font-size:13px;padding:.1rem 1rem}"
    "pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;margin:0}h2{font-size:13px;"
    "margin:0;opacity:.7}"
)


class NoTranscript(RuntimeError):
    """Claude Code has no transcript of this session."""


def _transcript(ref: str) -> Path:
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    # The folder is named after where the session last ran, so every folder is looked at.
    found = sorted(home.glob(f"projects/*/{ref}.jsonl"), key=lambda path: path.stat().st_mtime)
    if not found:
        raise NoTranscript(f"Claude Code has no transcript of {ref}")
    return found[-1]


def _parts(line: str) -> list[tuple[str, str]]:
    try:
        row = json.loads(line)
    except ValueError:
        return []  # The last line of a session that is being written.
    who = row.get("type")
    if who not in ("user", "assistant") or row.get("isSidechain") or row.get("isMeta"):
        return []
    content = (row.get("message") or {}).get("content")
    if isinstance(content, str):
        return [(who, content)]
    parts = []
    for block in content or []:
        if block.get("type") == "text":
            parts.append((who, block["text"]))
        elif block.get("type") == "tool_use":
            given = json.dumps(block.get("input"), ensure_ascii=False)
            parts.append(("tool", f"{block['name']} {given[:300]}"))
    return parts


def write_page(ref: str, title: str) -> Path:
    """Write the session as a page and return its path. Pages are deleted after two weeks."""
    folder = config_dir() / "reading"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.html"):
        if time.time() - old.stat().st_mtime > _KEEP_DAYS * 86400:
            old.unlink(missing_ok=True)
    heads = {"user": "Task or message", "assistant": "Worker"}
    body = []
    with _transcript(ref).open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            for who, text in _parts(line):
                head = f"<h2>{heads[who]}</h2>" if who in heads else ""
                body.append(
                    f'<section class="{who}">{head}<pre>{html.escape(text)}</pre></section>'
                )
    name = html.escape(title or ref)
    page = folder / f"{ref}.html"
    page.write_text(
        f"<!DOCTYPE html><html lang=en><meta charset=utf-8><title>{name}</title>"
        f"<style>{_STYLE}</style><h1>{name}</h1>{''.join(body)}</html>",
        encoding="utf-8",
    )
    return page
