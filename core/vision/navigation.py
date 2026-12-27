"""Safe, verified application navigation built on UIA (never blind clicking)."""

import threading
from typing import Any

from core.vision.models import (
    ScreenContext,
    UiElement,
    VisionAction,
    VisionResult,
)
from core.vision.privacy import is_risky_action_label

_INTERACTIVE_TYPES = frozenset({
    "button", "edit", "checkbox", "radiobutton", "menuitem", "menu",
    "tabitem", "tab", "combobox", "listitem", "hyperlink", "treeitem",
    "slider", "splitbutton",
})


def find_matching_elements(query: str, context: ScreenContext,
                           control_type: str | None = None) -> list[dict[str, Any]]:
    """Find matching targets, clearly separating UIA controls from OCR text."""
    needle = query.strip().lower()
    if not needle:
        return []
    wanted_type = control_type.strip().lower() if control_type else None
    matches: list[dict[str, Any]] = []

    # 1. Prefer verified Windows UI Automation controls.
    for el in context.ui.elements:
        if wanted_type and el.control_type.lower() != wanted_type:
            continue
        if needle in el.name.lower():
            score = 0 if el.name.lower() == needle else 1
            if el.control_type.lower() in _INTERACTIVE_TYPES:
                matches.append({
                    "source": "uia",
                    "score": score,
                    "element": el,
                    "name": el.name,
                    "control_type": el.control_type,
                    "rect": el.rect,
                    "enabled": el.is_enabled,
                })

    # 2. Fallback / supplemental OCR matches (explicitly labeled as non-verified text).
    if not wanted_type or wanted_type == "text":
        for line in context.ocr.lines:
            if needle in line.text.lower():
                matches.append({
                    "source": "ocr",
                    "score": 2,
                    "name": line.text,
                    "control_type": "Text",
                    "rect": line.rect,
                    "enabled": None,
                })

    matches.sort(key=lambda item: item["score"])
    return matches


def describe_find(query: str, context: ScreenContext,
                  control_type: str | None = None) -> VisionResult:
    """Locate and report an element without clicking anything."""
    matches = find_matching_elements(query, context, control_type=control_type)
    if not matches:
        target = f"{control_type} '{query}'" if control_type else f"'{query}'"
        return VisionResult(
            ok=False,
            message=f"Could not find {target} on the current screen.",
            data={"query": query, "control_type": control_type, "matches": []},
        )

    best = matches[0]
    cx, cy = best["rect"].center
    if best["source"] == "uia":
        el: UiElement = best["element"]
        state = "enabled" if el.is_enabled else "disabled"
        msg = (f"Found UI control {el.control_type} '{el.name}' ({state}) "
               f"at screen position ({cx}, {cy}).")
        if len(matches) > 1:
            msg += f" ({len(matches) - 1} other match(es) found.)"
    else:
        msg = (f"Found text '{best['name']}' via OCR at screen position ({cx}, {cy}). "
               "It was not confirmed as a clickable UI control.")
    return VisionResult(
        ok=True,
        message=msg,
        data={"query": query, "source": best["source"], "matches": len(matches),
              "center": (cx, cy)},
    )


def describe_window_navigation(context: ScreenContext) -> VisionResult:
    """List verified interactive controls to help navigate the active window."""
    interactive = [
        el for el in context.ui.elements
        if el.control_type.lower() in _INTERACTIVE_TYPES and el.name and el.is_enabled
    ]
    title = context.window_title or "the active window"
    if not interactive:
        return VisionResult(
            ok=True,
            message=(f"No interactive UI Automation controls were detected in {title}. "
                     f"OCR found {len(context.ocr.lines)} text line(s)."),
            data={"controls": [], "window_title": title},
        )
    summary = ", ".join(
        f"{el.control_type} '{el.name}'" for el in interactive[:10]
    )
    more = f" (+{len(interactive) - 10} more)" if len(interactive) > 10 else ""
    return VisionResult(
        ok=True,
        message=f"Interactive controls in {title}: {summary}{more}.",
        data={
            "window_title": title,
            "controls": [
                {"name": el.name, "type": el.control_type, "center": el.rect.center}
                for el in interactive
            ],
        },
    )


def safe_activate_element(query: str, context: ScreenContext, uia,
                          control_type: str | None = None,
                          hwnd: int | None = None,
                          confirmed: bool = False,
                          cancel_event: threading.Event | None = None) -> VisionResult:
    """Safely activate a verified UIA element (never clicks raw OCR coordinates)."""
    matches = [
        m for m in find_matching_elements(query, context, control_type=control_type)
        if m["source"] == "uia"
    ]
    if hwnd:
        matches = [m for m in matches if m["element"].window_hwnd == hwnd]
    if not matches:
        return VisionResult(
            ok=False,
            message=(f"No verified interactive UI control matching '{query}' was found. "
                     "I will not click guessed screen coordinates."),
        )

    exact = [m for m in matches if m["name"].lower() == query.strip().lower()]
    if len(exact) == 1:
        chosen = exact[0]
    elif len(matches) == 1:
        chosen = matches[0]
    else:
        names = ", ".join(f"{m['control_type']} '{m['name']}'" for m in matches[:4])
        return VisionResult(
            ok=False,
            message=f"Multiple controls match '{query}': {names}. Please be more specific.",
        )

    el: UiElement = chosen["element"]
    if el.is_password:
        return VisionResult(
            ok=False,
            message="Refused to interact with a password or sensitive input field.",
        )
    if not el.is_enabled or el.is_offscreen:
        return VisionResult(
            ok=False,
            message=f"{el.control_type} '{el.name}' is currently disabled or offscreen.",
        )

    if is_risky_action_label(el.name) and not confirmed:
        return VisionResult(
            ok=False,
            requires_confirmation=True,
            pending_action=VisionAction(
                "activate_element",
                {
                    "query": el.name,
                    "control_type": el.control_type,
                    "hwnd": el.window_hwnd,
                },
            ),
            message=(f"Are you sure you want to activate {el.control_type} '{el.name}'? "
                     "Say yes to confirm, or no to cancel."),
            data={"name": el.name, "control_type": el.control_type, "hwnd": el.window_hwnd},
        )

    ok, detail = uia.invoke_element(
        el.window_hwnd, el.name, el.control_type, cancel_event=cancel_event
    )
    return VisionResult(
        ok=ok,
        message=detail,
        data={"name": el.name, "control_type": el.control_type, "hwnd": el.window_hwnd},
    )
