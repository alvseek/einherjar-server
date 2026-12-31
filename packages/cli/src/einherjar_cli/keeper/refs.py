"""Which session a person means: its whole ref, or a beginning that fits no other session.

A wrong match could close or answer another worker. So a beginning is compared with every session
this machine has recorded, not only with those the command could act on, and the smallest doubt is a
refusal.
"""

from __future__ import annotations

from einherjar_cli.keeper import records
from einherjar_cli.state.paths import turn_dir

SHORTEST = 4
_OPENCODE = "ses_"
#: OpenCode's own refs have 30 characters, those that this client makes have 36. So 30 can also be
#: the beginning of one of ours.
_WHOLE_OPENCODE = (30, 36)
_WHOLE_UUID = 36
_DASHES = (8, 13, 18, 23)
_LISTED = 10


class RefError(RuntimeError):
    """What was typed does not name exactly one session."""


def _begins_uuid(text: str) -> bool:
    return len(text) <= _WHOLE_UUID and all(
        sign == "-" if place in _DASHES else sign in "0123456789abcdef"
        for place, sign in enumerate(text.lower())
    )


def _is_whole(text: str) -> bool:
    if text.startswith(_OPENCODE):
        return len(text) >= _WHOLE_OPENCODE[-1]
    return len(text) == _WHOLE_UUID and _begins_uuid(text)


def _key(ref: str) -> str:
    """Capitals make a difference only in OpenCode's refs."""
    return ref if ref.startswith(_OPENCODE) else ref.lower()


def _recorded(beginning: str) -> list[str]:
    """The sessions of this machine whose ref begins like this, open ones first."""
    refs = [worker.session_ref for worker in records.open_workers()]
    # Names only: a file that is being replaced cannot be read, but its session still counts.
    refs += [path.stem for path in records.known_dir().glob("*.json")]
    refs += [path.name.partition(".")[0] for path in turn_dir().glob("*")]
    found: dict[str, str] = {}
    for ref in refs:
        if _key(ref).startswith(_key(beginning)):
            found.setdefault(_key(ref), ref)
    return list(found.values())


def _describe(refs: list[str]) -> str:
    lines = []
    for ref in refs[:_LISTED]:
        worker = records.find_open(ref) or records.read_known(ref)
        state = getattr(worker, "state", "closed")
        what = f"{state:<8}  {records.title(worker)}" if worker else "nothing more is known of it"
        lines.append(f"\n  {ref}  {what}")
    if len(refs) > _LISTED:
        lines.append(f"\n  and {len(refs) - _LISTED} more")
    return "".join(lines)


def complete(typed: str, *, may_be_agent: bool = False) -> str:
    """The whole ref for what was typed. With ``may_be_agent``, an agent's name comes back as it is.

    Letters alone, such as ``facade``, can be both a name and a beginning. A digit decides: no name
    consists only of digits and the letters a to f.
    """
    if _is_whole(typed):
        return typed
    is_opencode = typed.startswith(_OPENCODE)
    is_beginning = is_opencode or _begins_uuid(typed)
    if is_opencode or (is_beginning and any(sign.isdigit() for sign in typed)):
        may_be_agent = False
    is_short = len(typed.removeprefix(_OPENCODE)) < SHORTEST
    if may_be_agent and (is_short or not is_beginning):
        return typed
    if not is_beginning:
        raise RefError(f"{typed!r} is not a session ref; see `einherjar workers`")
    if is_short:
        raise RefError(
            f"{typed!r} is too short: give at least {SHORTEST} characters of the session ref"
        )
    found = _recorded(typed)
    if may_be_agent:
        if not found:
            return typed
        raise RefError(
            f"{typed!r} can be an agent's name or the beginning of a session ref. Nothing was "
            f"sent. For the session, give more of its ref:{_describe(found)}"
        )
    if not found and is_opencode and len(typed) in _WHOLE_OPENCODE:
        return typed
    if not found:
        raise RefError(
            f"no session on this machine has a ref that begins with {typed!r}; "
            "see `einherjar workers`"
        )
    if len(found) > 1:
        raise RefError(
            f"{typed!r} fits {len(found)} sessions. Give more of the ref:{_describe(found)}"
        )
    return found[0]
