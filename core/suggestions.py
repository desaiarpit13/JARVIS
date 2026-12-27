"""Fast, context-aware follow-up suggestions after JARVIS completes an action."""

import re
from typing import Any

from core.windows.models import ActionRequest, ActionResult


def _battery_percent(message: str) -> tuple[int | None, bool]:
    m = re.search(r"(\d{1,3})\s*%", message or "")
    pct = int(m.group(1)) if m else None
    charging = "charging" in (message or "").lower()
    return pct, charging


class SuggestionEngine:
    """Produces brief, non-repetitive next-step suggestions for completed actions."""

    def __init__(self) -> None:
        self._last_choice: dict[str, int] = {}

    def _pick(self, key: str, options: tuple[str, ...]) -> str:
        if not options:
            return ""
        idx = self._last_choice.get(key, -1) + 1
        idx %= len(options)
        self._last_choice[key] = idx
        return options[idx]

    def for_action(self, request: ActionRequest | None, result: ActionResult) -> str:
        """Return one concise follow-up suggestion, or empty string if none fits."""
        if request is None or not result.ok or result.requires_confirmation:
            return ""
        action = request.action
        params: dict[str, Any] = request.params or {}
        data: dict[str, Any] = result.data or {}

        # --- Apps ---
        if action == "open_app":
            app = str(data.get("app") or params.get("name") or "").lower()
            if any(k in app for k in ("chrome", "brave", "edge", "firefox", "browser")):
                return self._pick("open_browser", (
                    "Want me to open a website or search something?",
                    "Let me know if you want to search Google or YouTube.",
                ))
            if any(k in app for k in ("notepad",)):
                return self._pick("open_notepad", (
                    "Say write or type followed by what you want me to enter in Notepad.",
                    "I can write, clear, or save text in Notepad whenever you're ready.",
                ))
            if any(k in app for k in ("word", "code", "vscode", "editor")):
                return self._pick("open_editor", (
                    "Want me to type something into it?",
                    "Let me know when you're ready to type or save.",
                ))
            if "calc" in app:
                return "Need me to type a calculation?"
            if any(k in app for k in ("spotify", "vlc", "music", "media")):
                return "Want me to play, pause, or adjust the volume?"
            if "explorer" in app or "file" in app:
                return "Want me to open a specific folder or file?"
            if any(k in app for k in ("cmd", "powershell", "terminal")):
                return "Want me to type a command for you?"
            if "settings" in app:
                return "Need help finding a setting on screen?"
            return self._pick("open_app", (
                "Want me to maximize it or type something?",
                "Let me know if you want to switch to it or read the screen.",
            ))

        if action == "close_app":
            if data.get("was_running") is False:
                return "Want me to open it instead?"
            return self._pick("close_app", (
                "Want me to switch to another window?",
                "Need me to open something else?",
            ))

        if action == "is_app_running":
            name = str(params.get("name") or "it")
            if data.get("running"):
                return f"Want me to switch to {name} or close it?"
            return f"Want me to open {name}?"

        # --- Volume & brightness ---
        if action in ("set_volume", "change_volume", "get_volume"):
            vol = data.get("volume")
            muted = data.get("muted", False)
            if muted:
                return "Say unmute whenever you want sound back."
            if isinstance(vol, (int, float)):
                if vol == 0:
                    return "Want me to unmute or raise it later?"
                if vol >= 80:
                    return "That's fairly loud — tell me if you want it lower."
                if vol <= 20:
                    return "Want me to raise it a bit or mute it?"
            return self._pick("volume", (
                "Want me to mute it or adjust brightness too?",
                "Let me know if you want it louder or quieter.",
            ))

        if action == "mute":
            return "Say unmute when you want sound back."
        if action == "unmute":
            return "Want me to adjust the volume level?"

        if action in ("set_brightness", "change_brightness", "get_brightness"):
            br = data.get("brightness")
            if isinstance(br, (int, float)):
                if br >= 85:
                    return "That's quite bright — let me know if you want to dim it."
                if br <= 20:
                    return "Want me to turn it up a bit if it's too dim?"
            return self._pick("brightness", (
                "Want me to dim or brighten it further?",
                "Need me to adjust the volume too?",
            ))

        # --- Files & folders ---
        if action == "open_directory":
            return "Want me to open a file inside or read what's on screen?"
        if action == "open_file":
            return "Want me to read the screen or maximize the window?"

        # --- Real Notepad & YouTube actions (report honestly without misleading prompts) ---
        if action in ("notepad_write", "notepad_clear", "notepad_select_all",
                      "notepad_save", "notepad_read", "youtube_play",
                      "media_control", "browser_navigate", "browser_state"):
            return ""

        # --- Power operations ---
        if action == "power_action":
            return ""

        # --- Approved system commands ---
        if action == "run_command":
            cmd = str(params.get("name") or "").lower()
            if cmd in ("lock_screen", "sleep_pc", "hibernate_pc", "restart_pc", "shutdown_pc", "cancel_shutdown"):
                return ""
            if cmd == "battery_status":
                pct, charging = _battery_percent(result.message)
                if pct is not None and pct <= 25 and not charging:
                    return "Battery is low — plug in your charger, or say dim the screen."
                if pct is not None and pct >= 95 and charging:
                    return "It's almost full — you can unplug soon."
                return "Want me to check disk space or lower brightness to save power?"
            if cmd == "disk_space":
                return "Want me to open File Explorer to check your folders?"
            if cmd == "date_time":
                return "Need anything else?"
            if cmd in ("ip_address", "system_info"):
                return "Want me to copy that or check anything else?"
            return ""

        # --- Keyboard, mouse & window controls ---
        if action == "type_text":
            if params.get("press_enter"):
                return "Want me to type anything else or read the screen?"
            return self._pick("type_text", (
                "Want me to press Enter or save it?",
                "Let me know if you want to type more or hit Enter.",
            ))

        if action == "press_hotkey":
            keys = str(params.get("keys") or "").lower()
            if "ctrl+c" in keys or "ctrl c" in keys:
                return "Want me to switch windows and paste it?"
            if "ctrl+s" in keys or "ctrl s" in keys:
                return "Saved — want me to keep working or close the window?"
            if "ctrl+t" in keys or "ctrl t" in keys:
                return "Want me to open a website or search something?"
            if "ctrl+w" in keys or "ctrl w" in keys:
                return "Want me to reopen the tab or scroll?"
            return ""

        if action == "press_key":
            key = str(params.get("key") or "").lower()
            if key in ("play pause", "next track", "previous track"):
                return "Want me to adjust the volume or skip again?"
            return ""

        if action == "window_action":
            act = str(params.get("action") or "").lower()
            if act in ("minimize", "show_desktop", "close"):
                return "Want me to switch to another app or open something?"
            if act in ("maximize", "fullscreen", "full_screen"):
                return "Want me to move it to another screen or scroll?"
            return ""

        if action == "move_window_to_monitor":
            return "Want me to maximize it there or move another window?"

        if action == "focus_window":
            return "Want me to maximize it or move it to another screen?"

        if action == "scroll":
            return self._pick("scroll", (
                "Want me to scroll more or read the screen?",
                "Let me know if you want me to click something.",
            ))

        # --- Web ---
        if action == "open_url":
            url = str(data.get("url") or params.get("url") or "").lower()
            if "youtube" in url:
                return "Want me to search YouTube for a video?"
            return "Want me to scroll or search for something?"

        if action == "search_in_browser":
            return "Want me to scroll through the results or read the screen?"

        return ""

    def for_vision(self, vision_action_name: str, ok: bool,
                   requires_confirmation: bool) -> str:
        """Return a brief follow-up suggestion after a vision operation."""
        if not ok or requires_confirmation:
            return ""
        if vision_action_name in ("describe_screen", "read_screen"):
            return "Want me to help navigate this window or click something?"
        if vision_action_name == "find_element":
            return "Want me to click it for you?"
        if vision_action_name == "navigate_help":
            return "Tell me which button or control to click."
        return ""
