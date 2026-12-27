"""Small JSON-schema subset used to check tool arguments before anything runs."""

from __future__ import annotations

from typing import Any


def _coerce(value: Any, kind: str) -> tuple[bool, Any]:
    if kind == "string":
        return (True, value) if isinstance(value, str) else (False, value)
    if kind == "boolean":
        if isinstance(value, bool):
            return True, value
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return True, value.strip().lower() == "true"
        return False, value
    if kind in ("integer", "number"):
        if isinstance(value, bool):
            return False, value
        if isinstance(value, str):      # models often quote numbers
            try:
                value = float(value.strip().rstrip("%"))
            except ValueError:
                return False, value
        if not isinstance(value, (int, float)) or value != value or abs(value) == float("inf"):
            return False, value
        if kind == "integer":
            return (True, int(value)) if float(value).is_integer() else (False, value)
        return True, value
    if kind == "object":
        return isinstance(value, dict), value
    if kind == "array":
        return isinstance(value, list), value
    return True, value


def validate_args(schema: dict[str, Any], args: Any) -> tuple[dict[str, Any], str]:
    """Return ``(clean_args, error)``. ``error`` is empty when the arguments are usable.

    Arguments the tool does not have are dropped, so they can never reach it.
    """
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return {}, "arguments must be an object"
    props: dict[str, dict[str, Any]] = schema.get("properties", {})
    clean: dict[str, Any] = {}
    for name, spec in props.items():
        if args.get(name) is None:
            if name in schema.get("required", ()):
                return {}, f"missing argument {name!r}"
            continue
        ok, value = _coerce(args[name], spec.get("type", ""))
        if not ok:
            return {}, f"{name!r} must be {spec.get('type')}"
        if "enum" in spec and value not in spec["enum"]:
            return {}, f"{name!r} must be one of {', '.join(map(str, spec['enum']))}"
        clean[name] = value
    return clean, ""
