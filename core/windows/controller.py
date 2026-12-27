"""Unified Windows controller, strict verification logging, and intent router."""

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any

from PySide6.QtCore import QObject, QThread, Signal

import config
from core.web import WebController, resolve_site_url
from core.windows.apps import AppManager
from core.windows.commands import CommandRunner
from core.windows.files import FileManager
from core.windows.input import InputController
from core.windows.models import ActionRequest, ActionResult, ActionStatus
from core.windows.system import BrightnessController, VolumeController

log = logging.getLogger("jarvis")
action_log = logging.getLogger("jarvis.actions")

ALLOWED_ACTIONS = frozenset({
    "open_app",
    "close_app",
    "is_app_running",
    "get_volume",
    "set_volume",
    "change_volume",
    "mute",
    "unmute",
    "get_brightness",
    "set_brightness",
    "change_brightness",
    "open_directory",
    "open_file",
    "run_command",
    "type_text",
    "press_key",
    "press_hotkey",
    "scroll",
    "click_mouse",
    "move_mouse",
    "window_action",
    "focus_window",
    "open_url",
    "search_in_browser",
    "web_search",
})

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
    cleaned = re.sub(r"(?:[\s,]+(?:please|jarvis|now))+$", "", cleaned)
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


def parse_direct_command(text: str) -> ActionRequest | None:
    """Deterministically match common spoken Windows commands and variations."""
    if not isinstance(text, str):
        return None
    cleaned = _strip_lead_in(text)
    if not cleaned:
        return None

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
        r"(?:increase|raise|turn up|boost)(?: the| my)? (?:volume|sound)(?: by (.+))?",
        cleaned,
    ):
        if m.group(1) is None:
            return ActionRequest("change_volume", {"direction": 1, "delta": None})
        val = _parse_number_token(m.group(1))
        if val is not None:
            return ActionRequest("change_volume", {"direction": 1, "delta": val})
    if m := re.fullmatch(
        r"(?:decrease|lower|turn down|reduce)(?: the| my)? (?:volume|sound)(?: by (.+))?",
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
    if re.fullmatch(r"(?:check|show|what is|what's)(?: the| my)? battery(?: status| level| percentage)?", cleaned):
        return ActionRequest("run_command", {"name": "battery_status"})
    if re.fullmatch(r"(?:check|show)(?: the| my)? (?:disk space|free space|storage)", cleaned):
        return ActionRequest("run_command", {"name": "disk_space"})
    if re.fullmatch(r"(?:check|show|what is|what's)(?: the| my)? ip(?: address)?", cleaned):
        return ActionRequest("run_command", {"name": "ip_address"})
    if re.fullmatch(r"(?:show|check|get)(?: the| my)? system info(?:rmation)?", cleaned):
        return ActionRequest("run_command", {"name": "system_info"})
    if re.fullmatch(
        r"lock(?: (?:the|my|this))? (?:(?:windows )?screen|computer|pc|laptop|windows|workstation|system|device|desktop|display|monitor)",
        cleaned,
    ):
        return ActionRequest("run_command", {"name": "lock_screen"})
    if re.fullmatch(
        r"(?:sleep|go to sleep|sleep(?: (?:the|my|this))? (?:pc|computer|laptop|system|device)|put(?: (?:the|my|this))? (?:pc|computer|laptop|system|device) to sleep)",
        cleaned,
    ):
        return ActionRequest("run_command", {"name": "sleep_pc"})
    if re.fullmatch(
        r"(?:restart|reboot)(?: (?:(?:the|my|this) )?(?:pc|computer|laptop|windows|system))?",
        cleaned,
    ):
        return ActionRequest("run_command", {"name": "restart_pc"})
    if re.fullmatch(
        r"(?:shut\s?down(?: (?:(?:the|my|this) )?(?:pc|computer|laptop|windows|system))?|(?:power|turn) off(?: (?:the|my|this))? (?:pc|computer|laptop|windows|system))",
        cleaned,
    ):
        return ActionRequest("run_command", {"name": "shutdown_pc"})
    if cleaned in ("cancel shutdown", "abort shutdown", "cancel restart", "abort restart"):
        return ActionRequest("run_command", {"name": "cancel_shutdown"})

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
    if cleaned in ("minimize window", "minimise window", "minimize this window", "minimize"):
        return ActionRequest("window_action", {"action": "minimize"})
    if cleaned in ("maximize window", "maximise window", "maximize this window", "maximize"):
        return ActionRequest("window_action", {"action": "maximize"})
    if cleaned in ("restore window", "unmaximize", "restore"):
        return ActionRequest("window_action", {"action": "restore"})
    if cleaned in ("close window", "close this window", "close active window"):
        return ActionRequest("window_action", {"action": "close"})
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
    if m := re.fullmatch(r"(?:open|go to|visit)(?: the)?(?: website| site)? (.+)", cleaned):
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
        if target in ("file explorer", "windows explorer", "explorer"):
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
    if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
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
    return ActionRequest(action=action, params=dict(params))


class WindowsController:
    """Facade enforcing Request -> Validate -> Execute -> Verify -> Report + logging."""

    def __init__(self, apps: AppManager | None = None,
                 volume: VolumeController | None = None,
                 brightness: BrightnessController | None = None,
                 files: FileManager | None = None,
                 commands: CommandRunner | None = None,
                 input_ctrl: InputController | None = None,
                 web: WebController | None = None) -> None:
        self.apps = apps or AppManager()
        self.volume = volume or VolumeController()
        self.brightness = brightness or BrightnessController()
        self.files = files or FileManager()
        self.commands = commands or CommandRunner()
        self.input = input_ctrl or InputController()
        self.web = web or WebController()

    def execute(self, request: ActionRequest, confirmed: bool = False,
                original_command: str = "", transcription: str = "") -> ActionResult:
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
        result = self._dispatch(action, params, confirmed)
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        result = ActionResult(
            ok=result.ok,
            message=result.message,
            data=result.data,
            requires_confirmation=result.requires_confirmation,
            pending_action=result.pending_action,
            status=result.status,
            verified=result.verified,
            execution_method=result.execution_method or action,
            failure_reason=result.failure_reason,
            duration_ms=duration_ms,
        )
        self._log_action(action, params, original_command, transcription, result, t0)
        return result

    def _dispatch(self, action: str, params: dict[str, Any],
                  confirmed: bool) -> ActionResult:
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

        if action == "run_command":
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
            return self.input.window_action(params.get("action", ""))
        if action == "focus_window":
            return self.input.focus_window(params.get("name", ""))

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

    @staticmethod
    def _log_action(action: str | None, params: dict[str, Any],
                    original_command: str, transcription: str,
                    result: ActionResult, started: float) -> None:
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "original_command": original_command[:160],
            "transcription": transcription[:160],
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
    failed = Signal(str)

    def __init__(self, controller: WindowsController, request: ActionRequest,
                 confirmed: bool = False, original_command: str = "",
                 transcription: str = "", parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.request = request
        self.confirmed = confirmed
        self.original_command = original_command
        self.transcription = transcription
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        try:
            if self._cancelled.is_set():
                return
            result = self.controller.execute(
                self.request,
                confirmed=self.confirmed,
                original_command=self.original_command,
                transcription=self.transcription,
            )
            if not self._cancelled.is_set():
                self.completed.emit(result)
        except Exception as error:
            log.exception("Windows action failed")
            if not self._cancelled.is_set():
                self.failed.emit(f"Windows action failed: {error}")
