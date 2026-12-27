"""Model-driven parts of task handling, all bounded.

``plan_with_model`` turns a request the rule-based planner could not split into a checked
list of actions. ``OrchestratorAgent`` is a question-answering loop over read-only tools.
Neither runs anything directly: actions go back through ``WindowsController.execute``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

import config
from core.security.credential_stripper import strip_credentials
from core.security.injection_scanner import ThreatLevel, has_high_threat, scan_text
from core.tools.registry import ToolRegistry

_TOOL_RE = re.compile(r"TOOL:\s*([A-Za-z0-9_\-]+)", re.IGNORECASE)
_INPUT_RE = re.compile(r"INPUT:\s*(\{.*\})", re.IGNORECASE | re.DOTALL)
_FINAL_RE = re.compile(r"FINAL_ANSWER:\s*(.+)", re.IGNORECASE | re.DOTALL)


@dataclass
class AgentRunResult:
    ok: bool
    answer: str
    iterations: int
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    stopped_reason: str = ""


class LoopGuard:
    """Prevents infinite repeated tool calls or runaway agent iterations."""

    def __init__(self, max_iterations: int = config.AGENT_MAX_ITERATIONS,
                 max_repeats: int = 2) -> None:
        self.max_iterations = max(1, int(max_iterations))
        self.max_repeats = max(1, int(max_repeats))
        self._counts: dict[str, int] = {}

    def check_call(self, tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        sig = f"{tool_name}:{json.dumps(args, sort_keys=True)}"
        count = self._counts.get(sig, 0) + 1
        self._counts[sig] = count
        if count > self.max_repeats:
            return False, f"LoopGuard stopped repeated identical call to '{tool_name}'."
        return True, ""


def _parse_step(text: str) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """Return ``(final_answer, tool_name, tool_args)`` from a structured agent reply."""
    if not isinstance(text, str):
        return None, None, None
    if m_final := _FINAL_RE.search(text):
        return m_final.group(1).strip(), None, None
    m_tool = _TOOL_RE.search(text)
    if not m_tool:
        return text.strip(), None, None
    tool_name = m_tool.group(1).strip()
    args: dict[str, Any] = {}
    if m_in := _INPUT_RE.search(text[m_tool.end():]):
        try:
            parsed = json.loads(m_in.group(1).strip())
            if isinstance(parsed, dict):
                args = parsed
            else:
                args = None
        except json.JSONDecodeError:
            args = None     # reported back to the model, never run with empty arguments
    return None, tool_name, args


class OrchestratorAgent:
    """Structured THOUGHT/TOOL/INPUT/FINAL_ANSWER loop over allowlisted tools."""

    def __init__(
        self,
        ask_fn: Callable[[str], str],
        registry: ToolRegistry,
        max_iterations: int | None = None,
    ) -> None:
        self._ask = ask_fn
        self._registry = registry
        self._max_iterations = max(
            1,
            int(config.AGENT_MAX_ITERATIONS if max_iterations is None else max_iterations),
        )

    def run(self, user_goal: str, context: str = "") -> AgentRunResult:
        guard = LoopGuard(max_iterations=self._max_iterations)
        catalog = self._registry.format_catalog()
        history = [
            f"Available tools:\n{catalog}",
            "To call a tool, respond strictly with:\n"
            "THOUGHT: <brief reasoning>\nTOOL: <tool_name>\nINPUT: {<json args>}\n"
            "When ready to answer the user, respond strictly with:\n"
            "FINAL_ANSWER: <concise spoken answer>",
        ]
        if context:
            history.append(context)
        history.append(f"User goal: {user_goal}")

        calls_made: list[dict[str, Any]] = []
        for step in range(1, self._max_iterations + 1):
            prompt = "\n\n".join(history)
            raw_reply = self._ask(prompt)
            final_ans, tool_name, args = _parse_step(raw_reply)
            if tool_name is None:
                return AgentRunResult(
                    ok=True,
                    answer=strip_credentials(final_ans or raw_reply.strip()),
                    iterations=step,
                    tool_calls=calls_made,
                    stopped_reason="final_answer",
                )
            if args is None:
                history.append(f"TOOL: {tool_name}\nOBSERVATION: INPUT was not a valid JSON object. Try again.")
                calls_made.append({"tool": tool_name, "args": None, "ok": False})
                continue
            allowed, reason = guard.check_call(tool_name, args)
            if not allowed:
                return AgentRunResult(
                    ok=False,
                    answer=reason,
                    iterations=step,
                    tool_calls=calls_made,
                    stopped_reason="loop_guard",
                )
            res = self._registry.execute(tool_name, args or {}, confirmed=False)
            calls_made.append({"tool": tool_name, "args": args or {}, "ok": res.ok})
            if res.data.get("requires_confirmation"):
                return AgentRunResult(
                    ok=False,
                    answer=res.content,
                    iterations=step,
                    tool_calls=calls_made,
                    stopped_reason="needs_confirmation",
                )
            obs = strip_credentials(res.content)[:1200]
            findings = scan_text(obs)
            if has_high_threat(findings, ThreatLevel.HIGH):
                obs = "[Warning: tool output flagged for possible prompt injection.] " + obs
            history.append(f"TOOL: {tool_name}\nINPUT: {json.dumps(args or {})}\nOBSERVATION: {obs}")

        return AgentRunResult(
            ok=False,
            answer="I reached the maximum number of tool steps before finishing.",
            iterations=self._max_iterations,
            tool_calls=calls_made,
            stopped_reason="max_iterations",
        )


# What the model may put in a plan. Power, deletion and typing into an arbitrary window are
# left out: those are only started by the user's own words.
_PLANNABLE = ("open_app", "close_app", "open_url", "web_search", "youtube_play", "media_control",
              "notepad_write", "notepad_save", "set_volume", "change_volume", "mute", "unmute",
              "set_brightness", "change_brightness", "window_action", "open_directory",
              "search_files", "weather", "calculate", "system_status")
_PLAN_CUE_RE = re.compile(
    r"\b(?:open|close|launch|start|play|write|type|save|set|search|find|turn|increase|decrease|"
    r"mute|pause|minimi[sz]e|maximi[sz]e|show|get|bring|jot|put|listen|make|lower|raise|pull up|fire up|"
    r"note down|dim|brighten)\b", re.IGNORECASE)
_HIDDEN_PARAMS = frozenset({"video_id", "title_hint", "channel_hint", "latest", "artist", "open_if_needed", "directory"})


def _step_schema(name: str) -> dict:
    """Exactly this action with exactly its arguments, so the model cannot return others."""
    from core.tools.actions import ACTION_SPECS
    schema = ACTION_SPECS[name].schema
    props = {k: {x: v[x] for x in ("type", "enum") if x in v}
             for k, v in schema["properties"].items() if k not in _HIDDEN_PARAMS}
    if "direction" in props and "delta" in props:
        props["direction"] = {"type": "integer", "enum": [1, -1]}
    return {"type": "object", "required": ["action", "params"], "additionalProperties": False, "properties": {
        "action": {"type": "string", "enum": [name]},
        "params": {"type": "object", "properties": props, "required": schema["required"],
                   "additionalProperties": False}}}


def looks_like_task(text: str) -> bool:
    """A request with at least two things to do, joined together."""
    return (len(_PLAN_CUE_RE.findall(text or "")) >= 2
            and bool(re.search(r"\b(?:and|then|after)\b|,", text))
            and not re.match(r"\s*(?:how|why|what|when|who|explain|tell me|should|does|is)\b", text, re.IGNORECASE))


def plan_with_model(text: str, llm, max_steps: int = config.AGENT_MAX_ITERATIONS):
    """Ask the local model for steps. Returns ``(requests, problem)``.

    Every step must name a known action, pass its schema, and be supported by the user's
    own words. One bad step rejects the whole plan: a partly invented plan is not run.
    """
    from core.tools.actions import ACTION_SPECS
    from core.windows.controller import is_grounded_action, settle_by_words
    from core.windows.models import ActionRequest

    catalog = "\n".join(
        f"- {name}({', '.join(k for k in ACTION_SPECS[name].schema['properties'] if k not in _HIDDEN_PARAMS)}): {ACTION_SPECS[name].description}"
        for name in _PLANNABLE)
    schema = {
        "type": "object", "required": ["steps"],
        "properties": {"steps": {"type": "array", "maxItems": max_steps,
                                 "items": {"anyOf": [_step_schema(name) for name in _PLANNABLE]}}},
    }
    raw = llm.generate(
        f"Request: {text}",
        system=("Turn the request into the steps it asks for, in order. Use only these actions and "
                "only what the request says: one step for each thing asked, and nothing extra. Give a "
                "level to reach as set_volume or set_brightness. If the request asks for something not "
                "listed, return no steps.\n" + catalog),
        schema=schema)
    try:
        steps = json.loads(raw)["steps"]
    except (ValueError, KeyError, TypeError):
        return [], "The model did not return a usable plan."
    if not isinstance(steps, list) or not 1 <= len(steps) <= max_steps:
        return [], "I could not work out the steps for that."
    requests = []
    for step in steps:
        spec = ACTION_SPECS.get(step.get("action")) if isinstance(step, dict) else None
        if spec is None or spec.name not in _PLANNABLE:
            return [], "The plan contained an action I don't have."
        params, problem = spec.validate(step.get("params"))
        request = ActionRequest(spec.name, params)
        if problem or not is_grounded_action(request, text):
            return [], f"I was not sure about the step {spec.name.replace('_', ' ')}."
        settled = settle_by_words(request, text)
        if settled is None:
            return [], f"I was not sure which way to {spec.name.replace('_', ' ')}."
        requests.append(settled)
    return requests, ""
