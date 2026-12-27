"""Phase 7 computer vision package (screen capture, OCR, UIA, safe navigation)."""

from core.vision.analyzer import (
    StructuredOllamaVisionBackend,
    VisionBackend,
    build_screen_context,
)
from core.vision.capture import ScreenCapturer, WindowsGdiCapture
from core.vision.controller import (
    VisionController,
    VisionSession,
    parse_vision_command,
)
from core.vision.models import (
    CapturedImage,
    MonitorInfo,
    OcrLine,
    OcrResult,
    OcrWord,
    Rect,
    ScreenContext,
    UiElement,
    UiSnapshot,
    VisionAction,
    VisionCancelledError,
    VisionError,
    VisionResult,
    WindowInfo,
)
from core.vision.navigation import (
    describe_find,
    describe_window_navigation,
    find_matching_elements,
    safe_activate_element,
)
from core.vision.ocr import WindowsOcrEngine
from core.vision.privacy import (
    is_risky_action_label,
    is_sensitive_element_name,
    redact_sensitive_text,
)
from core.vision.uia import WindowsUiAutomation

__all__ = [
    "CapturedImage",
    "MonitorInfo",
    "OcrLine",
    "OcrResult",
    "OcrWord",
    "Rect",
    "ScreenCapturer",
    "ScreenContext",
    "StructuredOllamaVisionBackend",
    "UiElement",
    "UiSnapshot",
    "VisionAction",
    "VisionBackend",
    "VisionCancelledError",
    "VisionController",
    "VisionError",
    "VisionResult",
    "VisionSession",
    "WindowInfo",
    "WindowsGdiCapture",
    "WindowsOcrEngine",
    "WindowsUiAutomation",
    "build_screen_context",
    "describe_find",
    "describe_window_navigation",
    "find_matching_elements",
    "is_risky_action_label",
    "is_sensitive_element_name",
    "parse_vision_command",
    "redact_sensitive_text",
    "safe_activate_element",
]
