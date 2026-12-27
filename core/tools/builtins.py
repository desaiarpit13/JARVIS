"""Deterministic built-in tools (zero eval, zero arbitrary shell, SSRF-guarded)."""

from __future__ import annotations

import ast
import json
import math
import operator
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import config
from core.knowledge.chunker import read_document_text
from core.security.credential_stripper import strip_credentials
from core.security.injection_scanner import ThreatLevel, has_high_threat, scan_text
from core.security.ssrf import validate_outbound_url
from core.tools.registry import ToolRegistry, ToolResult, ToolSpec

_USER_AGENT = "JARVIS-LocalAssistant/1.0"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# --- 1. Safe AST Calculator ---
_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: lambda a, b: a ** b if abs(b) <= 100 else (_ for _ in ()).throw(ValueError("Exponent too large")),
}
_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_SAFE_FUNCS = {
    "sqrt": math.sqrt,
    "abs": abs,
    "round": round,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "log": math.log,
    "log10": math.log10,
}
_SAFE_CONSTS = {
    "pi": math.pi,
    "e": math.e,
}


def _eval_node(node: ast.AST) -> float | int:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.Name) and node.id in _SAFE_CONSTS:
        return _SAFE_CONSTS[node.id]
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        return _BIN_OPS[type(node.op)](_eval_node(node.left), _eval_node(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval_node(node.operand))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SAFE_FUNCS:
        args = [_eval_node(a) for a in node.args]
        return _SAFE_FUNCS[node.func.id](*args)
    raise ValueError("Unsupported expression.")


def safe_calculate(expression: str) -> ToolResult:
    """Safely evaluate a math expression using Python's AST (no eval/exec)."""
    raw = (expression or "").strip()
    if not raw:
        return ToolResult(ok=False, content="No math expression provided.")
    norm = raw.lower()
    norm = re.sub(r"\b(?:times|multiplied by)\b", "*", norm)
    norm = re.sub(r"\b(?:divided by|over)\b", "/", norm)
    norm = re.sub(r"\b(?:plus)\b", "+", norm)
    norm = re.sub(r"\b(?:minus)\b", "-", norm)
    norm = re.sub(r"\bx\b", "*", norm)
    norm = norm.replace("×", "*").replace("÷", "/").replace("^", "**")
    if len(norm) > 120:
        return ToolResult(ok=False, content="Expression is too long.")
    try:
        tree = ast.parse(norm, mode="eval")
        value = _eval_node(tree)
    except ZeroDivisionError:
        return ToolResult(ok=False, content="Cannot divide by zero.")
    except Exception as error:
        return ToolResult(ok=False, content=f"Could not calculate '{raw}': {error}")
    if isinstance(value, float):
        if math.isinf(value) or math.isnan(value):
            return ToolResult(ok=False, content="Result is undefined.")
        display = str(int(value)) if value.is_integer() else f"{value:.6g}"
    else:
        display = str(value)
    return ToolResult(ok=True, content=f"{raw} equals {display}.", data={"result": value, "display": display})


# --- 2. SSRF-guarded HTTP GET ---
def safe_http_get(url: str, timeout_s: float = 8.0, opener=None,
                  max_chars: int = 2500) -> ToolResult:
    if config.SECURITY_BLOCK_PRIVATE_URLS:
        allowed, reason = validate_outbound_url(url)
        if not allowed:
            return ToolResult(ok=False, content=f"Blocked outbound request: {reason}", source="ssrf_guard")
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT}, method="GET")
    http_open = opener or urllib.request.urlopen
    try:
        with http_open(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return ToolResult(ok=False, content=f"HTTP request failed: {error}", source="http_get")
    safe = strip_credentials(raw)[:max_chars]
    findings = scan_text(safe)
    flagged = has_high_threat(findings, ThreatLevel.HIGH)
    return ToolResult(
        ok=True,
        content=safe,
        data={"url": url, "injection_flagged": flagged, "findings": [f.rule for f in findings]},
        source="http_get",
    )


# --- 3. Live Weather (Open-Meteo, no API key required) ---
_WMO_CODES = {
    0: "clear skies",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "foggy",
    48: "depositing rime fog",
    51: "light drizzle",
    53: "moderate drizzle",
    55: "dense drizzle",
    61: "slight rain",
    63: "moderate rain",
    65: "heavy rain",
    71: "slight snow",
    73: "moderate snow",
    75: "heavy snow",
    80: "rain showers",
    81: "moderate rain showers",
    82: "heavy rain showers",
    95: "a thunderstorm",
}


def fetch_weather(city: str | None = None, opener=None, timeout_s: float = 8.0) -> ToolResult:
    target = (city or config.DEFAULT_CITY or "Bengaluru").strip()
    http_open = opener or urllib.request.urlopen
    geo_url = "https://geocoding-api.open-meteo.com/v1/search?count=1&name=" + urllib.parse.quote_plus(target)
    try:
        with http_open(urllib.request.Request(geo_url, headers={"User-Agent": _USER_AGENT}), timeout=timeout_s) as resp:
            geo = json.loads(resp.read().decode("utf-8", errors="replace"))
        results = geo.get("results") or []
        if not results:
            return ToolResult(ok=False, content=f"Could not find weather location '{target}'.", source="weather")
        place = results[0]
        lat, lon = place["latitude"], place["longitude"]
        name = place.get("name", target)
        wx_url = (
            f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
            "&current=temperature_2m,relative_humidity_2m,wind_speed_10m,weather_code"
        )
        with http_open(urllib.request.Request(wx_url, headers={"User-Agent": _USER_AGENT}), timeout=timeout_s) as resp:
            wx = json.loads(resp.read().decode("utf-8", errors="replace"))
        cur = wx.get("current") or {}
        temp = cur.get("temperature_2m")
        hum = cur.get("relative_humidity_2m")
        wind = cur.get("wind_speed_10m")
        desc = _WMO_CODES.get(int(cur.get("weather_code", -1)), "variable conditions")
        msg = f"In {name}, it's {temp}°C with {desc}, humidity {hum}%, and wind {wind} km/h."
        return ToolResult(
            ok=True,
            content=msg,
            data={"city": name, "temperature_c": temp, "humidity": hum, "wind_kmh": wind, "condition": desc},
            source="weather",
        )
    except (urllib.error.URLError, TimeoutError, OSError, KeyError, json.JSONDecodeError, ValueError) as error:
        return ToolResult(ok=False, content=f"Could not fetch weather for {target}: {error}", source="weather")


# --- 4. Live Currency Conversion (Frankfurter API, no API key required) ---
def convert_currency(amount: float, from_currency: str, to_currency: str,
                     opener=None, timeout_s: float = 8.0) -> ToolResult:
    try:
        amt = float(amount)
    except (TypeError, ValueError):
        return ToolResult(ok=False, content="Amount must be a valid number.", source="fx")
    src = (from_currency or "").strip().upper()
    dst = (to_currency or "").strip().upper()
    if not (len(src) == 3 and src.isalpha() and len(dst) == 3 and dst.isalpha()):
        return ToolResult(ok=False, content="Currency codes must be 3 letters (e.g. USD, INR, EUR).", source="fx")
    if src == dst:
        return ToolResult(ok=True, content=f"{amt:.2f} {src} is {amt:.2f} {dst}.", data={"result": amt}, source="fx")
    url = f"https://api.frankfurter.app/latest?amount={amt}&from={src}&to={dst}"
    http_open = opener or urllib.request.urlopen
    try:
        with http_open(urllib.request.Request(url, headers={"User-Agent": _USER_AGENT}), timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        val = float((data.get("rates") or {})[dst])
        return ToolResult(
            ok=True,
            content=f"{amt:g} {src} is about {val:.2f} {dst}.",
            data={"amount": amt, "from": src, "to": dst, "result": val},
            source="fx",
        )
    except (urllib.error.URLError, TimeoutError, OSError, KeyError, json.JSONDecodeError, ValueError) as error:
        return ToolResult(ok=False, content=f"Could not convert {src} to {dst}: {error}", source="fx")


# --- 5. RSS / Atom Headlines Reader ---
def fetch_rss_headlines(feeds: tuple[str, ...] | None = None,
                        max_items: int = 4, opener=None, timeout_s: float = 8.0) -> ToolResult:
    feed_list = feeds if feeds is not None else config.DIGEST_RSS_FEEDS
    http_open = opener or urllib.request.urlopen
    headlines: list[dict[str, str]] = []
    for url in feed_list:
        if len(headlines) >= max_items:
            break
        if config.SECURITY_BLOCK_PRIVATE_URLS:
            allowed, _ = validate_outbound_url(url)
            if not allowed:
                continue
        try:
            with http_open(urllib.request.Request(url, headers={"User-Agent": _USER_AGENT}), timeout=timeout_s) as resp:
                xml_bytes = resp.read()
            root = ET.fromstring(xml_bytes)
        except Exception:
            continue
        # Support both RSS <item> and Atom <entry>
        items = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
        for item in items:
            if len(headlines) >= max_items:
                break
            title_el = item.find("title")
            if title_el is None:
                title_el = item.find("{http://www.w3.org/2005/Atom}title")
            link_el = item.find("link")
            if link_el is None:
                link_el = item.find("{http://www.w3.org/2005/Atom}link")
            title = " ".join((title_el.text or "").split()) if title_el is not None else ""
            if not title or has_high_threat(scan_text(title), ThreatLevel.HIGH):
                continue
            link = ""
            if link_el is not None:
                link = (link_el.text or link_el.attrib.get("href", "")).strip()
            headlines.append({"title": strip_credentials(title), "link": link})
    if not headlines:
        return ToolResult(ok=False, content="Could not fetch any news headlines right now.", source="rss")
    spoken = " Top headlines: " + "; ".join(h["title"] for h in headlines) + "."
    return ToolResult(ok=True, content=spoken.strip(), data={"headlines": headlines}, source="rss")


# --- 6. Safe Local File Read / Write ---
def safe_file_read(path: str, max_chars: int = 3000) -> ToolResult:
    ok, text, err = read_document_text(path)
    if not ok:
        return ToolResult(ok=False, content=err, source="file_read")
    safe = strip_credentials(text)[:max_chars]
    return ToolResult(ok=True, content=safe, data={"path": str(path), "length": len(text)}, source="file_read")


def safe_file_write(path: str, content: str, confirmed: bool = False) -> ToolResult:
    raw = (path or "").strip()
    if not raw or ".." in raw:
        return ToolResult(ok=False, content="Invalid file path.", source="file_write")
    dest = Path(raw).resolve()
    if dest.suffix.lower() in config.WIN_BLOCKED_EXTENSIONS:
        return ToolResult(ok=False, content=f"Refusing to write executable/script file '{dest.suffix}'.", source="file_write")
    if dest.exists() and not confirmed:
        return ToolResult(
            ok=False,
            content=f"{dest.name} already exists. Confirm before overwriting.",
            data={"requires_confirmation": True, "path": str(dest)},
            source="file_write",
        )
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content or "", encoding="utf-8")
    except OSError as error:
        return ToolResult(ok=False, content=f"Could not write {dest.name}: {error}", source="file_write")
    return ToolResult(ok=True, content=f"Wrote {len(content or '')} characters to {dest.name}.", data={"path": str(dest)}, source="file_write")


# --- 7. Read-only Git Helpers ---
def _run_git(args: list[str], cwd: str | None = None) -> ToolResult:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd or str(Path(__file__).resolve().parents[2]),
            shell=False,
            capture_output=True,
            text=True,
            timeout=6.0,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return ToolResult(ok=False, content=f"Git command failed: {error}", source="git")
    if proc.returncode != 0:
        return ToolResult(ok=False, content=(proc.stderr or "Git error").strip()[:240], source="git")
    out = strip_credentials((proc.stdout or "").strip())
    return ToolResult(ok=True, content=out or "Clean working tree.", data={"args": args}, source="git")


def git_status(cwd: str | None = None) -> ToolResult:
    return _run_git(["status", "-s"], cwd=cwd)


def git_log(limit: int = 5, cwd: str | None = None) -> ToolResult:
    n = max(1, min(20, int(limit)))
    return _run_git(["log", f"-n{n}", "--oneline"], cwd=cwd)


def build_default_registry(fact_store=None, knowledge_store=None, scheduler=None) -> ToolRegistry:
    """Create the default tool registry for JARVIS's multi-turn agent loop."""
    reg = ToolRegistry()
    reg.register(ToolSpec(
        name="calculator",
        description="Safely evaluate math expressions (e.g. '25 * 14', 'sqrt(144)').",
        parameters={"expression": "str"},
        fn=safe_calculate,
        category="math",
    ))
    reg.register(ToolSpec(
        name="weather",
        description="Fetch current live weather for a city.",
        parameters={"city": "str (optional)"},
        fn=fetch_weather,
        category="web",
    ))
    reg.register(ToolSpec(
        name="convert_currency",
        description="Convert an amount between two 3-letter currency codes (e.g. USD to INR).",
        parameters={"amount": "float", "from_currency": "str", "to_currency": "str"},
        fn=convert_currency,
        category="finance",
    ))
    reg.register(ToolSpec(
        name="rss_news",
        description="Fetch latest news headlines from configured RSS feeds.",
        parameters={"max_items": "int (optional)"},
        fn=fetch_rss_headlines,
        category="news",
    ))
    reg.register(ToolSpec(
        name="http_get",
        description="Fetch text from a public http/https URL (SSRF-guarded).",
        parameters={"url": "str"},
        fn=safe_http_get,
        category="web",
    ))
    reg.register(ToolSpec(
        name="file_read",
        description="Read text from a local document (.txt, .md, .py, .json, .csv, .pdf).",
        parameters={"path": "str"},
        fn=safe_file_read,
        category="files",
    ))
    reg.register(ToolSpec(
        name="file_write",
        description="Write text to a safe local file (requires confirmation to overwrite).",
        parameters={"path": "str", "content": "str"},
        fn=safe_file_write,
        requires_confirmation=True,
        category="files",
    ))
    reg.register(ToolSpec(
        name="git_status",
        description="Show git working tree status.",
        parameters={},
        fn=git_status,
        category="dev",
    ))
    reg.register(ToolSpec(
        name="git_log",
        description="Show recent git commits.",
        parameters={"limit": "int (optional)"},
        fn=git_log,
        category="dev",
    ))
    if fact_store is not None:
        reg.register(ToolSpec(
            name="memory_search",
            description="Search durable long-term facts remembered about the user.",
            parameters={"query": "str"},
            fn=lambda query="": ToolResult(
                ok=True,
                content="\n".join(f"- {f.text}" for f in fact_store.search(query)) or "No matching memories.",
                source="memory",
            ),
            category="memory",
        ))
    if knowledge_store is not None:
        reg.register(ToolSpec(
            name="knowledge_search",
            description="Search locally indexed documents and notes using hybrid BM25 + embeddings.",
            parameters={"query": "str"},
            fn=lambda query="": ToolResult(
                ok=True,
                content="\n".join(
                    f"[{Path(h.source).name}] {h.content[:260]}"
                    for h in knowledge_store.search(query, limit=3)
                ) or "No matching local documents found.",
                source="knowledge",
            ),
            category="rag",
        ))
    if scheduler is not None:
        reg.register(ToolSpec(
            name="list_reminders",
            description="List upcoming scheduled reminders and tasks.",
            parameters={},
            fn=lambda: ToolResult(
                ok=True,
                content="\n".join(f"#{t.id}: {t.message} ({t.next_run_iso})" for t in scheduler.list_active())
                or "No active reminders.",
                source="scheduler",
            ),
            category="scheduler",
        ))
    return reg
