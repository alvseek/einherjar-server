"""One session as a page to read: what was said, and which tools were used.

The newest stands at the bottom and the page opens there. Refreshed while one reads further up, it
stays at that place, because a session only grows at its end.
"""

from __future__ import annotations

import html
import time
from pathlib import Path

from markdown_it import MarkdownIt

from einherjar_cli.keeper.transcript import (
    AGENT,
    OTHER,
    TOOL,
    USER,
    Said,
    Transcript,
    file_of,
)
from einherjar_cli.state.paths import config_dir

_KEEP_DAYS = 14
_STYLE = (
    "body{font:15px/1.5 system-ui,sans-serif;max-width:54rem;margin:2rem auto;padding:0 1rem;"
    "background:Canvas;color:CanvasText;color-scheme:light dark}"
    "section{margin:1rem 0;padding:.6rem 1rem;border-left:3px solid #888}"
    ".user{border-color:#629cfa}.agent{border-color:#ab7df8}.asks{border-color:#d29922}"
    ".tool{opacity:.7;font-size:13px;padding:.1rem 1rem}"
    "pre,code{font-family:Cascadia Mono,Consolas,monospace;font-size:13px}"
    "pre{white-space:pre-wrap;overflow-wrap:anywhere;margin:.5rem 0}"
    "code{background:#8883;border-radius:4px;padding:.1em .3em}pre code{background:none;padding:0}"
    ".agent pre,.other pre,.user pre{background:#8882;border-radius:8px;padding:.6rem}"
    "table{border-collapse:collapse;display:block;overflow-x:auto}"
    "th,td{border-bottom:1px solid #8886;padding:.3rem .8rem .3rem 0;text-align:left;"
    "vertical-align:top}"
    "section>h2:first-child{font-size:13px;margin:0;opacity:.7}"
    "section :is(h1,h2,h3,h4){font-size:1.1em}"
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


#: Raw HTML in a text stays text, and a picture is not loaded from anywhere.
_MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
_MARKDOWN.disable("image")
_HEADS = {USER: "The user", OTHER: "Task or message", AGENT: "Worker"}


def last_said(home: Path, ref: str) -> str:
    """The last thing the worker said in this session, or nothing."""
    said = [each.text for each in Transcript(ref, home).new() if each.who == AGENT]
    return said[-1] if said else ""


def _section(said: Said) -> str:
    if said.who == TOOL:
        return (
            f'<section class="tool"><pre>{html.escape(f"{said.name} {said.text}")}</pre></section>'
        )
    body = _MARKDOWN.render(said.text)
    return f'<section class="{said.who}"><h2>{_HEADS[said.who]}</h2>{body}</section>'


def write_page(ref: str, title: str, question: str = "", home: Path | None = None) -> Path:
    """Write the session as a page and return its path. Pages are deleted after two weeks.

    ``question`` is what the worker asks now; the session itself does not hold it. ``home`` is where
    its Claude keeps the sessions.
    """
    folder = config_dir() / "reading"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.html"):
        if time.time() - old.stat().st_mtime > _KEEP_DAYS * 86400:
            old.unlink(missing_ok=True)
    file_of(ref, home)  # Without one, there is nothing to read.
    body = [_section(said) for said in Transcript(ref, home).new()]
    if question:
        asked = f"<h2>Asks for permission</h2><pre>{html.escape(question)}</pre>"
        body.append(f'<section class="asks">{asked}</section>')
    name = html.escape(title or ref)
    page = folder / f"{ref}.html"
    page.write_text(
        f"<!DOCTYPE html><html lang=en><meta charset=utf-8><title>{name}</title>"
        f"<style>{_STYLE}</style><h1>{name}</h1>{''.join(body)}"
        f"<script>{_SCRIPT}</script></html>",
        encoding="utf-8",
    )
    return page
