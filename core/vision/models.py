"""Shared structured data types for Phase 7 computer vision."""

from dataclasses import dataclass, field
from typing import Any


class VisionError(Exception):
    """A safe, user-readable computer vision error."""


class VisionCancelledError(VisionError):
    """Raised when an active vision operation is cancelled by the user."""


@dataclass(frozen=True)
class Rect:
    """Screen-space rectangle in pixels."""

    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    @property
    def center(self) -> tuple[int, int]:
        return self.left + self.width // 2, self.top + self.height // 2

    @property
    def is_valid(self) -> bool:
        return self.width > 0 and self.height > 0


@dataclass(frozen=True)
class MonitorInfo:
    index: int
    name: str
    rect: Rect
    is_primary: bool = False


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    rect: Rect


@dataclass
class CapturedImage:
    """In-memory BGRA screenshot buffer (cleared after use; never saved by default)."""

    width: int
    height: int
    left: int
    top: int
    bgra_bytes: bytes
    source_label: str = "primary"
    window_title: str = ""
    captured_at: float = 0.0

    @property
    def rect(self) -> Rect:
        return Rect(self.left, self.top, self.width, self.height)

    def is_blank(self, sample_step: int = 997) -> bool:
        """Fast uniformity check to skip OCR on empty/solid-color captures."""
        data = self.bgra_bytes
        if self.width <= 0 or self.height <= 0 or len(data) < 4:
            return True
        first_b, first_g, first_r = data[0], data[1], data[2]
        pixels = len(data) // 4
        # Ensure small images are still sampled at multiple points.
        effective_step = min(sample_step, max(1, pixels // 64))
        stride = max(4, effective_step * 4)
        for idx in range(0, len(data) - 3, stride):
            if (abs(data[idx] - first_b) > 2
                    or abs(data[idx + 1] - first_g) > 2
                    or abs(data[idx + 2] - first_r) > 2):
                return False
        return True

    def to_bmp_bytes(self) -> bytes:
        """Encode in-memory 32-bit top-down BMP bytes (zero disk writes)."""
        import struct

        w, h = self.width, self.height
        expected = w * h * 4
        if w <= 0 or h <= 0 or len(self.bgra_bytes) < expected:
            raise VisionError("Captured image buffer is empty or truncated.")
        pixel_bytes = self.bgra_bytes[:expected]
        header_size = 14 + 40
        file_size = header_size + expected
        file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, header_size)
        # Negative height = top-down scanlines (matches GDI / WinRT orientation).
        info_header = struct.pack(
            "<IiiHHIIiiII", 40, w, -h, 1, 32, 0, expected, 2835, 2835, 0, 0
        )
        return file_header + info_header + pixel_bytes

    def clear(self) -> None:
        """Release the raw screenshot buffer from memory promptly."""
        self.bgra_bytes = b""


@dataclass(frozen=True)
class OcrWord:
    text: str
    rect: Rect


@dataclass(frozen=True)
class OcrLine:
    text: str
    rect: Rect
    words: tuple[OcrWord, ...] = ()


@dataclass(frozen=True)
class OcrResult:
    text: str
    lines: tuple[OcrLine, ...] = ()
    language: str = ""
    engine: str = "windows_media_ocr"


@dataclass(frozen=True)
class UiElement:
    name: str
    control_type: str
    rect: Rect
    is_enabled: bool = True
    is_offscreen: bool = False
    is_password: bool = False
    value: str = ""
    automation_id: str = ""
    window_hwnd: int = 0
    window_title: str = ""


@dataclass(frozen=True)
class UiSnapshot:
    window_title: str
    window_hwnd: int
    elements: tuple[UiElement, ...] = ()
    engine: str = "windows_uia"


@dataclass(frozen=True)
class ScreenContext:
    """Redacted structured representation combining OCR and UI Automation."""

    source_label: str
    window_title: str
    screen_rect: Rect
    ocr: OcrResult
    ui: UiSnapshot
    redacted_count: int = 0

    def to_prompt_context(self, max_chars: int = 3500) -> str:
        parts = [
            f"Source: {self.source_label}",
            f"Active window: {self.window_title or 'Unknown'}",
            f"Screen bounds: ({self.screen_rect.left}, {self.screen_rect.top}) "
            f"{self.screen_rect.width}x{self.screen_rect.height}",
        ]
        if self.redacted_count > 0:
            parts.append(f"Privacy note: {self.redacted_count} sensitive value(s) redacted.")

        if self.ui.elements:
            parts.append("\nInteractive UI elements [UIA]:")
            for el in self.ui.elements:
                state = "enabled" if el.is_enabled else "disabled"
                cx, cy = el.rect.center
                extra = f", value='{el.value}'" if el.value else ""
                parts.append(
                    f"- [{el.control_type}] '{el.name}' ({state}, center=({cx},{cy}){extra})"
                )
        else:
            parts.append("\nInteractive UI elements [UIA]: none detected.")

        if self.ocr.lines:
            parts.append("\nVisible text in reading order [OCR]:")
            for line in self.ocr.lines:
                parts.append(f"- {line.text}")
        elif self.ocr.text:
            parts.append(f"\nVisible text [OCR]: {self.ocr.text}")
        else:
            parts.append("\nVisible text [OCR]: none detected.")

        text = "\n".join(parts)
        if len(text) > max_chars:
            text = text[: max_chars - 3] + "..."
        return text


@dataclass(frozen=True)
class VisionAction:
    """Structured user-initiated vision request."""

    action: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class VisionResult:
    """Outcome of a vision operation."""

    ok: bool
    message: str
    data: dict[str, Any] = field(default_factory=dict)
    requires_confirmation: bool = False
    pending_action: VisionAction | None = None
    cancelled: bool = False
