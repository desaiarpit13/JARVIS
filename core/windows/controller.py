"""Unified Windows controller, strict verification logging, and intent router."""

import difflib
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QThread, Signal

import config
from core.memory.fact_store import contains_secret
from core.tools.actions import ACTION_SPECS, CONFIRM_FOR_ORIGIN, NOT_FOR_MODEL
from core.tools.registry import run_bounded
from core.trace import redact_request
from core.web import WebController, resolve_site_url
from core.windows.adapters import (
    BraveBrowserController,
    NotepadAdapter,
    YouTubeController,
)
from core.windows.apps import AppManager
from core.windows.commands import CommandRunner
from core.windows.files import FileManager
from core.windows.input import InputController
from core.windows.media_session import MediaSessions
from core.windows.models import (
    ActionRequest,
    ActionResult,
    ActionStatus,
    WindowsControlError,
)
from core.windows.power import (
    COMMAND_TO_OPERATION,
    PowerController,
    is_dangerous_power_confusion,
    parse_power_command,
)
from core.windows.system import BrightnessController, VolumeController, read_system_status

log = logging.getLogger("jarvis")
action_log = logging.getLogger("jarvis.actions")

ALLOWED_ACTIONS = frozenset(ACTION_SPECS)

_LEAD_RE = re.compile(
    r"^\s*(?:(?:hey|hi|hello|ok|okay|yo)[\s,]+)?(?:jarvis[\s,.:;-]+)?(?:(?:please|can you|could you|would you|kindly)(?:[\s,]+please)?[\s,]+)?",
    re.IGNORECASE,
)

_OPEN_NOTEPAD_WRITE_RE = re.compile(
    r"open\s+notepad\s+(?:and|,)\s*(?:write|type|enter)(?:\s+out)?\s+(.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_WRITE_IN_NOTEPAD_RE = re.compile(
    r"(?:write|type|enter)(?:\s+out)?\s+(.+?)\s+(?:in|into|on)\s+notepad[.!?]*\s*$",
    re.IGNORECASE | re.DOTALL,
)
_ADD_LINE_RE = re.compile(
    r"(?:add|append|write)\s+(?:another|a\s+new|a)?\s*line(?:\s+saying|\s+with|\s+that\s+says)?\s+(.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_WRITE_GEN_RE = re.compile(
    r"write\s+(?:a\s+paragraph|an?\s+short\s+paragraph|a\s+note|an?\s+essay|a\s+summary|a\s+few\s+lines|something)\s+(?:about|on)\s+(.+?)(?:\s+in\s+notepad)?[.!?]*\s*$",
    re.IGNORECASE,
)
_SAVE_AS_RE = re.compile(
    r"save\s+(?:this\s+file|the\s+file|this\s+document|this|it|notepad)\s+(?:as|to)\s+(.+?)\s*$",
    re.IGNORECASE,
)
_COMPOUND_BRAVE_PLAY_RE = re.compile(
    r"open\s+(?:brave(?:\s+browser)?(?:[\s,]+(?:go\s+to\s+)?youtube)?|youtube)(?:[\s,]+(?:and|then))?\s+(?:go\s+to\s+youtube[\s,]+(?:and\s+)?)?play\s+(.+?)\s*$",
    re.IGNORECASE,
)
_COMPOUND_BRAVE_SEARCH_RE = re.compile(
    r"open\s+brave(?:\s+browser)?(?:[\s,]+(?:and|then))?\s+search\s+youtube\s+(?:for\s+)?(.+?)\s*$",
    re.IGNORECASE,
)
_PLAY_LATEST_RE = re.compile(
    r"play\s+(?:the\s+)?(?:latest|newest|new)\s+(?:song|track|music\s+video|video)\s+(?:by|from)\s+(.+?)\s*$",
    re.IGNORECASE,
)
_PLAY_BY_RE = re.compile(
    r"play\s+(.+?)\s+by\s+(.+?)\s*$",
    re.IGNORECASE,
)
_PLAY_GENERIC_RE = re.compile(
    r"play\s+(?:some\s+|the\s+)?(.+?)\s*$",
    re.IGNORECASE,
)
_TRAILING_PLATFORM_RE = re.compile(
    r"(?:\s+(?:on|in|from)\s+(?:youtube|brave(?:\s+browser)?))+\s*$",
    re.IGNORECASE,
)

_TYPE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:hey|hi|hello|ok|okay|yo)[\s,]+)?(?:jarvis[\s,.:;-]+)?(?:please[\s,]+)?(?:type(?:\s+out)?)\s+(.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)

_HOTKEY_PHRASES: dict[str, str] = {
    "copy": "ctrl+c",
    "copy that": "ctrl+c",
    "paste": "ctrl+v",
    "paste that": "ctrl+v",
    "cut": "ctrl+x",
    "cut that": "ctrl+x",
    "undo": "ctrl+z",
    "undo that": "ctrl+z",
    "redo": "ctrl+y",
    "save": "ctrl+s",
    "save file": "ctrl+s",
    "save this": "ctrl+s",
    "select all": "ctrl+a",
    "find": "ctrl+f",
    "new tab": "ctrl+t",
    "open new tab": "ctrl+t",
    "close tab": "ctrl+w",
    "close this tab": "ctrl+w",
    "reopen tab": "ctrl+shift+t",
    "next tab": "ctrl+tab",
    "previous tab": "ctrl+shift+tab",
    "refresh": "ctrl+r",
    "refresh page": "ctrl+r",
    "reload": "ctrl+r",
    "reload page": "ctrl+r",
    "go back": "alt+left",
    "go forward": "alt+right",
    "open run": "win+r",
    "task view": "win+tab",
    "clipboard history": "win+v",
    "emoji picker": "win+.",
    "zoom in": "ctrl+=",
    "zoom out": "ctrl+-",
    "reset zoom": "ctrl+0",
    "alt tab": "alt+tab",
}

_MEDIA_KEYS: dict[str, str] = {
    "play music": "play pause",
    "pause music": "play pause",
    "pause video": "play pause",
    "play pause": "play pause",
    "resume music": "play pause",
    "resume video": "play pause",
    "next song": "next track",
    "next track": "next track",
    "skip song": "next track",
    "skip track": "next track",
    "previous song": "previous track",
    "previous track": "previous track",
    "last song": "previous track",
    "stop music": "media stop",
}

_COMMON_DIR_NAMES = frozenset({
    "desktop", "documents", "downloads", "pictures", "music", "videos",
    "home", "jarvis", "jarvis folder",
})

_APPROVE_PHRASES = frozenset({
    "yes", "yeah", "yep", "yup", "ok", "okay", "sure", "confirm", "confirmed",
    "approve", "approved", "proceed", "go ahead", "do it", "yes please",
    "yes sure", "yes confirm", "yes proceed", "yes go ahead", "yes do it",
    "yeah do it", "sure do it", "ok do it", "okay do it", "please do",
    "please confirm", "affirmative",
})

_DENY_PHRASES = frozenset({
    "no", "nope", "cancel", "stop", "abort", "never mind", "nevermind",
    "don't", "dont", "do not", "no thanks", "skip", "no cancel",
})

_ONES = {
    "zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}

_NON_CONTROL_PROMPT_RE = re.compile(
    r"\b(example|json|schema|code|explain|what does|how do i|write|syntax|tutorial)\b",
    re.IGNORECASE,
)


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower()).rstrip(".!?")


_GENERIC_WIN_WORDS = frozenset({
    "", "this", "this window", "active", "active window",
    "current", "current window", "it", "window", "the window", "my window",
    "the active window", "the current window", "that", "that window",
})

_MONITOR_QUAL_RE = (
    r"(?:other|another|next|previous|prev|primary|main|laptop|built[- ]in|internal|"
    r"secondary|external|connected|first|second|third|left|right|top|upper|above|"
    r"bottom|lower|below|one|two|three|to|too|\d+)"
)

_MONITOR_TARGET_RE = (
    rf"(?:{_MONITOR_QUAL_RE}\s+(?:screen|monitor|display)|"
    rf"(?:screen|monitor|display)\s+{_MONITOR_QUAL_RE})"
)

_FROM_MONITOR_CLAUSE_RE = (
    r"(?:\s+from\s+(?:the\s+|my\s+|this\s+|one\s+|another\s+|other\s+|"
    rf"{_MONITOR_QUAL_RE}\s+)?(?:screen|monitor|display)(?:\s+{_MONITOR_QUAL_RE})?)"
)

_MOVE_WINDOW_MONITOR_RE = re.compile(
    rf"^(?:move|shift|send|put|drag|transfer|switch|throw|take|bring)\s+"
    rf"(?:(?P<win>.+?)(?P<from_clause>{_FROM_MONITOR_CLAUSE_RE})?\s+)?(?:to|onto|on|over to)\s+"
    rf"(?:the\s+|my\s+|a\s+|an\s+)?(?P<target>{_MONITOR_TARGET_RE}|another|other)"
    rf"(?:\s+and\s+(?P<max>make\s+(?:it\s+)?full[\s-]?screen|full[\s-]?screen(?:\s+it)?|"
    rf"maximi[sz]e(?:\s+it)?))?$"
)


def _clean_window_target(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.replace("\u2019", "'")
    cleaned = re.sub(r"'s\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned.strip().lower())
    cleaned = re.sub(r"^(?:the|my|a|an)\s+", "", cleaned).strip()
    cleaned = re.sub(r"\s+(?:window|app|application)$", "", cleaned).strip()
    if not cleaned or cleaned in _GENERIC_WIN_WORDS:
        return None
    return cleaned


def _parse_monitor_target(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", raw.strip().lower())
    cleaned = re.sub(r"^(?:the|my|a|an)\s+", "", cleaned).strip()
    cleaned = re.sub(r"\s+(?:screen|monitor|display)$", "", cleaned).strip()
    cleaned = re.sub(r"^(?:screen|monitor|display)\s+", "", cleaned).strip()
    mapping = {
        "other": "next",
        "another": "next",
        "next": "next",
        "previous": "previous",
        "prev": "previous",
        "primary": "primary",
        "main": "primary",
        "laptop": "primary",
        "built in": "primary",
        "built-in": "primary",
        "internal": "primary",
        "first": "primary",
        "one": "1",
        "secondary": "secondary",
        "external": "secondary",
        "connected": "secondary",
        "second": "secondary",
        "two": "2",
        "to": "2",
        "too": "2",
        "third": "3",
        "three": "3",
        "left": "left",
        "right": "right",
        "top": "top",
        "upper": "top",
        "above": "top",
        "bottom": "bottom",
        "lower": "bottom",
        "below": "bottom",
    }
    return mapping.get(cleaned, cleaned)


def _window_action_request(action: str, raw_win: str | None = None) -> ActionRequest:
    params: dict[str, Any] = {"action": action}
    win = _clean_window_target(raw_win)
    if win:
        params["name"] = win
    return ActionRequest("window_action", params)


def _strip_lead_in(text: str) -> str:
    """Strip wake greetings and polite prefixes with optional commas."""
    cleaned = _clean_text(text)
    cleaned = re.sub(
        r"^(?:(?:hey|hi|hello|ok|okay|yo)[\s,]+)?jarvis[\s,.:;-]+",
        "",
        cleaned,
    )
    cleaned = re.sub(
        r"^(?:please|can you|could you|would you|kindly)(?:[\s,]+please)?[\s,]+",
        "",
        cleaned,
    )
    cleaned = re.sub(r"(?:[\s,]+(?:please|jarvis|now|for me))+$", "", cleaned)
    return cleaned.strip(" ,")


def _parse_number_token(raw: str) -> int | None:
    """Parse digits or spoken English number words (0..100+ integer)."""
    if not isinstance(raw, str):
        return None
    cleaned = re.sub(r"\s*(?:%|percent)\s*$", "", raw.strip().lower())
    cleaned = re.sub(r"[-]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None
    if re.fullmatch(r"\d{1,3}", cleaned):
        return int(cleaned)
    if cleaned in ("hundred", "one hundred", "a hundred"):
        return 100
    parts = cleaned.split()
    if len(parts) == 1:
        if parts[0] in _ONES:
            return _ONES[parts[0]]
        if parts[0] in _TENS:
            return _TENS[parts[0]]
        return None
    if len(parts) == 2 and parts[0] in _TENS and parts[1] in _ONES and _ONES[parts[1]] < 10:
        return _TENS[parts[0]] + _ONES[parts[1]]
    return None


def _sanitize_params(params: dict[str, Any]) -> dict[str, Any]:
    """Redact potentially sensitive strings before writing structured action logs."""
    safe: dict[str, Any] = {}
    for key, value in (params or {}).items():
        if any(tok in str(key).lower() for tok in ("pass", "token", "secret", "key")):
            safe[key] = "[REDACTED]"
        elif isinstance(value, str) and len(value) > 120:
            safe[key] = value[:117] + "..."
        else:
            safe[key] = value
    return safe


def parse_confirmation(text: str) -> bool | None:
    """Return True for explicit approval, False for denial, else None."""
    if not isinstance(text, str):
        return None
    cleaned = re.sub(r"[,;:]+", " ", _clean_text(text))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned in _APPROVE_PHRASES:
        return True
    if cleaned in _DENY_PHRASES:
        return False
    return None


def check_ambiguous_command(text: str) -> str | None:
    """Return a clarification prompt for ambiguous bare control commands."""
    if not isinstance(text, str):
        return None
    cleaned = _strip_lead_in(text)
    if cleaned in ("increase", "decrease", "turn it up", "turn it down",
                   "raise it", "lower it", "make it louder", "make it quieter"):
        if "louder" in cleaned:
            return None
        if "quieter" in cleaned:
            return None
        return "Would you like me to adjust the volume or the screen brightness?"
    if cleaned in ("open", "launch", "start"):
        return "Which application or folder would you like me to open?"
    if cleaned in ("close", "quit", "exit"):
        return "Which application would you like me to close?"
    return None


_LEVEL_NOUN = (r"(?:the |my )?(?:(?:music|song|media|system|speaker|laptop) )?(?P<vol>volume|sound)(?: level)?"
               r"|(?:the |my )?(?:(?:screen|display|laptop) )?(?P<bri>brightness)(?: level)?")
_LEVEL_UP = r"increase|raise|turn up|boost|bump up"
_LEVEL_DOWN = r"decrease|lower|turn down|reduce|dim|bring down"
_LEVEL_WORDS = {"full": 100, "max": 100, "maximum": 100, "highest": 100, "half": 50,
                "minimum": 0, "min": 0, "lowest": 0, "zero": 0}
_LITTLE_RE = re.compile(r"\s+(?:just )?(?:a little bit|a little|a bit|slightly|little bit)$")


def _parse_level_command(cleaned: str) -> ActionRequest | None:
    """Volume and brightness phrases that name the thing and the amount."""
    little = _LITTLE_RE.search(cleaned)
    phrase = _LITTLE_RE.sub("", cleaned)

    def _set(m: re.Match, raw: str) -> ActionRequest | None:
        raw = re.sub(r"^(?:the )", "", raw.strip())
        val = _LEVEL_WORDS.get(raw)
        if val is None:
            val = _parse_number_token(raw)
        if val is None:
            return None
        return ActionRequest("set_volume" if m.group("vol") else "set_brightness", {"percent": val})

    def _change(m: re.Match, up: bool, raw: str | None) -> ActionRequest | None:
        delta = 5 if little else None
        if raw is not None:
            delta = _parse_number_token(raw)
            if delta is None:
                return None
        return ActionRequest("change_volume" if m.group("vol") else "change_brightness",
                             {"direction": 1 if up else -1, "delta": delta})

    if m := re.fullmatch(rf"(?:(?:{_LEVEL_UP}|{_LEVEL_DOWN}|set|change|put|make|turn|keep|adjust) )?"
                         rf"(?:{_LEVEL_NOUN}) (?:up to |down to |to |at |as )(?P<n>.+)", phrase):
        return _set(m, m.group("n"))
    if m := re.fullmatch(rf"(?P<dir>{_LEVEL_UP}|{_LEVEL_DOWN}) (?:{_LEVEL_NOUN})(?: by (?P<n>.+))?", phrase):
        return _change(m, bool(re.fullmatch(_LEVEL_UP, m.group("dir"))), m.group("n"))
    if m := re.fullmatch(rf"(?:turn |bring |put )?(?:{_LEVEL_NOUN}) (?P<dir>up|down)(?: by (?P<n>.+))?", phrase):
        return _change(m, m.group("dir") == "up", m.group("n"))
    if m := re.fullmatch(rf"(?:set |change |put |make |turn |keep )?(?:{_LEVEL_NOUN}) (?P<n>.+)", phrase):
        return _set(m, m.group("n"))
    if m := re.fullmatch(rf"(?:set |put |make |give me )?(?P<n>full|max|maximum|half|minimum|lowest) (?:{_LEVEL_NOUN})", phrase):
        return _set(m, m.group("n"))
    return None


def parse_direct_command(text: str) -> ActionRequest | None:
    """Deterministically match common spoken Windows commands and variations."""
    if not isinstance(text, str):
        return None
    cleaned = _strip_lead_in(text)
    if not cleaned:
        return None

    level = _parse_level_command(cleaned)
    if level is not None:
        return level

    # --- Volume controls ---
    if cleaned in ("mute", "mute audio", "mute sound", "mute volume", "silence",
                   "turn off the sound", "turn off sound", "turn off audio"):
        return ActionRequest("mute")
    if cleaned in ("unmute", "unmute audio", "unmute sound", "unmute volume",
                   "turn on the sound", "turn on sound", "turn on audio"):
        return ActionRequest("unmute")
    if re.fullmatch(
        r"(?:what is|what's|check|get|read|show)(?: the| my)? (?:volume|sound)(?: level)?",
        cleaned,
    ):
        return ActionRequest("get_volume")
    if m := re.fullmatch(
        r"(?:set|change|put)(?: the| my)? (?:volume|sound)(?: level)? (?:to |at )?(.+)",
        cleaned,
    ):
        val = _parse_number_token(m.group(1))
        if val is not None:
            return ActionRequest("set_volume", {"percent": val})
    if m := re.fullmatch(
        r"(?:increase|raise|turn up|boost)(?: the| my)? (?:music |song |media )?(?:volume|sound)(?: by (.+))?",
        cleaned,
    ):
        if m.group(1) is None:
            return ActionRequest("change_volume", {"direction": 1, "delta": None})
        val = _parse_number_token(m.group(1))
        if val is not None:
            return ActionRequest("change_volume", {"direction": 1, "delta": val})
    if m := re.fullmatch(
        r"(?:decrease|lower|turn down|reduce)(?: the| my)? (?:music |song |media )?(?:volume|sound)(?: by (.+))?",
        cleaned,
    ):
        if m.group(1) is None:
            return ActionRequest("change_volume", {"direction": -1, "delta": None})
        val = _parse_number_token(m.group(1))
        if val is not None:
            return ActionRequest("change_volume", {"direction": -1, "delta": val})
    if cleaned in ("volume up", "louder", "make it louder",
                   "make the volume louder", "make volume louder",
                   "make the sound louder", "make sound louder"):
        return ActionRequest("change_volume", {"direction": 1})
    if cleaned in ("volume down", "quieter", "make it quieter",
                   "make the volume quieter", "make volume quieter",
                   "make the sound quieter", "make sound quieter",
                   "make it softer"):
        return ActionRequest("change_volume", {"direction": -1})

    # --- Brightness controls ---
    if re.fullmatch(
        r"(?:what is|what's|check|get|read|show)(?: the| my)?(?: screen)? brightness(?: level)?",
        cleaned,
    ):
        return ActionRequest("get_brightness")
    if m := re.fullmatch(
        r"(?:set|change|put)(?: the| my)?(?: screen)? brightness(?: level)? (?:to |at )?(.+)",
        cleaned,
    ):
        val = _parse_number_token(m.group(1))
        if val is not None:
            return ActionRequest("set_brightness", {"percent": val})
    if m := re.fullmatch(
        r"(?:increase|raise|turn up|boost)(?: the| my)?(?: screen)? brightness(?: by (.+))?",
        cleaned,
    ):
        if m.group(1) is None:
            return ActionRequest("change_brightness", {"direction": 1, "delta": None})
        val = _parse_number_token(m.group(1))
        if val is not None:
            return ActionRequest("change_brightness", {"direction": 1, "delta": val})
    if m := re.fullmatch(
        r"(?:decrease|lower|turn down|reduce|dim)(?: the| my)?(?: screen)? brightness(?: by (.+))?",
        cleaned,
    ):
        if m.group(1) is None:
            return ActionRequest("change_brightness", {"direction": -1, "delta": None})
        val = _parse_number_token(m.group(1))
        if val is not None:
            return ActionRequest("change_brightness", {"direction": -1, "delta": val})
    if cleaned in ("brightness up", "brighter", "make the screen brighter",
                   "make screen brighter", "make it brighter"):
        return ActionRequest("change_brightness", {"direction": 1})
    if cleaned in ("brightness down", "dimmer", "dim", "dim the screen",
                   "dim screen", "make the screen dimmer", "make screen dimmer",
                   "make it dimmer"):
        return ActionRequest("change_brightness", {"direction": -1})

    # --- Natural File Explorer alias ---
    if cleaned in ("show me my files", "show my files", "open my files",
                   "show files", "browse my files", "browse files"):
        return ActionRequest("open_app", {"name": "explorer"})

    # --- Approved commands ---
    if re.fullmatch(r"(?:what is|what's|tell me)?(?: the)?(?: current)?(?: date and time|time and date)", cleaned):
        return ActionRequest("run_command", {"name": "date_time"})
    if re.fullmatch(r"(?:what is|what's|tell me|show me|check)(?: the| today's)?(?: current)? (?:time|date|day)"
                    r"(?: now| today| is it)?|what (?:time|date|day) is it(?: today| now)?", cleaned):
        return ActionRequest("run_command", {"name": "date_time"})
    if re.fullmatch(r"(?:check|show|what is|what's)(?: the| my)? battery(?: status| level| percentage)?", cleaned):
        return ActionRequest("run_command", {"name": "battery_status"})
    if re.fullmatch(r"(?:check|show)(?: the| my)? (?:disk space|free space|storage)", cleaned):
        return ActionRequest("run_command", {"name": "disk_space"})
    if re.fullmatch(r"(?:check|show|what is|what's)(?: the| my)? ip(?: address)?", cleaned):
        return ActionRequest("run_command", {"name": "ip_address"})
    if re.fullmatch(r"(?:show|check|get)(?: the| my)? system info(?:rmation)?", cleaned):
        return ActionRequest("run_command", {"name": "system_info"})
    power_req = parse_power_command(cleaned, raw_text=text)
    if power_req is not None:
        return power_req
    if is_dangerous_power_confusion(text):
        return None

    # --- Utilities: calculator, weather, FX, news, digest, memory, reminders, RAG, skills, git ---
    if m_calc := re.fullmatch(r"(?:calculate|compute|what is|what's)\s+((?:[\d.()+\-*/^×÷\s]|times|plus|minus|divided by|multiplied by|over|sqrt|sin|cos|tan|log|pi|x)+)", cleaned):
        expr = m_calc.group(1).strip()
        if any(ch.isdigit() for ch in expr):
            return ActionRequest("calculate", {"expression": expr})
    # --- Weather (handles "What is the weather today?", "weather in Mumbai", "what's the weather like?", etc.) ---
    if m_wx := re.fullmatch(
        r"(?:(?:what is|what's|whats|how is|how's|hows|check|tell me|show|get)(?: me)?\s+)?"
        r"(?:the\s+|current\s+|today'?s\s+)?(?:weather|temperature|forecast)"
        r"(?:\s+(?:like|forecast|report|update))?"
        r"(?:\s+(?:today|now|right now|outside|tonight))?"
        r"(?:\s+(?:in|for|at)\s+(.+?))?"
        r"(?:\s+(?:today|now|right now|outside|tonight))?",
        cleaned,
    ):
        city = (m_wx.group(1) or "").strip()
        city = re.sub(r"\s+(?:today|now|right now|outside|tonight)$", "", city).strip()
        return ActionRequest("weather", {"city": city or config.DEFAULT_CITY})
    if m_fx := re.fullmatch(r"convert\s+(\d+(?:\.\d+)?)\s+([a-z]{3})\s+to\s+([a-z]{3})", cleaned):
        return ActionRequest("convert_currency", {
            "amount": float(m_fx.group(1)),
            "from_currency": m_fx.group(2).upper(),
            "to_currency": m_fx.group(3).upper(),
        })
    if cleaned in ("morning briefing", "daily briefing", "morning digest", "daily digest", "give me my briefing", "good morning"):
        return ActionRequest("morning_digest")
    if cleaned in ("latest news", "read the news", "top headlines", "news headlines", "today's news"):
        return ActionRequest("news")
    if cleaned in ("what went wrong", "why did that fail", "why did it fail", "what was the error",
                   "explain the last error", "show the last error", "what failed"):
        return ActionRequest("trace_explain", {"failed": True})
    if cleaned in ("what did you just do", "what was the last task", "explain the last task"):
        return ActionRequest("trace_explain")
    if re.fullmatch(r"(?:clear|delete|erase)(?: all)?(?: my| the| our)?(?: saved)? "
                    r"(?:(?:conversation|chat|task) )?(?:history|conversations|chats)", cleaned):
        return ActionRequest("history_clear")
    if m_all := re.fullmatch(r"(?:forget|delete|erase|clear) (?:everything(?: you (?:know|remember))?(?: about me)?|"
                             r"all (?:my |your )?memor(?:y|ies)|my memory|your memory)", cleaned):
        return ActionRequest("memory_forget", {"query": "everything"})
    if m_f := re.fullmatch(r"(?:find|search for|look for|locate)(?: me)?(?: the| my| a)? files? (?:called |named |with )?(.+)", cleaned):
        return ActionRequest("search_files", {"query": m_f.group(1)})
    if m_f := re.fullmatch(r"(?:find|look for|locate)(?: the| my) (.+) file", cleaned):
        return ActionRequest("search_files", {"query": m_f.group(1)})
    if m_rem := re.fullmatch(r"remember(?:\s+that)?\s+(.+)", cleaned):
        fact_txt = m_rem.group(1).strip()
        if fact_txt:
            return ActionRequest("memory_remember", {"text": fact_txt})
    if cleaned in ("what do you remember", "what do you remember about me", "list memories", "my memories", "show memory"):
        return ActionRequest("memory_recall", {"query": ""})
    if m_fgt := re.fullmatch(r"forget(?:\s+about)?\s+(.+)", cleaned):
        return ActionRequest("memory_forget", {"query": m_fgt.group(1).strip()})
    if m_rm := re.fullmatch(r"remind\s+me\s+in\s+(\d+)\s*(sec|second|seconds|min|minute|minutes|hour|hours|hr|hrs)\s+(?:to\s+)?(.+)", cleaned):
        qty = int(m_rm.group(1))
        unit = m_rm.group(2).lower()
        mult = 1.0 if unit.startswith("sec") else (60.0 if unit.startswith("min") else 3600.0)
        return ActionRequest("reminder_add", {"delay_s": qty * mult, "message": m_rm.group(3).strip()})
    if cleaned in ("list reminders", "list my reminders", "show reminders", "my reminders", "upcoming reminders"):
        return ActionRequest("reminder_list")
    if m_rc := re.fullmatch(r"(?:cancel|delete|remove)\s+reminder\s+(\d+)", cleaned):
        return ActionRequest("reminder_cancel", {"id": int(m_rc.group(1))})
    if m_ks := re.fullmatch(r"search\s+(?:my\s+)?(?:notes|documents|files|knowledge)(?:\s+for)?\s+(.+)", cleaned):
        return ActionRequest("knowledge_search", {"query": m_ks.group(1).strip()})
    if cleaned in ("index my documents", "index my notes", "index documents"):
        return ActionRequest("knowledge_index", {"path": str(Path.home() / "Documents")})
    if cleaned in ("list skills", "show skills", "what skills do you have"):
        return ActionRequest("skill_list")
    if cleaned in ("git status", "check git status"):
        return ActionRequest("git_status")

    # --- Real Notepad task commands (preserve original casing/punctuation!) ---
    body_raw = _LEAD_RE.sub("", text).strip()
    if m_np := _OPEN_NOTEPAD_WRITE_RE.match(body_raw):
        content = re.sub(r"\s+(?:in|into|on) (?:it|there)[.!?]*$", "", m_np.group(1).strip(),
                         flags=re.IGNORECASE)
        if re.fullmatch(r"(?:today'?s|the)\s+date[.!?]*", content, re.IGNORECASE):
            content = datetime.now().strftime("%A, %d %B %Y")
        if content:
            return ActionRequest(
                "notepad_write",
                {"text": content, "mode": "append", "open_if_needed": True},
            )
    if m_gen := _WRITE_GEN_RE.match(body_raw):
        topic = m_gen.group(1).strip().rstrip(".!?")
        if topic:
            return ActionRequest(
                "notepad_write_generated",
                {"topic": topic, "style": "paragraph"},
            )
    if re.fullmatch(r"(?:write|type|insert)(?: out)? (?:today'?s|the) date(?: in notepad)?", cleaned):
        return ActionRequest(
            "notepad_write",
            {"text": datetime.now().strftime("%A, %d %B %Y"), "mode": "newline", "open_if_needed": True},
        )
    if m_add := _ADD_LINE_RE.match(body_raw):
        line_text = m_add.group(1).strip()
        if line_text:
            return ActionRequest(
                "notepad_write",
                {"text": line_text, "mode": "newline", "open_if_needed": True},
            )
    if m_win := _WRITE_IN_NOTEPAD_RE.match(body_raw):
        content = m_win.group(1).strip()
        if re.fullmatch(r"(?:today'?s|the)\s+date[.!?]*", content, re.IGNORECASE):
            content = datetime.now().strftime("%A, %d %B %Y")
        if content:
            return ActionRequest(
                "notepad_write",
                {"text": content, "mode": "append", "open_if_needed": True},
            )
    if cleaned in ("clear notepad", "clear the text in notepad", "clear text in notepad",
                   "erase notepad", "clear the notepad"):
        return ActionRequest("notepad_clear", {"open_if_needed": False})
    if cleaned in ("select all text", "select all text in notepad", "select all in notepad"):
        return ActionRequest("notepad_select_all", {"open_if_needed": False})
    if cleaned in ("read notepad", "what is in notepad", "what's in notepad", "read the notepad"):
        return ActionRequest("notepad_read", {"open_if_needed": False})
    if m_save := _SAVE_AS_RE.match(body_raw):
        filename = m_save.group(1).strip().rstrip(".!?")
        if filename.endswith(".") and len(filename) > 1:
            filename = filename.rstrip(".")
        if filename:
            return ActionRequest("notepad_save", {"filename": filename})

    # --- YouTube playback & media controls via Brave ---
    if cleaned in ("pause", "pause song", "pause the song", "pause music", "pause the music",
                   "pause playback", "pause video", "pause the video", "pause the sound",
                   "pause sound", "pause it", "pause youtube", "pause this"):
        return ActionRequest("media_control", {"command": "pause"})
    if cleaned in ("resume", "resume playback", "resume song", "resume the song",
                   "resume music", "resume the music", "continue playing", "unpause"):
        return ActionRequest("media_control", {"command": "resume"})
    if cleaned in ("stop playback", "stop the music", "stop the song", "stop music", "stop playing"):
        return ActionRequest("media_control", {"command": "stop"})
    if cleaned in ("next song", "play next song", "play the next song", "play next", "next track", "skip song", "skip track"):
        return ActionRequest("media_control", {"command": "next"})
    if cleaned in ("previous song", "play previous song", "play the previous song", "play previous", "previous track", "last song"):
        return ActionRequest("media_control", {"command": "previous"})

    # Compound voice commands like "Open Brave, YouTube, and play Pesamale."
    if m_cbs := _COMPOUND_BRAVE_SEARCH_RE.match(body_raw.rstrip(".!?")):
        q = m_cbs.group(1).strip()
        if q:
            return ActionRequest("youtube_play", {"query": q})
    if m_cbp := _COMPOUND_BRAVE_PLAY_RE.match(body_raw.rstrip(".!?")):
        song_part = _TRAILING_PLATFORM_RE.sub("", m_cbp.group(1).strip()).strip()
        if song_part:
            if m_by := re.fullmatch(r"(.+?)\s+by\s+(.+?)", song_part, re.IGNORECASE):
                song, artist_name = m_by.group(1).strip(), m_by.group(2).strip()
                return ActionRequest("youtube_play", {"query": f"{song} {artist_name}", "artist": artist_name})
            return ActionRequest("youtube_play", {"query": song_part})

    if m_latest := _PLAY_LATEST_RE.match(_TRAILING_PLATFORM_RE.sub("", cleaned)):
        artist_name = m_latest.group(1).strip()
        if artist_name:
            return ActionRequest(
                "youtube_play",
                {"query": f"latest song by {artist_name}", "artist": artist_name, "latest": True},
            )
    if (
        cleaned.startswith("play ")
        and cleaned not in ("play pause", "play music")
        and not cleaned.startswith("play on youtube")
        and not cleaned.startswith("play youtube")
    ):
        stripped_play = _TRAILING_PLATFORM_RE.sub("", body_raw.rstrip(".!?")).strip()
        if m_by := _PLAY_BY_RE.match(stripped_play):
            song = m_by.group(1).strip()
            artist_name = m_by.group(2).strip()
            if song and artist_name:
                return ActionRequest(
                    "youtube_play",
                    {"query": f"{song} {artist_name}", "artist": artist_name},
                )
        if m_pl := _PLAY_GENERIC_RE.match(stripped_play):
            song_query = m_pl.group(1).strip()
            if song_query and song_query.lower() not in ("pause", "music", "next", "previous"):
                return ActionRequest("youtube_play", {"query": song_query})

    # --- Keyboard typing (preserve original case & punctuation) ---
    if m_type := _TYPE_PREFIX_RE.match(text):
        to_type = m_type.group(1).strip()
        press_enter = False
        if re.search(r"[\s,]+and\s+(?:press|hit)\s+enter[.!?]*$", to_type, re.IGNORECASE):
            to_type = re.sub(r"[\s,]+and\s+(?:press|hit)\s+enter[.!?]*$", "", to_type, flags=re.IGNORECASE).strip()
            press_enter = True
        if to_type:
            return ActionRequest("type_text", {"text": to_type, "press_enter": press_enter})

    # --- Shortcuts, media, keys, window & mouse controls ---
    if cleaned in _HOTKEY_PHRASES:
        return ActionRequest("press_hotkey", {"keys": _HOTKEY_PHRASES[cleaned]})
    if cleaned in _MEDIA_KEYS:
        return ActionRequest("press_key", {"key": _MEDIA_KEYS[cleaned]})
    if cleaned in ("show desktop", "minimize all", "minimise all", "minimize all windows"):
        return ActionRequest("window_action", {"action": "show_desktop"})
    if cleaned in ("switch window", "switch windows", "next window"):
        return ActionRequest("window_action", {"action": "switch"})
    if re.fullmatch(
        r"(?:list|show|check)(?: my| the)? (?:screens|monitors|displays)|"
        r"how many (?:screens|monitors|displays)(?: are(?: connected)?)?",
        cleaned,
    ):
        return ActionRequest("list_monitors")
    if m := _MOVE_WINDOW_MONITOR_RE.match(cleaned):
        raw_target = m.group("target").strip().lower()
        # Require explicit screen/monitor/display unless a "from ... screen" clause is present.
        if raw_target not in ("another", "other") or m.group("from_clause"):
            params: dict[str, Any] = {"target": _parse_monitor_target(raw_target)}
            win = _clean_window_target(m.group("win"))
            if win:
                params["name"] = win
            if m.group("max"):
                params["maximize"] = True
            return ActionRequest("move_window_to_monitor", params)
    if cleaned in (
        "full screen", "fullscreen", "go full screen", "go fullscreen",
        "enter full screen", "enter fullscreen", "maximize", "maximise",
        "maximize window", "maximise window", "maximize this window",
        "maximize active window", "make it full screen", "make it fullscreen",
        "make this full screen", "make this fullscreen", "make it bigger",
        "make window full screen", "make the window full screen",
        "make this window full screen", "make this window fullscreen",
    ):
        return _window_action_request("maximize")
    if cleaned in (
        "exit full screen", "exit fullscreen", "leave full screen", "leave fullscreen",
        "unfullscreen", "restore window", "unmaximize", "unmaximise", "restore",
        "restore this window", "make it smaller", "make this window smaller",
        "make this window small",
    ):
        return _window_action_request("restore")
    if cleaned in ("minimize window", "minimise window", "minimize this window",
                   "minimise this window", "minimize active window", "minimize", "minimise"):
        return _window_action_request("minimize")
    if cleaned in ("close window", "close this window", "close active window",
                   "close it", "close this", "close that", "close the window"):
        return _window_action_request("close")
    if m := re.fullmatch(
        r"(?:make|set|put|switch)\s+(.+?)\s+(?:to\s+|in\s+|into\s+)?(?:full[\s-]?screen|maximi[sz]ed|bigger|big|large|larger)(?:\s+mode)?",
        cleaned,
    ):
        return _window_action_request("maximize", m.group(1))
    if m := re.fullmatch(r"(?:maximi[sz]e|full[\s-]?screen)\s+(.+)", cleaned):
        return _window_action_request("maximize", m.group(1))
    if m := re.fullmatch(r"(?:go|enter|turn on)\s+full[\s-]?screen(?:\s+(?:on|for|in)\s+(.+))?", cleaned):
        return _window_action_request("maximize", m.group(1))
    if m := re.fullmatch(r"(?:exit|leave|turn off)\s+full[\s-]?screen(?:\s+(?:on|for|in)\s+(.+))?", cleaned):
        return _window_action_request("restore", m.group(1))
    if m := re.fullmatch(r"([a-z0-9+#]+(?: [a-z0-9+#]+)?),?\s+full[\s-]?screen", cleaned):
        # "Brave, full screen."
        if m.group(1).split()[0] not in ("what", "how", "why", "is", "the", "a", "in", "no", "not", "use"):
            return _window_action_request("maximize", m.group(1))
    if m := re.fullmatch(r"(?:make)\s+(.+?)\s+(?:smaller|small|normal size|windowed)", cleaned):
        return _window_action_request("restore", m.group(1))
    if m := re.fullmatch(r"(?:minimi[sz]e)\s+(.+)", cleaned):
        return _window_action_request("minimize", m.group(1))
    if m := re.fullmatch(r"(?:restore|unmaximi[sz]e|unfullscreen)\s+(.+)", cleaned):
        return _window_action_request("restore", m.group(1))
    if m := re.fullmatch(r"close\s+(.+?)\s+window", cleaned):
        return _window_action_request("close", m.group(1))
    if m := re.fullmatch(r"(?:switch to|focus|bring up) (.+)", cleaned):
        return ActionRequest("focus_window", {"name": m.group(1).strip()})
    if cleaned in ("scroll down", "scroll down more"):
        return ActionRequest("scroll", {"direction": "down", "clicks": 8 if "more" in cleaned else 5})
    if cleaned in ("scroll up", "scroll up more"):
        return ActionRequest("scroll", {"direction": "up", "clicks": 8 if "more" in cleaned else 5})
    if cleaned in ("page down", "page up"):
        return ActionRequest("press_key", {"key": cleaned})
    if cleaned in ("click", "left click", "mouse click"):
        return ActionRequest("click_mouse", {"button": "left"})
    if cleaned in ("right click", "context click"):
        return ActionRequest("click_mouse", {"button": "right"})
    if cleaned in ("double click",):
        return ActionRequest("click_mouse", {"button": "double"})
    if m := re.fullmatch(r"(?:(right|double|left) )?click at (\d+)[,\s]+(\d+)", cleaned):
        return ActionRequest(
            "click_mouse",
            {"button": m.group(1) or "left", "x": int(m.group(2)), "y": int(m.group(3))},
        )
    if m := re.fullmatch(r"(?:press|hit) (.+)", cleaned):
        key_expr = m.group(1).strip()
        if "+" in key_expr or any(mod in key_expr.split() for mod in ("ctrl", "control", "alt", "shift", "win", "windows")):
            return ActionRequest("press_hotkey", {"keys": key_expr})
        return ActionRequest("press_key", {"key": key_expr})

    # --- Internet: browser searches, websites & live web search ---
    if m := re.fullmatch(r"(?:search|play|find)(?: on)? youtube(?: for)? (.+)", cleaned):
        return ActionRequest("search_in_browser", {"query": m.group(1).strip(), "engine": "youtube"})
    if m := re.fullmatch(r"(?:search google for|google search|google) (.+)", cleaned):
        return ActionRequest("search_in_browser", {"query": m.group(1).strip(), "engine": "google"})
    if m := re.fullmatch(r"(?:search(?: the web| online)? for|look up|web search) (.+)", cleaned):
        return ActionRequest("web_search", {"query": m.group(1).strip()})
    if m := re.fullmatch(r"(?:open|go to|visit)(?: the| my)?(?: website| site)? (.+)", cleaned):
        target_web = m.group(1).strip()
        if resolve_site_url(target_web, getattr(config, "WEB_SITES", None)):
            return ActionRequest("open_url", {"url": target_web})

    # --- App running check ---
    if m := re.fullmatch(r"is (.+?) running", cleaned):
        return ActionRequest("is_app_running", {"name": m.group(1).strip()})

    # --- Close app ---
    if m := re.fullmatch(r"(?:close|quit|exit) (.+)", cleaned):
        target = m.group(1).strip()
        if target in ("yourself", "jarvis"):
            return None
        return ActionRequest("close_app", {"name": target})

    # --- Open folder, file, or app ---
    if m := re.fullmatch(r"(?:open|launch|start) (.+)", cleaned):
        target = m.group(1).strip()
        target = re.sub(r"^(?:up )?(?:the |an? )", "", target)
        if target in ("file explorer", "windows explorer", "explorer", "file manager"):
            return ActionRequest("open_app", {"name": "explorer"})
        if m_dir := re.fullmatch(r"(?:the\s+)?(?:folder|directory)\s+(.+)", target):
            return ActionRequest("open_directory", {"path": m_dir.group(1).strip()})
        if m_file := re.fullmatch(r"(?:the\s+)?file\s+(.+)", target):
            return ActionRequest("open_file", {"path": m_file.group(1).strip()})
        target_no_folder = re.sub(r"\s+folder$", "", target).strip()
        if target in _COMMON_DIR_NAMES or target_no_folder in _COMMON_DIR_NAMES:
            alias = target_no_folder.replace(" folder", "").strip()
            return ActionRequest("open_directory", {"path": alias})
        if re.match(r"^(?:my\s+)?(desktop|documents|downloads|pictures|music|videos)$",
                    target_no_folder):
            return ActionRequest("open_directory", {"path": target_no_folder.split()[-1]})
        if re.search(r'[\\/]|^["\']?[a-z]:', target):
            return ActionRequest("open_file", {"path": target})
        return ActionRequest("open_app", {"name": target})

    return None


# What the user must have said for a model-proposed action to be believed. A small model
# answers "Hey Jarvis" or "Yes." with an invented action; without this it would run.
_LLM_ACTION_CUES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("set_volume", "change_volume", "get_volume", "mute", "unmute"),
     r"volume|sound|loud|quiet|mute|audio|silen|soft"),
    (("set_brightness", "change_brightness", "get_brightness"), r"bright|dim|dark|screen|display"),
    (("open_app", "open_file", "open_directory", "open_url", "browser_navigate"),
     r"open|launch|start|run|show|go to|visit|bring|need|want|use|load|get|pull|fire"),
    (("close_app",), r"close|quit|exit|kill|end|stop|shut|terminate"),
    (("youtube_play",), r"play|song|music|listen|video|hear"),
    (("media_control",), r"play|pause|stop|resume|next|previous|skip|song|music|video|continue"),
    (("power_action",), r"shut|turn off|power|restart|reboot|sleep|hibernat|lock|switch off"),
    (("type_text", "notepad_write", "notepad_write_generated"), r"type|write|note|enter|add|put|insert|jot|draft"),
    (("notepad_save",), r"save|store|keep"),
    (("notepad_clear", "notepad_select_all", "notepad_read"),
     r"notepad|note|text|save|file|document"),
    (("press_key", "press_hotkey"), r"press|hit|key|copy|paste|undo|redo|save|tab|refresh|back|select|shortcut"),
    (("click_mouse", "move_mouse", "scroll"), r"click|mouse|cursor|scroll|page|pointer"),
    (("window_action", "move_window_to_monitor", "focus_window"),
     r"window|screen|minimi|maximi|restore|switch|move|focus|desktop|close|monitor|display"),
    (("memory_forget",), r"forget|delete|remove|erase|memor"),
    (("memory_remember",), r"remember|note|save|don't forget"),
    (("reminder_add", "reminder_cancel"), r"remind|alarm|timer|alert"),
)
_GROUNDED_PARAMS = ("name", "query", "path", "url", "filename", "topic", "text", "message", "artist")


def is_grounded_action(request: ActionRequest, user_prompt: str) -> bool:
    """True when the user's own words support this model-proposed action."""
    prompt = " ".join(re.findall(r"\w+(?:'\w+)?", user_prompt.lower()))
    if not prompt:
        return False
    for actions, cue in _LLM_ACTION_CUES:
        if request.action in actions and not re.search(cue, prompt):
            return False
    if request.action == "run_command":     # a fixed list; its parameter is an internal name
        return len(prompt.split()) >= 2
    words = prompt.split()
    compact = prompt.replace(" ", "")
    # "Bring up something to add numbers" names no app; picking one is the model's job.
    described = request.action == "open_app" and re.search(
        r"\b(?:something|anything|an? (?:app|program|tool)|where i can)\b", prompt)
    for key in () if described else _GROUNDED_PARAMS:
        value = request.params.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        tokens = [t for t in re.findall(r"\w+", value.lower()) if len(t) > 2] or [value.lower().strip()]
        # Close matches are allowed: the model often repairs a misheard name.
        if not any(t in compact or difflib.get_close_matches(t, words, n=1, cutoff=0.7) for t in tokens):
            return False
    return True


_UP_RE = re.compile(r"\b(?:up|raise|increase|louder|higher|brighter|brighten|more|boost)\b")
_DOWN_RE = re.compile(r"\b(?:down|lower|reduce|decrease|quieter|softer|dim|dimmer|darker|less)\b")


def settle_by_words(request: ActionRequest, user_prompt: str) -> ActionRequest | None:
    """Let the user's own words decide what a small model gets wrong.

    It will happily brighten the screen when asked to dim it, replace a document when asked
    to add to it, or invent an artist. Returns None when the words do not settle it.
    """
    prompt = user_prompt.lower()
    params = dict(request.params)
    if request.action in ("change_volume", "change_brightness"):
        up, down = bool(_UP_RE.search(prompt)), bool(_DOWN_RE.search(prompt))
        if up == down:
            return None
        params["direction"] = 1 if up else -1
    if request.action == "notepad_write" and params.get("mode") == "replace" and not re.search(
            r"\b(?:replace|overwrite|instead|clear|erase)\b", prompt):
        params["mode"] = "append"
    artist = params.get("artist")
    if isinstance(artist, str) and artist.lower() not in prompt:
        params.pop("artist")
    return ActionRequest(request.action, params)


def parse_llm_action(text: str, user_prompt: str | None = None) -> ActionRequest | None:
    """Parse a strict JSON action object from LLM output, else return None.

    Only accepts exact ``{"action": "<allowlisted>", "params": {...}}`` objects.
    Refuses prose explanations, example/JSON questions, extra keys, and shell strings.
    """
    if not isinstance(text, str):
        return None
    if user_prompt and _NON_CONTROL_PROMPT_RE.search(user_prompt):
        return None
    stripped = text.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        # Allow a single fenced JSON object ONLY if it has no surrounding prose.
        stripped = re.sub(
            r"^```(?:json)?\s*|\s*```$", "", stripped, flags=re.IGNORECASE
        ).strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    if set(payload.keys()) - {"action", "params"}:
        return None
    action = payload.get("action")
    if not isinstance(action, str) or action not in ALLOWED_ACTIONS or action in NOT_FOR_MODEL:
        return None
    params = payload.get("params", {})
    if not isinstance(params, dict):
        return None
    for key, value in params.items():
        if not isinstance(key, str):
            return None
        if isinstance(value, (str, int, float, bool)) or value is None:
            continue
        if action == "run_command" and key == "args" and isinstance(value, dict):
            if all(isinstance(k, str) and isinstance(v, (str, int, float, bool))
                   for k, v in value.items()):
                continue
        return None
    if action == "power_action":
        if user_prompt and is_dangerous_power_confusion(user_prompt):
            return None
    if action == "run_command" and str(params.get("name", "")).strip().lower() in COMMAND_TO_OPERATION:
        if user_prompt and is_dangerous_power_confusion(user_prompt):
            return None
    request = ActionRequest(action=action, params=dict(params))
    if user_prompt is not None and not is_grounded_action(request, user_prompt):
        log.warning("Ignored model action %s: not supported by what the user said", action)
        return None
    if user_prompt is not None:
        return settle_by_words(request, user_prompt)
    return request


class _StopFlag:
    """Set when the user cancels or when this action runs out of time."""

    def __init__(self, parent=None) -> None:
        self._parent = parent
        self._own = threading.Event()

    def set(self) -> None:
        self._own.set()

    def is_set(self) -> bool:
        return self._own.is_set() or (self._parent is not None and self._parent.is_set())


def _describe(request: ActionRequest) -> str:
    """A short spoken name for an action, such as "open app paint"."""
    p = request.params
    detail = next((str(p[k]) for k in ("name", "query", "filename", "path", "url", "command", "message",
                                       "percent", "operation", "topic", "text") if p.get(k) is not None), "")
    return f"{request.action.replace('_', ' ')} {detail[:60]}".strip()


class WindowsController:
    """Facade enforcing Request -> Validate -> Execute -> Verify -> Report + logging."""

    def __init__(self, apps: AppManager | None = None,
                 volume: VolumeController | None = None,
                 brightness: BrightnessController | None = None,
                 files: FileManager | None = None,
                 commands: CommandRunner | None = None,
                 input_ctrl: InputController | None = None,
                 web: WebController | None = None,
                 power: PowerController | None = None,
                 notepad: NotepadAdapter | None = None,
                 browser: BraveBrowserController | None = None,
                 youtube: YouTubeController | None = None,
                 fact_store=None,
                 knowledge_store=None,
                 scheduler=None,
                 skill_catalog=None,
                 audit_logger=None,
                 trace_store=None,
                 session_store=None,
                 llm=None) -> None:
        self.apps = apps or AppManager()
        self.volume = volume or VolumeController()
        self.brightness = brightness or BrightnessController()
        self.files = files or FileManager()
        self.commands = commands or CommandRunner()
        self.input = input_ctrl or InputController()
        self.web = web or WebController()
        self.power = power or PowerController()
        self.notepad = notepad or NotepadAdapter(apps=self.apps, input_ctrl=self.input)
        self.browser = browser or BraveBrowserController(apps=self.apps, input_ctrl=self.input)
        self.youtube = youtube or YouTubeController(
            browser=self.browser, input_ctrl=self.input, media=MediaSessions())
        self.fact_store = fact_store
        self.knowledge_store = knowledge_store
        self.scheduler = scheduler
        self.skill_catalog = skill_catalog
        self.audit_logger = audit_logger
        self.trace_store = trace_store
        self.session_store = session_store
        self.llm = llm

    def execute(self, request: ActionRequest, confirmed: bool = False,
                original_command: str = "", transcription: str = "",
                on_progress=None, origin: str = "user", cancel_event=None,
                nested: bool = False) -> ActionResult:
        """Validate, check permission, run with a time limit, and record what happened.

        ``origin`` says who chose this action: "user", "model" or "skill". ``nested`` steps
        belong to a larger task, which records them in its own trace.
        """
        t0 = time.perf_counter()
        if not isinstance(request, ActionRequest):
            result = ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="Invalid action request.",
                execution_method="validation",
                failure_reason="invalid_request_type",
            )
            self._log_action(None, {}, original_command, transcription, result, t0)
            return result

        action = request.action
        params: dict[str, Any] = request.params or {}
        started_params = params
        spec = ACTION_SPECS.get(action)
        problem = ""
        if spec is not None:
            params, problem = spec.validate(params)
        if problem:
            params = started_params if isinstance(started_params, dict) else {}
            result = ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"I can't {action.replace('_', ' ')}: {problem}.",
                execution_method="validation", failure_reason="invalid_arguments")
        elif (spec is not None and not confirmed
                and spec.permission in CONFIRM_FOR_ORIGIN.get(origin, CONFIRM_FOR_ORIGIN["model"])
                and action != "power_action"):      # power asks its own, stricter question
            result = ActionResult(
                ok=False, status=ActionStatus.NEEDS_CONFIRMATION, requires_confirmation=True,
                message=f"Shall I {_describe(request)}? Say yes or no.",
                pending_action=ActionRequest(action, params), execution_method="permission")
        else:
            limit = spec.timeout_s if spec is not None else 30.0
            stop = _StopFlag(cancel_event)
            try:
                result = run_bounded(lambda: self._dispatch(
                    action, params, confirmed, on_progress=on_progress,
                    origin=origin, cancel_event=stop, command=original_command), limit)
            except TimeoutError:
                stop.set()      # stops a multi-step task before its next step
                result = ActionResult(
                    ok=False, status=ActionStatus.FAILED,
                    message=(f"{_describe(request).capitalize()} took longer than {limit:.0f} seconds, so I "
                             "stopped waiting. It may still finish."),
                    execution_method="timeout", failure_reason="timeout")
            except WindowsControlError as error:
                result = ActionResult(ok=False, message=str(error), failure_reason="control_error")
            except Exception as error:
                log.exception("Action %s failed", action)
                result = ActionResult(
                    ok=False, message=f"I could not {_describe(request)}: {error}",
                    failure_reason=f"{type(error).__name__}: {error}")
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        result = ActionResult(
            ok=result.ok,
            message=result.message,
            data=result.data,
            requires_confirmation=result.requires_confirmation,
            pending_action=result.pending_action,
            status=result.status,
            verified=result.verified and (spec is None or bool(spec.verification)),
            execution_method=result.execution_method or action,
            failure_reason=result.failure_reason,
            duration_ms=duration_ms,
        )
        self._log_action(action, started_params, original_command, transcription, result, t0)
        if self.trace_store is not None and not nested:
            try:
                self.trace_store.record(
                    request=original_command, heard=transcription, origin=origin, action=action,
                    args=params, status=result.status.value, verified=result.verified,
                    output=result.message, failure_reason=result.failure_reason,
                    method=result.execution_method, duration_ms=duration_ms,
                    steps=result.data.get("steps") if isinstance(result.data, dict) else None)
            except Exception:
                log.exception("Could not record the task trace")
        if self.audit_logger is not None:
            try:
                self.audit_logger.log(
                    event_type=f"action:{action}",
                    message=result.message[:200],
                    severity="INFO" if result.ok or result.requires_confirmation else "WARNING",
                    source="windows_controller",
                    metadata={
                        "status": result.status.value if result.status else ("SUCCESS" if result.ok else "FAILED"),
                        "verified": result.verified,
                        "method": result.execution_method,
                    },
                )
            except Exception:
                pass
        return result

    def _dispatch(self, action: str, params: dict[str, Any],
                  confirmed: bool, on_progress=None, origin: str = "user",
                  cancel_event=None, command: str = "") -> ActionResult:
        if action == "multi_step":
            return self._run_steps(params["steps"], confirmed, on_progress,
                                   params.get("origin", origin), cancel_event, command)
        if action == "plan_task":
            return self._plan_and_run(params["request"], on_progress, cancel_event)
        if action == "skill_run":
            return self._run_skill(params["name"], params.get("input", ""), on_progress, cancel_event, command)
        if action == "system_status":
            return read_system_status()
        if action == "search_files":
            return self.files.search(params["query"], params.get("folder"))
        if action == "read_webpage":
            return self.web.fetch_text(params["url"])
        if action == "notepad_write_generated":
            return self._write_generated(params, on_progress)
        if action == "history_clear":
            return self._clear_history(confirmed)
        if action == "trace_explain":
            return self._explain_trace(bool(params.get("failed", False)))
        if action == "open_app":
            return self.apps.open_app(params.get("name", ""))
        if action == "close_app":
            return self.apps.close_app(params.get("name", ""))
        if action == "is_app_running":
            return self.apps.is_running(params.get("name", ""))

        if action == "get_volume":
            return self.volume.get_volume()
        if action == "set_volume":
            return self.volume.set_volume(params.get("percent"))
        if action == "change_volume":
            delta = params.get("delta")
            direction = params.get("direction", 1)
            if isinstance(direction, bool) or not isinstance(direction, (int, float)):
                return ActionResult(
                    ok=False, status=ActionStatus.FAILED,
                    message="Volume direction must be numeric.",
                    execution_method="validation", failure_reason="invalid_direction",
                )
            if delta is None:
                step = self.volume.default_step
                signed = step if direction >= 0 else -step
            else:
                if isinstance(delta, bool) or not isinstance(delta, (int, float)):
                    return ActionResult(
                        ok=False, status=ActionStatus.FAILED,
                        message="Volume change must be a valid number.",
                        execution_method="validation", failure_reason="invalid_delta",
                    )
                signed = abs(delta) if direction >= 0 else -abs(delta)
            return self.volume.change_volume(signed)
        if action == "mute":
            return self.volume.set_mute(True)
        if action == "unmute":
            return self.volume.set_mute(False)

        if action == "get_brightness":
            return self.brightness.get_brightness()
        if action == "set_brightness":
            return self.brightness.set_brightness(params.get("percent"))
        if action == "change_brightness":
            delta = params.get("delta")
            direction = params.get("direction", 1)
            if isinstance(direction, bool) or not isinstance(direction, (int, float)):
                return ActionResult(
                    ok=False, status=ActionStatus.FAILED,
                    message="Brightness direction must be numeric.",
                    execution_method="validation", failure_reason="invalid_direction",
                )
            if delta is None:
                step = self.brightness.default_step
                signed = step if direction >= 0 else -step
            else:
                if isinstance(delta, bool) or not isinstance(delta, (int, float)):
                    return ActionResult(
                        ok=False, status=ActionStatus.FAILED,
                        message="Brightness change must be a valid number.",
                        execution_method="validation", failure_reason="invalid_delta",
                    )
                signed = abs(delta) if direction >= 0 else -abs(delta)
            return self.brightness.change_brightness(signed)

        if action == "open_directory":
            return self.files.open_directory(params.get("path", ""))
        if action == "open_file":
            return self.files.open_file(params.get("path", ""), confirmed=confirmed)

        if action == "power_action":
            return self.power.request_operation(
                params.get("operation", ""),
                confirmed=confirmed,
            )

        if action == "run_command":
            cmd_name = str(params.get("name", "")).strip().lower()
            if cmd_name in COMMAND_TO_OPERATION:
                return self.power.request_operation(
                    COMMAND_TO_OPERATION[cmd_name],
                    confirmed=confirmed,
                )
            if cmd_name == "cancel_shutdown":
                return self.power.cancel_scheduled_shutdown()
            return self.commands.run(
                params.get("name", ""),
                args=params.get("args"),
                confirmed=confirmed,
            )

        if action == "type_text":
            return self.input.type_text(
                params.get("text", ""),
                press_enter=bool(params.get("press_enter", False)),
            )
        if action == "press_key":
            return self.input.press_key(params.get("key", ""))
        if action == "press_hotkey":
            return self.input.press_hotkey(params.get("keys", ""))
        if action == "scroll":
            return self.input.scroll(
                params.get("direction", "down"),
                clicks=params.get("clicks", 5),
            )
        if action == "click_mouse":
            return self.input.click_mouse(
                button=params.get("button", "left"),
                x=params.get("x"),
                y=params.get("y"),
            )
        if action == "move_mouse":
            return self.input.move_mouse(params.get("x", 0), params.get("y", 0))
        if action == "window_action":
            return self.input.window_action(
                params.get("action", ""),
                name=params.get("name"),
            )
        if action == "move_window_to_monitor":
            return self.input.move_window_to_monitor(
                target=params.get("target", "next"),
                name=params.get("name"),
                maximize=bool(params.get("maximize", False)),
            )
        if action == "list_monitors":
            return self.input.list_monitors()
        if action == "focus_window":
            return self.input.focus_window(params.get("name", ""))

        if action == "notepad_write":
            return self.notepad.write_text(
                params.get("text", ""),
                mode=params.get("mode", "append"),
                open_if_needed=bool(params.get("open_if_needed", True)),
                on_progress=on_progress,
            )
        if action == "notepad_clear":
            return self.notepad.clear_text(
                open_if_needed=bool(params.get("open_if_needed", False)),
                on_progress=on_progress,
            )
        if action == "notepad_select_all":
            return self.notepad.select_all(
                open_if_needed=bool(params.get("open_if_needed", False)),
            )
        if action == "notepad_read":
            return self.notepad.read_text(
                open_if_needed=bool(params.get("open_if_needed", False)),
            )
        if action == "notepad_save":
            return self.notepad.save_as(
                params.get("filename", ""),
                directory=params.get("directory"),
                confirmed=confirmed,
                on_progress=on_progress,
            )
        if action == "youtube_play":
            return self.youtube.play(
                params.get("query", ""),
                artist=params.get("artist"),
                latest=bool(params.get("latest", False)),
                video_id=params.get("video_id"),
                title_hint=str(params.get("title_hint", "")),
                channel_hint=str(params.get("channel_hint", "")),
                on_progress=on_progress,
            )
        if action == "media_control":
            return self.youtube.control_media(params.get("command", ""))
        if action == "browser_navigate":
            url = str(params.get("url", ""))
            ok, method, data = self.browser.navigate(url, reuse_tab=True)
            return ActionResult(
                ok=ok,
                status=ActionStatus.SUCCESS if ok else ActionStatus.FAILED,
                verified=ok and bool(data.get("loaded", True)),
                message=f"Opened {url} in Brave." if ok else method,
                data=data,
                execution_method=method if ok else "brave_navigate",
                failure_reason="" if ok else str(data.get("reason", "navigate_failed")),
            )
        if action == "browser_state":
            st = self.browser.get_state()
            msg = (
                f"Brave is open on '{st.get('title', '')}'."
                if st.get("open")
                else "Brave is not currently open."
            )
            return ActionResult(
                ok=True,
                status=ActionStatus.SUCCESS,
                verified=True,
                message=msg,
                data=st,
                execution_method="brave_state",
            )

        if action == "calculate":
            from core.tools.builtins import safe_calculate
            res = safe_calculate(params.get("expression", ""))
            return ActionResult(ok=res.ok, status=ActionStatus.SUCCESS if res.ok else ActionStatus.FAILED,
                                verified=res.ok, message=res.content, data=res.data, execution_method="ast_calculator")
        if action == "weather":
            from core.tools.builtins import fetch_weather
            res = fetch_weather(params.get("city"))
            return ActionResult(ok=res.ok, status=ActionStatus.SUCCESS if res.ok else ActionStatus.FAILED,
                                verified=res.ok, message=res.content, data=res.data, execution_method="open_meteo")
        if action == "convert_currency":
            from core.tools.builtins import convert_currency
            res = convert_currency(params.get("amount", 1), params.get("from_currency", ""), params.get("to_currency", ""))
            return ActionResult(ok=res.ok, status=ActionStatus.SUCCESS if res.ok else ActionStatus.FAILED,
                                verified=res.ok, message=res.content, data=res.data, execution_method="frankfurter_fx")
        if action == "news":
            from core.tools.builtins import fetch_rss_headlines
            res = fetch_rss_headlines(max_items=config.DIGEST_MAX_HEADLINES)
            return ActionResult(ok=res.ok, status=ActionStatus.SUCCESS if res.ok else ActionStatus.FAILED,
                                verified=res.ok, message=res.content, data=res.data, execution_method="rss_reader")
        if action == "morning_digest":
            from core.digest import generate_morning_digest
            brief = generate_morning_digest(scheduler=self.scheduler)
            return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message=brief, execution_method="morning_digest")
        if action == "memory_remember":
            if self.fact_store is None:
                return ActionResult(ok=False, status=ActionStatus.UNSUPPORTED, message="Long-term memory is disabled.", execution_method="memory")
            if contains_secret(params.get("text", "")):
                return ActionResult(ok=False, status=ActionStatus.UNSUPPORTED, message="I don't store passwords, codes or other secrets.", execution_method="memory", failure_reason="secret_refused")
            fact = self.fact_store.add(params.get("text", ""), category="explicit", source="user")
            if fact is None:
                return ActionResult(ok=False, status=ActionStatus.FAILED, message="Could not save that memory.", execution_method="memory")
            return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message=f"I'll remember that: {fact.text}.", data={"id": fact.id}, execution_method="memory_store")
        if action == "memory_recall":
            if self.fact_store is None:
                return ActionResult(ok=False, status=ActionStatus.UNSUPPORTED, message="Long-term memory is disabled.", execution_method="memory")
            facts = self.fact_store.search(params.get("query", ""), limit=6)
            msg = "Here is what I remember: " + "; ".join(f.text for f in facts) + "." if facts else "I don't have any saved memories yet."
            return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message=msg, data={"count": len(facts)}, execution_method="memory_store")
        if action == "memory_forget":
            if self.fact_store is None:
                return ActionResult(ok=False, status=ActionStatus.UNSUPPORTED, message="Long-term memory is disabled.", execution_method="memory")
            if params.get("query", "").strip().lower() in ("everything", "everything about me", "all", "all memories"):
                if not confirmed:
                    return ActionResult(ok=False, requires_confirmation=True, pending_action=ActionRequest(action, params), message="This permanently deletes everything I remember about you. Say yes or no.", execution_method="permission")
                removed = self.fact_store.clear()
            else:
                removed = self.fact_store.forget(params.get("query", ""))
            msg = f"Removed {removed} memory item(s)." if removed else "I didn't find a matching memory to forget."
            return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message=msg, data={"removed": removed}, execution_method="memory_store")
        if action == "reminder_add":
            if self.scheduler is None:
                return ActionResult(ok=False, status=ActionStatus.UNSUPPORTED, message="Scheduler is disabled.", execution_method="scheduler")
            delay = float(params.get("delay_s", 0))
            msg_txt = str(params.get("message", "")).strip()
            if delay <= 0 or not msg_txt:
                return ActionResult(ok=False, status=ActionStatus.FAILED, message="Please specify when and what to remind you about.", execution_method="scheduler")
            task = self.scheduler.schedule_once(msg_txt, delay)
            return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message=f"Reminder set for {task.next_run_iso}: {task.message}.", data={"id": task.id}, execution_method="scheduler")
        if action == "reminder_list":
            if self.scheduler is None:
                return ActionResult(ok=False, status=ActionStatus.UNSUPPORTED, message="Scheduler is disabled.", execution_method="scheduler")
            tasks = self.scheduler.list_active()
            msg = "Your reminders: " + "; ".join(f"number {t.id}, {t.message} at {t.next_run_iso}" for t in tasks[:5]) + "." if tasks else "You have no active reminders."
            return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message=msg, data={"count": len(tasks)}, execution_method="scheduler")
        if action == "reminder_cancel":
            if self.scheduler is None:
                return ActionResult(ok=False, status=ActionStatus.UNSUPPORTED, message="Scheduler is disabled.", execution_method="scheduler")
            ok = self.scheduler.cancel(int(params.get("id", 0)))
            return ActionResult(ok=ok, status=ActionStatus.SUCCESS if ok else ActionStatus.FAILED, verified=ok, message="Reminder cancelled." if ok else "Could not find an active reminder with that number.", execution_method="scheduler")
        if action == "knowledge_search":
            if self.knowledge_store is None:
                return ActionResult(ok=False, status=ActionStatus.UNSUPPORTED, message="Local knowledge store is disabled.", execution_method="knowledge")
            hits = self.knowledge_store.search(params.get("query", ""), limit=3)
            if not hits:
                return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message="No matching passages found in your indexed documents.", execution_method="knowledge_fts5")
            summary = " ".join(f"From {Path(h.source).name}: {h.content[:140]}" for h in hits[:2])
            return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message=summary, data={"hits": len(hits)}, execution_method="knowledge_fts5")
        if action == "knowledge_index":
            if self.knowledge_store is None:
                return ActionResult(ok=False, status=ActionStatus.UNSUPPORTED, message="Local knowledge store is disabled.", execution_method="knowledge")
            stats = self.knowledge_store.index_directory(params.get("path", ""), max_files=50)
            ok = bool(stats.get("ok"))
            msg = f"Indexed {stats.get('files', 0)} file(s) into {stats.get('chunks', 0)} searchable chunks." if ok else str(stats.get("error", "Indexing failed."))
            return ActionResult(ok=ok, status=ActionStatus.SUCCESS if ok else ActionStatus.FAILED, verified=ok, message=msg, data=stats, execution_method="knowledge_index")
        if action == "skill_list":
            if self.skill_catalog is None:
                return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message="No skills installed.", execution_method="skills")
            skills = self.skill_catalog.load_all()
            msg = "Installed skills: " + ", ".join(s.name for s in skills[:10]) + "." if skills else "No skills are currently installed."
            return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True, message=msg, data={"count": len(skills)}, execution_method="skills")
        if action == "git_status":
            from core.tools.builtins import git_status
            res = git_status()
            return ActionResult(ok=res.ok, status=ActionStatus.SUCCESS if res.ok else ActionStatus.FAILED,
                                verified=res.ok, message=res.content, data=res.data, execution_method="git_readonly")

        if action == "open_url":
            return self.web.open_url(params.get("url", ""))
        if action == "search_in_browser":
            return self.web.search_in_browser(
                params.get("query", ""),
                engine=params.get("engine", "google"),
            )
        if action == "web_search":
            return self.web.search(params.get("query", ""))

        return ActionResult(
            ok=False,
            status=ActionStatus.UNSUPPORTED,
            message=f"Unsupported Windows action: {action}",
            execution_method="dispatch",
            failure_reason="unsupported_action",
        )

    # --- Tasks made of several actions ---

    def _run_steps(self, steps: list, confirmed: bool, on_progress, origin: str,
                   cancel_event, command: str) -> ActionResult:
        """Run actions in order. Stop at the first failure and say what was and was not done."""
        requests = [ActionRequest(str(s.get("action", "")), dict(s.get("params") or {}))
                    for s in steps if isinstance(s, dict)]
        if not requests or len(requests) != len(steps) or len(requests) > 8 or any(
                r.action not in ACTION_SPECS or r.action in ("multi_step", "plan_task") for r in requests):
            return ActionResult(ok=False, message="I could not work out the steps for that.",
                                execution_method="multi_step", failure_reason="invalid_plan")
        log_: list[dict[str, str]] = []
        said: list[str] = []
        verified, partial = True, False

        def _end(ok: bool, message: str, status: ActionStatus | None = None, **extra: Any) -> ActionResult:
            return ActionResult(ok=ok, message=message, status=status, verified=ok and verified,
                                data={"steps": log_}, execution_method="multi_step", **extra)

        for i, request in enumerate(requests):
            if cancel_event is not None and cancel_event.is_set():
                return _end(False, " ".join([*said, "I stopped there, as you asked."]),
                            ActionStatus.PARTIAL if said else ActionStatus.FAILED, failure_reason="cancelled")
            result = self.execute(request, confirmed=confirmed and i == 0, original_command=command,
                                  on_progress=on_progress, origin=origin, cancel_event=cancel_event, nested=True)
            log_.append({"name": request.action, "status": result.status.value, "detail": result.message[:120]})
            if result.requires_confirmation:
                rest = requests[i + 1:]
                pending = result.pending_action or request
                if rest:
                    pending = ActionRequest("multi_step", {"origin": origin, "steps": [
                        {"action": r.action, "params": r.params} for r in (pending, *rest)]})
                asked = _end(False, " ".join([*said, result.message]), ActionStatus.NEEDS_CONFIRMATION,
                             requires_confirmation=True, pending_action=pending)
                if not rest:        # a power question needs its own, stricter answer handling
                    asked.data.update(result.data, done_so_far=" ".join(said))
                return asked
            if not result.ok:
                left = [_describe(r) for r in requests[i + 1:]]
                tail = [f"I did not {' or '.join(left)}."] if left else []
                return _end(False, " ".join([*said, result.message, *tail]),
                            ActionStatus.PARTIAL if said else result.status,
                            failure_reason=f"step {i + 1} ({request.action}): {result.failure_reason}")
            verified = verified and result.verified
            partial = partial or result.status is ActionStatus.PARTIAL
            said.append(result.message)
        return _end(True, " ".join(said), ActionStatus.PARTIAL if partial else ActionStatus.SUCCESS)

    def _plan_and_run(self, text: str, on_progress, cancel_event) -> ActionResult:
        from core.agent import plan_with_model
        if self.llm is None:
            return ActionResult(ok=False, message="The local model is not available.",
                                execution_method="model_plan", failure_reason="no_plan")
        try:
            requests, problem = plan_with_model(text, self.llm)
        except Exception as error:
            requests, problem = [], str(error)
        if not requests:
            return ActionResult(ok=False, message=problem, execution_method="model_plan", failure_reason="no_plan")
        return self._run_steps([{"action": r.action, "params": r.params} for r in requests],
                               False, on_progress, "model", cancel_event, text)

    def _run_skill(self, name: str, user_input: str, on_progress, cancel_event, command: str) -> ActionResult:
        from core.skills import run_skill
        skill = self.skill_catalog.get(name) if self.skill_catalog is not None else None
        if skill is None or not skill.steps:
            return ActionResult(ok=False, message=f"I don't have a skill called {name}.",
                                execution_method="skills", failure_reason="unknown_skill")

        def _step(request: ActionRequest) -> ActionResult:
            if cancel_event is not None and cancel_event.is_set():
                return ActionResult(ok=False, message="I stopped there, as you asked.", failure_reason="cancelled")
            return self.execute(request, original_command=command, on_progress=on_progress,
                                origin="skill", cancel_event=cancel_event, nested=True)

        return run_skill(skill, user_input, _step, llm=self.llm, on_progress=on_progress)

    def _write_generated(self, params: dict[str, Any], on_progress) -> ActionResult:
        if self.llm is None:
            return ActionResult(ok=False, message="The local model is not available to write that.",
                                execution_method="notepad_generated", failure_reason="no_model")
        if on_progress is not None:
            on_progress("Composing…")
        text = self.llm.generate(
            f"Write {params.get('style') or 'one clear paragraph'} about: {params['topic']}",
            system="Reply with only the text itself: no title, no markdown, no comments.")
        return self.notepad.write_text(text, mode="append", open_if_needed=True, on_progress=on_progress)

    def _clear_history(self, confirmed: bool) -> ActionResult:
        if not confirmed:
            return ActionResult(
                ok=False, requires_confirmation=True, pending_action=ActionRequest("history_clear"),
                message="This permanently deletes all saved conversations and task history. Say yes or no.",
                execution_method="permission")
        sessions = self.session_store.clear() if self.session_store is not None else 0
        traces = self.trace_store.clear() if self.trace_store is not None else 0
        if self.llm is not None and hasattr(self.llm, "clear_history"):
            self.llm.clear_history()
        return ActionResult(ok=True, verified=True, execution_method="memory_store",
                            message=f"Deleted {sessions} saved conversations and {traces} task records.",
                            data={"sessions": sessions, "traces": traces})

    def _explain_trace(self, failed: bool) -> ActionResult:
        rows = self.trace_store.recent(10, failed_only=failed) if self.trace_store is not None else []
        rows = [r for r in rows if r["action"] != "trace_explain"]
        if not rows:
            return ActionResult(ok=True, verified=True, execution_method="trace_store",
                                message="I have no failed tasks on record." if failed else "I have no tasks on record.")
        row = rows[0]
        message = f"The last {'failed ' if failed else ''}task was {row['action'].replace('_', ' ')}. {row['output']}"
        return ActionResult(ok=True, verified=True, message=message, data={"trace_id": row["id"]},
                            execution_method="trace_store")

    @staticmethod
    def _log_action(action: str | None, params: dict[str, Any],
                    original_command: str, transcription: str,
                    result: ActionResult, started: float) -> None:
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "original_command": redact_request(original_command, params)[:160],
            "transcription": redact_request(transcription, params)[:160],
            "parsed_action": action,
            "validated_params": _sanitize_params(params),
            "execution_method": result.execution_method,
            "status": result.status.value if result.status else ("SUCCESS" if result.ok else "FAILED"),
            "verified": result.verified,
            "failure_reason": result.failure_reason,
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
        }
        level = logging.INFO if result.ok or result.requires_confirmation else logging.WARNING
        action_log.log(level, "ACTION %s", json.dumps(record, ensure_ascii=False))


class ActionSession(QThread):
    """Runs one Windows control action off the PySide6 GUI thread."""

    completed = Signal(object)  # ActionResult
    progress = Signal(str)      # non-blocking progress caption
    failed = Signal(str)

    def __init__(self, controller: WindowsController, request: ActionRequest,
                 confirmed: bool = False, original_command: str = "",
                 transcription: str = "", parent: QObject | None = None,
                 origin: str = "user") -> None:
        super().__init__(parent)
        self.origin = origin
        self.controller = controller
        self.request = request
        self.confirmed = confirmed
        self.original_command = original_command
        self.transcription = transcription
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()

    def _emit_progress(self, message: str) -> None:
        if not self._cancelled.is_set() and message:
            self.progress.emit(message)

    def run(self) -> None:
        try:
            if self._cancelled.is_set():
                return
            result = self.controller.execute(
                self.request,
                confirmed=self.confirmed,
                original_command=self.original_command,
                transcription=self.transcription,
                on_progress=self._emit_progress,
                origin=self.origin,
                cancel_event=self._cancelled,
            )
            if not self._cancelled.is_set():
                self.completed.emit(result)
        except Exception as error:
            log.exception("Windows action failed")
            if not self._cancelled.is_set():
                self.failed.emit(f"Windows action failed: {error}")
