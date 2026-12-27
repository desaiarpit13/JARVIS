"""Visual understanding pipeline and pluggable vision backend interface."""

from typing import Protocol

import config
from core.vision.models import (
    CapturedImage,
    OcrLine,
    OcrResult,
    ScreenContext,
    UiElement,
    UiSnapshot,
)
from core.vision.privacy import is_sensitive_element_name, redact_sensitive_text


class VisionBackend(Protocol):
    """Pluggable visual explanation backend (structured text AI or future VLM)."""

    def analyze(self, context: ScreenContext, question: str,
                image: CapturedImage | None = None) -> str: ...


def build_screen_context(image: CapturedImage, ocr: OcrResult,
                         ui: UiSnapshot) -> ScreenContext:
    """Merge OCR and UI Automation into a redacted structured representation."""
    redacted_total = 0

    clean_lines: list[OcrLine] = []
    for line in ocr.lines:
        clean_text, count = redact_sensitive_text(line.text)
        redacted_total += count
        clean_lines.append(OcrLine(text=clean_text, rect=line.rect, words=line.words))
    full_text, full_count = redact_sensitive_text(ocr.text)
    if full_count > redacted_total:
        redacted_total = full_count
    clean_ocr = OcrResult(
        text=full_text,
        lines=tuple(clean_lines),
        language=ocr.language,
        engine=ocr.engine,
    )

    clean_elements: list[UiElement] = []
    for el in ui.elements:
        if el.is_password or is_sensitive_element_name(el.name):
            val = "[REDACTED]" if el.value else ""
            if val:
                redacted_total += 1
        else:
            val, count = redact_sensitive_text(el.value)
            redacted_total += count
        clean_elements.append(UiElement(
            name=el.name,
            control_type=el.control_type,
            rect=el.rect,
            is_enabled=el.is_enabled,
            is_offscreen=el.is_offscreen,
            is_password=el.is_password,
            value=val,
            automation_id=el.automation_id,
            window_hwnd=el.window_hwnd,
            window_title=el.window_title,
        ))
    clean_ui = UiSnapshot(
        window_title=ui.window_title,
        window_hwnd=ui.window_hwnd,
        elements=tuple(clean_elements),
        engine=ui.engine,
    )

    return ScreenContext(
        source_label=image.source_label,
        window_title=clean_ui.window_title or image.window_title,
        screen_rect=image.rect,
        ocr=clean_ocr,
        ui=clean_ui,
        redacted_count=redacted_total,
    )


class StructuredOllamaVisionBackend:
    """Default local backend using the existing text-only ``jarvis:latest`` model.

    Does NOT pass raw image bytes to a text model and does NOT replace
    ``jarvis:latest``. Accepts a separate optional client if a VLM is added later.
    """

    def __init__(self, ollama_client=None,
                 max_chars: int = config.VISION_CONTEXT_MAX_CHARS) -> None:
        self._ollama = ollama_client
        self.max_chars = int(max_chars)

    def analyze(self, context: ScreenContext, question: str,
                image: CapturedImage | None = None) -> str:
        if self._ollama is None:
            return self._fallback_summary(context)
        structured = context.to_prompt_context(max_chars=self.max_chars)
        prompt = (
            "The user asked about their current Windows screen. "
            "Below is structured information extracted locally via UI Automation "
            "and OCR (you did NOT receive a raw image; do not guess elements not listed). "
            "Distinguish clearly between interactive UI controls [UIA] and plain text [OCR]. "
            "Answer concisely and helpfully.\n\n"
            f"{structured}\n\n"
            f"User request: {question}"
        )
        return self._ollama.ask(prompt)

    @staticmethod
    def _fallback_summary(context: ScreenContext) -> str:
        title = context.window_title or "the active window"
        uia_count = len(context.ui.elements)
        ocr_lines = len(context.ocr.lines)
        if not uia_count and not ocr_lines:
            return f"No readable text or UI controls were detected on {title}."
        preview = " ".join(line.text for line in context.ocr.lines[:3]).strip()
        if len(preview) > 180:
            preview = preview[:177] + "..."
        msg = (f"Screen captured for {title}: found {uia_count} UI control(s) "
               f"and {ocr_lines} OCR text line(s).")
        if preview:
            msg += f" Visible text: {preview}"
        return msg
