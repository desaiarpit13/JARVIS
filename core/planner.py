"""Turn one spoken request into an ordered list of actions.

"Open Notepad and set the volume to 30 and then close Paint" is three actions. It is
split only when every part is a command by itself, so "play rock and roll" or "write salt
and pepper" stay whole. This is rule-based on purpose: it is instant, it cannot invent a
step, and a request it does not understand still goes to the language model.
"""

from __future__ import annotations

import re

import config
from core.windows.controller import _strip_lead_in, parse_direct_command
from core.windows.models import ActionRequest
from core.windows.power import COMMAND_TO_OPERATION

MAX_STEPS = 8

_STRONG_RE = re.compile(r"[\s,;.]+(?:and\s+then|after\s+that|and\s+after\s+that|then)[\s,]+", re.IGNORECASE)
_ANY_RE = re.compile(
    r"[\s,;.]+(?:and\s+then|after\s+that|and\s+after\s+that|then|and\s+also|also|and)[\s,]+|\s*[,;]\s*|[.!?]\s+",
    re.IGNORECASE)
_LAUNCH_VERB_RE = re.compile(r"^(open|launch|start|close|quit|exit)\s+\S", re.IGNORECASE)
_VERBS = frozenset("write type enter take make set turn put save tell show give read find play go do say "
                   "ask remind remember check send call help create delete move copy how what why who when "
                   "where which is are can should explain".split())
_LEAD_RE = re.compile(r"^\s*(?:(?:hey|hi|hello|ok|okay)[\s,]+)?(?:jarvis[\s,.:;!-]+)?"
                      r"(?:(?:please|can you|could you|would you|kindly)[\s,]+)*", re.IGNORECASE)

# Their text is the user's own content, which may well contain "and" or a comma.
_FREE_TEXT = frozenset({"notepad_write", "notepad_write_generated", "type_text",
                        "memory_remember", "reminder_add"})


_APP_NAMES = frozenset(alias.lower() for spec in config.WIN_APPS.values() for alias in spec.get("aliases", ()))


def _split_app_names(names: str) -> list[str]:
    """"Notepad Calculator Paint" -> three known apps; [] unless every word belongs to one."""
    words, found = names.lower().split(), []
    while words:
        size = next((n for n in range(min(3, len(words)), 0, -1) if " ".join(words[:n]) in _APP_NAMES), 0)
        if not size:
            return []
        found.append(" ".join(words[:size]))
        words = words[size:]
    return found


def _is_power(request: ActionRequest) -> bool:
    return (request.action == "power_action"
            or (request.action == "run_command"
                and request.params.get("name") in COMMAND_TO_OPERATION))


def _parse_parts(parts: list[str]) -> list[ActionRequest] | None:
    requests: list[ActionRequest] = []
    verb = ""
    for part in parts:
        part = part.strip(" ,.;!?")
        if not part:
            continue
        request = parse_direct_command(part)
        words = part.split()
        if request is None and verb and len(words) <= 3 and words[0].lower() not in _VERBS:
            request = parse_direct_command(f"{verb} {part}")    # "open Notepad, Calculator"
        if request is None and requests and requests[-1].action == "open_app" \
                and "notepad" in str(requests[-1].params.get("name", "")):
            if m := re.match(r"(?:write|enter|type)\s+(.+)", part, re.IGNORECASE | re.DOTALL):
                request = ActionRequest("notepad_write", {
                    "text": m.group(1), "mode": "append", "open_if_needed": True})
        if request is None:
            return None
        if m := _LAUNCH_VERB_RE.match(part):
            verb = m.group(1)
        requests.append(request)
    return requests


def _drop_implied(requests: list[ActionRequest]) -> list[ActionRequest]:
    """Remove an "open X" that the next step does by itself."""
    kept: list[ActionRequest] = []
    for request in requests:
        if kept:
            prev = f"{kept[-1].action}:{kept[-1].params.get('name') or kept[-1].params.get('url') or ''}"
            if ((request.action == "youtube_play" and re.fullmatch(r"open_(?:app|url):(?:the )?(?:brave(?: browser)?|youtube)", prev))
                    or (request.action.startswith("notepad_write") and prev == "open_app:notepad")):
                kept.pop()
                if kept and request.action == "youtube_play" and kept[-1].action == "open_app" \
                        and str(kept[-1].params.get("name")).startswith("brave"):
                    kept.pop()
        kept.append(request)
    return kept


def plan_request(text: str) -> ActionRequest | None:
    """Return one action, a ``multi_step`` action, or None if this is not a command."""
    if not isinstance(text, str) or not text.strip():
        return None
    whole = parse_direct_command(text)
    body = _LEAD_RE.sub("", text).strip().rstrip(".!?")
    splitter = _STRONG_RE if whole is not None and whole.action in _FREE_TEXT else _ANY_RE
    parts = [p for p in splitter.split(body) if p and p.strip()]
    if len(parts) == 1 and (m := re.fullmatch(r"(open|launch|start|close|quit|exit)\s+(.+)", parts[0].strip(), re.IGNORECASE)):
        names = _split_app_names(m.group(2))        # a spoken list often arrives without commas
        if len(names) > 1:
            parts = [f"{m.group(1)} {name}" for name in names]
    if not 2 <= len(parts) <= MAX_STEPS:
        return whole
    requests = _parse_parts(parts)
    if requests is None or len(requests) < 2:
        return whole
    requests = _drop_implied(requests)
    # Nothing can run after the PC has shut down or locked, so power ends the plan.
    for i, request in enumerate(requests):
        if _is_power(request):
            requests = requests[:i + 1]
            break
    if len(requests) == 1:
        return requests[0]
    return ActionRequest("multi_step", {
        "steps": [{"action": r.action, "params": r.params} for r in requests]})


__all__ = ["MAX_STEPS", "plan_request"]
