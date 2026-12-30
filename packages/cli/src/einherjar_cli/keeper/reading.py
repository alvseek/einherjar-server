"""One session as a page to read: what was said, and which tools were used.

The newest stands at the bottom and the page opens there. Refreshed while one reads further up, it
stays at that place, because a session only grows at its end.
"""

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
#: Runs at the end of the page, before it is painted. The place is the first part on the screen and
#: how far it is from the top, which also holds when the window has another width. It is kept for
#: the tab, so a page that is opened anew begins at the newest.
_SCRIPT = """
history.scrollRestoration = 'manual'
const key = 'place ' + location.pathname
const parts = document.getElementsByTagName('section')
const kept = JSON.parse(sessionStorage.getItem(key))
if (kept && parts[kept.part]) scrollBy(0, parts[kept.part].getBoundingClientRect().top - kept.top)
else scrollTo(0, document.documentElement.scrollHeight)
addEventListener('pagehide', () => {
  const below = document.documentElement.scrollHeight - innerHeight - scrollY
  const part = [...parts].findIndex(each => each.getBoundingClientRect().bottom > 0)
  if (below < 5 || part < 0) return sessionStorage.removeItem(key)
  const top = parts[part].getBoundingClientRect().top
  sessionStorage.setItem(key, JSON.stringify({ part, top }))
})
"""


class NoTranscript(RuntimeError):
    """Claude Code has no transcript of this session."""


def _transcript(ref: str, home: Path | None = None) -> Path:
    home = home or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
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


def last_said(home: Path, ref: str) -> str:
    """The last thing the worker said in this session, or nothing."""
    said = ""
    try:
        with _transcript(ref, home).open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if '"assistant"' in line:
                    for who, text in _parts(line):
                        said = text.strip() or said if who == "assistant" else said
    except NoTranscript:
        return ""
    return said


def write_page(ref: str, title: str, question: str = "") -> Path:
    """Write the session as a page and return its path. Pages are deleted after two weeks.

    ``question`` is what the worker asks now; the session itself does not hold it.
    """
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
    if question:
        asked = f"<h2>Asks for permission</h2><pre>{html.escape(question)}</pre>"
        body.append(f'<section class="user">{asked}</section>')
    name = html.escape(title or ref)
    page = folder / f"{ref}.html"
    page.write_text(
        f"<!DOCTYPE html><html lang=en><meta charset=utf-8><title>{name}</title>"
        f"<style>{_STYLE}</style><h1>{name}</h1>{''.join(body)}"
        f"<script>{_SCRIPT}</script></html>",
        encoding="utf-8",
    )
    return page
