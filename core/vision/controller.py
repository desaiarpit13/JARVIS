"""Vision controller facade, deterministic intent parser, and Qt worker."""

import logging
import re
import threading

from PySide6.QtCore import QObject, QThread, Signal

import config
from core.vision.analyzer import StructuredOllamaVisionBackend, build_screen_context
from core.vision.capture import ScreenCapturer
from core.vision.models import (
    OcrResult,
    ScreenContext,
    UiSnapshot,
    VisionAction,
    VisionCancelledError,
    VisionError,
    VisionResult,
)
from core.vision.navigation import (
    describe_find,
    describe_window_navigation,
    safe_activate_element,
)
from core.vision.ocr import WindowsOcrEngine
from core.vision.uia import WindowsUiAutomation

log = logging.getLogger("jarvis")

_CONTROL_TYPE_MAP = {
    "button": "Button",
    "tab": "TabItem",
    "menu": "MenuItem",
    "checkbox": "CheckBox",
    "check box": "CheckBox",
    "field": "Edit",
    "text box": "Edit",
    "textbox": "Edit",
    "input": "Edit",
    "link": "Hyperlink",
}


def _clean(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text.strip().lower()).rstrip(".!?")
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
    return cleaned.strip(" ,")


def parse_vision_command(text: str) -> VisionAction | None:
    """Deterministically match user-initiated screen vision voice requests."""
    if not isinstance(text, str):
        return None
    cleaned = _clean(text)
    if not cleaned:
        return None

    if re.fullmatch(r"(?:read|extract)(?: the)?(?: text| error| errors| message| dialog)? (?:on|from)(?: my| the)? screen", cleaned):
        return VisionAction("read_screen", {"question": text.strip()})
    if cleaned in (
        "read screen", "read my screen", "read the screen",
        "read error", "read the error", "ocr screen",
    ):
        return VisionAction("read_screen", {"question": text.strip()})

    if cleaned in (
        "what is on my screen", "what's on my screen", "whats on my screen",
        "describe my screen", "describe the screen", "analyze my screen",
        "analyse my screen", "look at my screen", "capture screen",
        "take a screenshot", "inspect my screen", "explain my screen",
    ):
        return VisionAction("describe_screen", {"question": text.strip()})

    if cleaned in (
        "help me navigate this window", "navigate this window",
        "help navigate this window", "what can i click",
        "list buttons", "list controls", "show ui elements",
        "show controls on screen",
    ):
        return VisionAction("navigate_help")

    if m := re.fullmatch(
        r"(?:where is|find|locate)(?: the)? (.+?)(?: (button|tab|menu|checkbox|check box|field|text box|textbox|input|link))?",
        cleaned,
    ):
        query = m.group(1).strip()
        ctype_raw = m.group(2)
        # Avoid hijacking generic non-screen requests if empty.
        if query and query not in ("my", "the"):
            # Only treat "find/locate/where is" as screen vision for UI-like queries
            # or explicit control types / "settings" / "on screen".
            on_screen = bool(re.search(r"\b(?:on|in)(?: my| the)? (?:screen|window)\b$", query))
            if on_screen:
                query = re.sub(r"\s+(?:on|in)(?: my| the)? (?:screen|window)$", "", query).strip()
            if ctype_raw or on_screen or cleaned.startswith("where is") or "settings" in query:
                params = {"query": query}
                if ctype_raw:
                    params["control_type"] = _CONTROL_TYPE_MAP[ctype_raw]
                return VisionAction("find_element", params)

    if m := re.fullmatch(
        r"click(?: the)? (.+?) (button|tab|menu|checkbox|check box|link)",
        cleaned,
    ):
        return VisionAction(
            "activate_element",
            {
                "query": m.group(1).strip(),
                "control_type": _CONTROL_TYPE_MAP[m.group(2)],
            },
        )

    return None


class VisionController:
    """Orchestrates capture -> OCR + UIA -> redaction -> analysis/navigation."""

    def __init__(self, capturer: ScreenCapturer | None = None,
                 ocr: WindowsOcrEngine | None = None,
                 uia: WindowsUiAutomation | None = None,
                 backend=None,
                 ollama_client=None) -> None:
        self.capturer = capturer or ScreenCapturer()
        self.ocr = ocr or WindowsOcrEngine()
        self.uia = uia or WindowsUiAutomation()
        self.backend = backend or StructuredOllamaVisionBackend(ollama_client=ollama_client)

    def build_context(self, window_hwnd: int | None = None,
                      title_substring: str | None = None,
                      monitor_index: int | None = None,
                      cancel_event: threading.Event | None = None) -> tuple[ScreenContext, list[str]]:
        """Capture once in memory, run OCR + UIA, redact, and clear pixel buffer."""
        warnings: list[str] = []
        image = None
        try:
            if window_hwnd is not None or title_substring:
                image = self.capturer.capture_window(
                    hwnd=window_hwnd,
                    title_substring=title_substring,
                    cancel_event=cancel_event,
                )
            elif monitor_index is not None:
                image = self.capturer.capture_monitor(
                    monitor_index, cancel_event=cancel_event
                )
            else:
                image = self.capturer.capture_primary(cancel_event=cancel_event)

            # Run UI Automation (graceful fallback if unavailable on this window).
            try:
                fg = None if window_hwnd else self.capturer.get_foreground_window()
                target_hwnd = window_hwnd or (fg.hwnd if fg is not None else None)
                ui = self.uia.inspect_window(hwnd=target_hwnd, cancel_event=cancel_event)
            except VisionCancelledError:
                raise
            except VisionError as error:
                warnings.append(f"UI Automation unavailable: {error}")
                ui = UiSnapshot(window_title=image.window_title, window_hwnd=0, elements=())

            # Run OCR (graceful fallback if blank/unreadable).
            try:
                ocr = self.ocr.extract_text(image, cancel_event=cancel_event)
            except VisionCancelledError:
                raise
            except VisionError as error:
                warnings.append(f"OCR unavailable: {error}")
                ocr = OcrResult(text="", lines=())

            context = build_screen_context(image, ocr, ui)
            return context, warnings
        finally:
            if image is not None:
                image.clear()

    def execute(self, action: VisionAction, confirmed: bool = False,
                cancel_event: threading.Event | None = None) -> VisionResult:
        if not isinstance(action, VisionAction):
            return VisionResult(ok=False, message="Invalid vision request.")
        params = action.params or {}
        try:
            context, warnings = self.build_context(
                window_hwnd=params.get("hwnd"),
                title_substring=params.get("window_title"),
                monitor_index=params.get("monitor_index"),
                cancel_event=cancel_event,
            )

            if action.action == "read_screen":
                if not context.ocr.text.strip():
                    msg = "No readable text was detected on the screen."
                    if warnings:
                        msg += f" ({'; '.join(warnings)})"
                    return VisionResult(ok=False, message=msg, data={"warnings": warnings})
                if "error" in str(params.get("question", "")).lower():
                    answer = self.backend.analyze(
                        context, str(params.get("question", "Read any error on my screen."))
                    )
                    return VisionResult(
                        ok=True, message=answer,
                        data={"ocr_text": context.ocr.text, "warnings": warnings,
                              "redacted": context.redacted_count},
                    )
                text = " ".join(line.text for line in context.ocr.lines)
                if len(text) > 360:
                    text = text[:357] + "..."
                return VisionResult(
                    ok=True,
                    message=text,
                    data={"ocr_text": context.ocr.text, "warnings": warnings,
                          "redacted": context.redacted_count},
                )

            if action.action == "describe_screen":
                answer = self.backend.analyze(
                    context, str(params.get("question", "Describe what is on my screen."))
                )
                return VisionResult(
                    ok=True,
                    message=answer,
                    data={"window_title": context.window_title,
                          "uia_count": len(context.ui.elements),
                          "ocr_lines": len(context.ocr.lines),
                          "warnings": warnings,
                          "redacted": context.redacted_count},
                )

            if action.action == "navigate_help":
                return describe_window_navigation(context)

            if action.action == "find_element":
                return describe_find(
                    str(params.get("query", "")),
                    context,
                    control_type=params.get("control_type"),
                )

            if action.action == "activate_element":
                return safe_activate_element(
                    str(params.get("query", "")),
                    context,
                    self.uia,
                    control_type=params.get("control_type"),
                    hwnd=params.get("hwnd"),
                    confirmed=confirmed,
                    cancel_event=cancel_event,
                )

            return VisionResult(ok=False, message=f"Unsupported vision action: {action.action}")

        except VisionCancelledError:
            return VisionResult(
                ok=False, message="Screen analysis cancelled.", cancelled=True
            )
        except VisionError as error:
            return VisionResult(ok=False, message=str(error))
        except Exception as error:
            log.exception("Vision operation failed")
            return VisionResult(ok=False, message=f"Vision failed: {error}")


class VisionSession(QThread):
    """Runs one user-initiated vision request off the PySide6 GUI thread."""

    completed = Signal(object)  # VisionResult
    failed = Signal(str)

    def __init__(self, controller: VisionController, action: VisionAction,
                 confirmed: bool = False, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.action = action
        self.confirmed = confirmed
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        try:
            if self._cancelled.is_set():
                return
            result = self.controller.execute(
                self.action, confirmed=self.confirmed, cancel_event=self._cancelled
            )
            if not self._cancelled.is_set() and not result.cancelled:
                self.completed.emit(result)
        except Exception as error:
            log.exception("Vision session crashed")
            if not self._cancelled.is_set():
                self.failed.emit(f"Vision failed: {error}")
