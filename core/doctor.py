"""JARVIS self-diagnostic command: ``python main.py --doctor``."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import config


def _check_line(ok: bool, label: str, detail: str) -> str:
    tag = "[OK]  " if ok else "[WARN]"
    return f"{tag} {label:<22} {detail}"


def run_doctor() -> int:
    """Print health status of every JARVIS subsystem and return 0."""
    lines: list[str] = ["JARVIS Doctor Diagnostics", "=" * 40]

    # Python & UI
    lines.append(_check_line(True, "Python", f"{sys.version.split()[0]} ({sys.executable})"))
    try:
        import PySide6  # noqa: F401
        lines.append(_check_line(True, "PySide6", "available"))
    except ImportError as exc:
        lines.append(_check_line(False, "PySide6", f"missing ({exc})"))

    # Speech models
    whisper_dir = Path(config.WHISPER_MODEL_DIR)
    lines.append(_check_line(whisper_dir.is_dir(), "Whisper cache", str(whisper_dir)))
    vosk_mdl = Path(config.SPEECH_MODEL_DIR) / "am" / "final.mdl"
    lines.append(_check_line(vosk_mdl.is_file(), "Vosk wake model", str(config.SPEECH_MODEL_DIR)))
    kokoro_ok = Path(config.KOKORO_MODEL_PATH).is_file() and Path(config.KOKORO_VOICES_PATH).is_file()
    lines.append(_check_line(kokoro_ok, "Kokoro TTS", str(config.KOKORO_MODEL_PATH)))

    # Microphones
    try:
        from core.audio import list_input_devices
        mics = list_input_devices()
        lines.append(_check_line(bool(mics), "Microphones", f"{len(mics)} input device(s)"))
    except Exception as exc:
        lines.append(_check_line(False, "Microphones", str(exc)))

    # Ollama
    from core.engine import create_engine
    health = create_engine().health()
    ollama_ok, ollama_detail = health.ok, health.detail
    if health.capabilities:
        ollama_detail += f"; can do: {', '.join(health.capabilities)}"
    lines.append(_check_line(ollama_ok, "Ollama", ollama_detail))

    # Brave & Notepad
    try:
        from core.windows.adapters.browser import discover_brave_installation
        brave_exe, scope = discover_brave_installation()
        lines.append(_check_line(bool(brave_exe), "Brave browser", f"{brave_exe} ({scope})" if brave_exe else "not found"))
    except Exception as exc:
        lines.append(_check_line(False, "Brave browser", str(exc)))
    np_path = shutil.which("notepad.exe")
    lines.append(_check_line(bool(np_path), "Notepad", np_path or "not found"))

    # Windows power caps & privilege
    if os.name == "nt":
        try:
            from core.windows.power import _WinPowerBackend
            pb = _WinPowerBackend()
            caps = pb.get_capabilities()
            lines.append(_check_line(
                not caps.error,
                "Power capabilities",
                f"sleep={caps.sleep_supported} (modern={caps.modern_standby}) hibernate={caps.hibernate_supported and caps.hibernate_file_present}",
            ))
            try:
                pb._enable_shutdown_privilege()
                lines.append(_check_line(True, "SeShutdownPrivilege", "enabled in current token"))
            except Exception as exc:
                lines.append(_check_line(False, "SeShutdownPrivilege", str(exc)[:80]))
        except Exception as exc:
            lines.append(_check_line(False, "Power capabilities", str(exc)))

    # Local data stores & audit chain
    data_dir = Path(config.DATA_DIR)
    lines.append(_check_line(True, "Data dir", f"{data_dir} ({'exists' if data_dir.is_dir() else 'will create on use'})"))
    audit_db = Path(config.SECURITY_AUDIT_DB)
    if audit_db.is_file():
        try:
            from core.security.audit import AuditLogger
            al = AuditLogger(audit_db)
            ok, count, msg = al.verify_chain()
            al.close()
            lines.append(_check_line(ok, "Security audit DB", f"{count} event(s) — {msg}"))
        except Exception as exc:
            lines.append(_check_line(False, "Security audit DB", str(exc)))
    else:
        lines.append(_check_line(True, "Security audit DB", "not created yet"))

    # Optional Cloud LLM & Telegram
    try:
        from core.llm_router import detect_configured_provider
        prov, _ = detect_configured_provider()
        lines.append(_check_line(
            True,
            "Cloud LLM fallback",
            f"enabled ({prov})" if (config.CLOUD_LLM_ENABLED and prov) else f"disabled (env provider: {prov or 'none'})",
        ))
    except Exception:
        pass
    has_tg = bool(os.environ.get(config.TELEGRAM_BOT_TOKEN_ENV) and config.TELEGRAM_ALLOWED_CHAT_IDS)
    lines.append(_check_line(
        True,
        "Telegram bridge",
        "configured" if (config.TELEGRAM_ENABLED and has_tg) else "disabled",
    ))

    # Skills
    from core.skills import SkillCatalog
    catalog = SkillCatalog()
    skills = catalog.load_all()
    lines.append(_check_line(not catalog.rejected, "Skills", f"{len(skills)} loaded from {config.SKILLS_DIR}"))
    for name, problem in catalog.rejected.items():
        lines.append(f"       {name}: {problem}")

    print("\n".join(lines))
    return 0
