"""The one catalogue of everything JARVIS can do.

Every action, whoever asks for it (the user, the model, or a skill), is looked up here
before it runs. An entry says what arguments it takes, what kind of permission it needs,
how long it may take, and how its result is checked. ``WindowsController.execute`` is the
only place that runs them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from core.tools.schema import validate_args


class Permission(Enum):
    READ = "read"           # looks at something, changes nothing
    CONTROL = "control"     # reversible desktop control: windows, volume, typing on screen
    NETWORK = "network"     # sends a query to the internet
    WRITE = "write"         # creates, changes or deletes stored files or data
    SYSTEM = "system"       # power and session state


# Who asked. Text produced by a model or stored in a skill is less trustworthy than the
# user's own words, so it needs a spoken "yes" for anything in these classes.
CONFIRM_FOR_ORIGIN: dict[str, frozenset[Permission]] = {
    "user": frozenset(),
    "model": frozenset({Permission.WRITE, Permission.SYSTEM}),
    "skill": frozenset({Permission.WRITE, Permission.SYSTEM}),
}


@dataclass(frozen=True)
class ActionSpec:
    name: str
    description: str
    permission: Permission
    schema: dict[str, Any] = field(default_factory=dict)
    timeout_s: float = 20.0
    verification: str = ""      # how the result is checked; empty = cannot be observed

    def validate(self, params: Any) -> tuple[dict[str, Any], str]:
        return validate_args(self.schema, params)


def _p(kind: str, description: str = "", **extra: Any) -> dict[str, Any]:
    return {"type": kind, "description": description, **extra}


ACTION_SPECS: dict[str, ActionSpec] = {}


def _add(name: str, permission: Permission, description: str,
         params: dict[str, dict[str, Any]] | None = None, required: tuple[str, ...] = (),
         timeout_s: float = 20.0, verification: str = "") -> None:
    ACTION_SPECS[name] = ActionSpec(
        name, description, permission,
        {"type": "object", "properties": params or {}, "required": list(required)},
        timeout_s, verification)


_R, _C, _N, _W, _S = (Permission.READ, Permission.CONTROL, Permission.NETWORK,
                      Permission.WRITE, Permission.SYSTEM)
_STR, _INT, _NUM, _BOOL = _p("string"), _p("integer"), _p("number"), _p("boolean")
_CHANGE = {"direction": _p("number", "1 for up, -1 for down"), "delta": _p("number", "percentage points")}

# Applications and windows
_add("open_app", _C, "Open an installed application, or focus it if open.", {"name": _STR}, ("name",),
     30, "a window of the app is visible")
_add("close_app", _C, "Ask an application to close.", {"name": _STR}, ("name",), 20, "its windows are gone")
_add("is_app_running", _R, "Check whether an application is running.", {"name": _STR}, ("name",), 10, "process list")
_add("window_action", _C, "Minimize, maximize, restore, close or switch a window.",
     {"action": _STR, "name": _STR}, ("action",), 10, "window state read back")
_add("focus_window", _C, "Bring a window to the front.", {"name": _STR}, ("name",), 10, "foreground window")
_add("move_window_to_monitor", _C, "Move a window to another monitor.",
     {"target": _p("string"), "name": _STR, "maximize": _BOOL}, (), 10, "window position read back")
_add("list_monitors", _R, "List connected monitors.", timeout_s=5, verification="Windows monitor list")

# Sound and screen
_add("get_volume", _R, "Read the speaker volume.", timeout_s=5, verification="Core Audio")
_add("set_volume", _C, "Set the speaker volume.", {"percent": _NUM}, ("percent",), 5, "volume read back")
_add("change_volume", _C, "Raise or lower the volume.", _CHANGE, (), 5, "volume read back")
_add("mute", _C, "Mute the speakers.", timeout_s=5, verification="mute state read back")
_add("unmute", _C, "Unmute the speakers.", timeout_s=5, verification="mute state read back")
_add("get_brightness", _R, "Read the screen brightness.", timeout_s=12, verification="WMI")
_add("set_brightness", _C, "Set the screen brightness.", {"percent": _NUM}, ("percent",), 20, "brightness read back")
_add("change_brightness", _C, "Raise or lower the brightness.", _CHANGE, (), 20, "brightness read back")

# Keyboard and mouse: Windows accepts the input, but its effect cannot be observed
_add("type_text", _C, "Type into the active window.", {"text": _STR, "press_enter": _BOOL}, ("text",), 60)
_add("press_key", _C, "Press one key.", {"key": _STR}, ("key",), 5)
_add("press_hotkey", _C, "Press a key combination.", {"keys": _STR}, ("keys",), 5)
_add("scroll", _C, "Scroll the active window.", {"direction": _STR, "clicks": _INT}, (), 5)
_add("click_mouse", _C, "Click the mouse.", {"button": _STR, "x": _INT, "y": _INT}, (), 5)
_add("move_mouse", _C, "Move the mouse pointer.", {"x": _INT, "y": _INT}, ("x", "y"), 5)

# Files
_add("open_directory", _C, "Open a folder.", {"path": _STR}, ("path",), 15)
_add("open_file", _C, "Open a file in its usual application.", {"path": _STR}, ("path",), 15)
_add("search_files", _R, "Find files by name in the user's own folders.",
     {"query": _STR, "folder": _STR}, ("query",), 12, "files exist on disk")

# System
_add("run_command", _R, "Run one approved read-only system command.",
     {"name": _STR, "args": _p("object")}, ("name",), 30, "command exit status")
_add("power_action", _S, "Lock, sleep, hibernate, restart or shut down.",
     {"operation": _STR}, ("operation",), 30, "Windows accepted the request")
_add("system_status", _R, "Report processor, memory, disk and battery state.", timeout_s=10,
     verification="Windows counters")

# Notepad
_WRITE = {"text": _STR, "mode": _p("string", enum=["append", "newline", "replace"]), "open_if_needed": _BOOL}
_add("notepad_write", _C, "Write text in Notepad.", _WRITE, ("text",), 60, "document text read back")
_add("notepad_write_generated", _C, "Compose text about a topic and write it in Notepad.",
     {"topic": _STR, "style": _STR}, ("topic",), 180, "document text read back")
_add("notepad_clear", _C, "Clear the Notepad document.", {"open_if_needed": _BOOL}, (), 30, "document text read back")
_add("notepad_select_all", _C, "Select all text in Notepad.", {"open_if_needed": _BOOL}, (), 30)
_add("notepad_save", _W, "Save the Notepad document as a file.",
     {"filename": _STR, "directory": _STR}, ("filename",), 45, "file changed on disk")
_add("notepad_read", _R, "Read the Notepad document.", {"open_if_needed": _BOOL}, (), 30, "document text")

# Browser and media
_add("youtube_play", _N, "Find a song or video on YouTube and play it in Brave.",
     {"query": _STR, "artist": _STR, "latest": _BOOL, "video_id": _STR,
      "title_hint": _STR, "channel_hint": _STR}, ("query",), 75, "Windows reports that title playing")
_add("media_control", _C, "Pause, resume, stop, or skip what is playing.",
     {"command": _p("string", enum=["pause", "resume", "stop", "next", "previous"])}, ("command",), 25,
     "playback state read back")
_add("browser_navigate", _N, "Open a web address in Brave.", {"url": _STR}, ("url",), 40, "page title changed")
_add("browser_state", _R, "Describe the open Brave page.", timeout_s=10, verification="window title")
_add("open_url", _N, "Open a website in the default browser.", {"url": _STR}, ("url",), 15)
_add("search_in_browser", _N, "Show search results in the browser.",
     {"query": _STR, "engine": _STR}, ("query",), 15)
_add("web_search", _N, "Search the web and read the results.", {"query": _STR}, ("query",), 25, "results received")
_add("read_webpage", _N, "Read the text of a web page.", {"url": _STR}, ("url",), 25, "page received")

# Information
_add("calculate", _R, "Work out an arithmetic expression.", {"expression": _STR}, ("expression",), 5, "computed locally")
_add("weather", _N, "Current weather for a city.", {"city": _STR}, (), 25, "data received")
_add("convert_currency", _N, "Convert between currencies.",
     {"amount": _NUM, "from_currency": _STR, "to_currency": _STR}, ("amount", "from_currency", "to_currency"),
     25, "data received")
_add("news", _N, "Read the top headlines.", timeout_s=40, verification="data received")
_add("morning_digest", _N, "Weather, headlines and reminders.", timeout_s=60, verification="data received")
_add("git_status", _R, "Show the state of the JARVIS repository.", timeout_s=15, verification="git output")

# Memory, reminders, documents, skills
_add("memory_remember", _W, "Remember a fact for later.", {"text": _STR}, ("text",), 5, "stored row")
_add("memory_recall", _R, "Say what is remembered.", {"query": _STR}, (), 5, "stored rows")
_add("memory_forget", _W, "Delete remembered facts.", {"query": _STR}, ("query",), 5, "rows removed")
_add("history_clear", _W, "Delete saved conversations and task history.", timeout_s=10, verification="rows removed")
_add("trace_explain", _R, "Explain what happened in the last task, or the last failure.",
     {"failed": _BOOL}, (), 5, "stored trace")
_add("reminder_add", _W, "Set a reminder.", {"delay_s": _NUM, "message": _STR}, ("delay_s", "message"), 5, "stored row")
_add("reminder_list", _R, "List reminders.", timeout_s=5, verification="stored rows")
_add("reminder_cancel", _W, "Cancel a reminder.", {"id": _INT}, ("id",), 5, "row updated")
_add("knowledge_search", _R, "Search indexed documents.", {"query": _STR}, ("query",), 20, "stored passages")
_add("knowledge_index", _W, "Index a folder of documents.", {"path": _STR}, ("path",), 180, "stored passages")
_add("skill_list", _R, "List skills.", timeout_s=5, verification="skill files")
_add("skill_run", _C, "Run a skill by name.", {"name": _STR, "input": _STR}, ("name",), 300, "each step checked")
_add("multi_step", _C, "Run several actions in order.",
     {"steps": _p("array"), "origin": _p("string", enum=["user", "model"])}, ("steps",), 600, "each step checked")
_add("plan_task", _C, "Ask the local model to break a request into steps, then run them.",
     {"request": _STR}, ("request",), 600, "each step checked")

# A model may not start these by itself: they run other actions.
COMPOSITE_ACTIONS = frozenset({"multi_step", "skill_run", "plan_task"})
NOT_FOR_MODEL = COMPOSITE_ACTIONS | {"history_clear", "read_webpage", "trace_explain"}
