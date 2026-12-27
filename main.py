"""JARVIS entry point:  python main.py  

    --list-mics   list microphones
    --mic-test    show the live input level for a few seconds
    --doctor      check every part of JARVIS
    --traces      list recent tasks; "--traces failed" for failures, "--traces 12" for one
    --clear-history   delete saved conversations and task records
    --memory, --sessions, --reminders, --digest, --index <folder>
"""

import logging
import signal
import sys
from pathlib import Path

LOG_FILE = Path(__file__).with_name("jarvis.log")
ACTION_LOG_FILE = Path(__file__).with_name("jarvis_actions.log")


def setup_logging() -> None:
    handlers = []
    if sys.stderr is not None:          # pythonw.exe has no console
        handlers.append(logging.StreamHandler())
    try:
        to_file = logging.FileHandler(LOG_FILE, encoding="utf-8", delay=True)
        to_file.setLevel(logging.WARNING)   # spoken words stay out of the file
        handlers.append(to_file)
    except OSError:
        pass                            # read-only folder: console only
    logging.basicConfig(level=logging.WARNING, handlers=handlers or None,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("jarvis").setLevel(logging.INFO)  # show what was heard
    # Dedicated structured audit log for Windows power APIs, Brave IPC, and action verification.
    try:
        action_logger = logging.getLogger("jarvis.actions")
        action_logger.setLevel(logging.INFO)
        if not any(isinstance(h, logging.FileHandler) and Path(getattr(h, "baseFilename", "")) == ACTION_LOG_FILE
                   for h in action_logger.handlers):
            act_handler = logging.FileHandler(ACTION_LOG_FILE, encoding="utf-8", delay=True)
            act_handler.setLevel(logging.INFO)
            act_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            action_logger.addHandler(act_handler)
    except OSError:
        pass

    seen = set()

    def log_unhandled(kind, value, trace):
        # An error inside painting would repeat every frame, so log it once.
        key = (kind, str(value))
        if key not in seen:
            seen.add(key)
            logging.error("Unhandled error", exc_info=(kind, value, trace))

    sys.excepthook = log_unhandled


def list_microphones() -> int:
    from core.audio import MicrophoneError, list_input_devices
    try:
        for index, name, api in list_input_devices():
            print(f"{index:3}  {' '.join(name.split())}  [{api}]")
    except MicrophoneError as error:
        logging.error("%s", error)
        return 1
    return 0


def test_microphone(seconds: int = 8) -> int:
    """Live input level, to check the mic without loading speech recognition."""
    import array
    import time

    import config
    from core.audio import MicrophoneError, MicrophoneSource

    mic = MicrophoneSource(config.MIC_DEVICE)
    try:
        mic.open()
        print(f"Speak now ({seconds} s). Normal speech should pass 1000.")
        end, peak, shown = time.monotonic() + seconds, 0, time.monotonic()
        while time.monotonic() < end:
            data = mic.read(0.1)
            if data:
                peak = max(peak, max(map(abs, array.array("h", data))))
            if time.monotonic() - shown >= 0.5:
                print(f"{peak:6}  {'#' * min(50, peak // 200)}")
                peak, shown = 0, time.monotonic()
    except MicrophoneError as error:
        logging.error("%s", error)
        return 1
    finally:
        mic.close()
    return 0


def wire_caption(assistant, states, orb, caption, state_type) -> None:
    """Show and log what the assistant hears."""
    log = logging.getLogger("jarvis")

    def on_state(state) -> None:
        if state is state_type.LISTENING:
            caption.show_text("Listening…")

    def on_phrase(text: str) -> None:
        log.info("Heard: %s", text)
        caption.show_text(text)

    def on_reply(text: str) -> None:
        log.info("JARVIS: %s", text)
        caption.show_text(text)

    def on_hint(message: str) -> None:
        log.warning("%s", message)
        caption.show_text(message)

    def on_error(message: str) -> None:
        log.error("%s", message)
        caption.show_text(message, error=True)

    def on_tts_error(message: str) -> None:
        # Keep the AI reply caption visible; log the TTS failure instead.
        log.warning("TTS: %s", message)

    states.state_changed.connect(on_state)
    assistant.partial.connect(caption.show_text)
    assistant.phrase.connect(on_phrase)
    assistant.progress.connect(caption.show_text)
    assistant.reply.connect(on_reply)
    assistant.hint.connect(on_hint)
    assistant.error.connect(on_error)
    assistant.tts_error.connect(on_tts_error)
    orb.moved.connect(caption.follow)
    # Keep it alive as long as the orb, and close it together with the orb.
    orb.caption = caption


def main() -> int:
    setup_logging()
    if "--doctor" in sys.argv:
        from core.doctor import run_doctor
        return run_doctor()
    if "--digest" in sys.argv:
        from core.digest import generate_morning_digest
        from core.scheduler import TaskScheduler
        sched = TaskScheduler()
        print(generate_morning_digest(scheduler=sched))
        sched.close()
        return 0
    if "--memory" in sys.argv:
        from core.memory import FactStore
        fs = FactStore()
        facts = fs.list_facts(limit=100)
        print("\n".join(f"[{f.category}] {f.text}" for f in facts) or "No saved memories yet.")
        return 0
    if "--traces" in sys.argv:
        from core.trace import TraceStore, format_trace
        store = TraceStore()
        after = sys.argv[sys.argv.index("--traces") + 1:][:1]
        if after and after[0].isdigit():
            trace = store.get(int(after[0]))
            print(format_trace(trace) if trace else f"No task #{after[0]}.")
            return 0 if trace else 1
        rows = store.recent(20, failed_only=after == ["failed"])
        print("\n".join(format_trace(r) for r in reversed(rows)) or "No tasks recorded.")
        if rows:
            print("\nBy action (runs / failed / average ms):")
            for r in store.summary():
                print(f"  {r['action']:<24} {r['runs']:>4} / {r['failed']} / {r['avg_ms']:.0f}")
        return 0
    if "--clear-history" in sys.argv:
        from core.memory import SessionStore
        from core.trace import TraceStore
        ss = SessionStore()
        print(f"Deleted {ss.clear()} conversations and {TraceStore().clear()} task records.")
        ss.close()
        return 0
    if "--reminders" in sys.argv:
        from core.scheduler import TaskScheduler
        sched = TaskScheduler()
        tasks = sched.list_active()
        print("\n".join(f"#{t.id} [{t.next_run_iso}] {t.message}" for t in tasks) or "No active reminders.")
        sched.close()
        return 0
    if "--sessions" in sys.argv:
        from core.memory import SessionStore
        ss = SessionStore()
        for s in ss.list_sessions(limit=20):
            print(f"{s['id']}  ({s['message_count']} msgs)  {s['updated_at']}  {s['title']}")
        ss.close()
        return 0
    if "--index" in sys.argv:
        idx = sys.argv.index("--index")
        if idx + 1 >= len(sys.argv):
            print("Usage: python main.py --index <folder>")
            return 1
        from core.knowledge import KnowledgeStore
        ks = KnowledgeStore()
        res = ks.index_directory(sys.argv[idx + 1])
        ks.close()
        print(res)
        return 0 if res.get("ok") else 1
    if "--list-mics" in sys.argv:
        return list_microphones()
    if "--mic-test" in sys.argv:
        return test_microphone()
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError as error:
        logging.error("PySide6 could not be loaded (%s). "
                      "Run: pip install -r requirements.txt", error)
        return 1

    import config
    from core.assistant import Assistant
    from core.knowledge import KnowledgeStore
    from core.memory import FactStore, SessionStore
    from core.engine import create_engine
    from core.scheduler import TaskScheduler
    from core.security.audit import AuditLogger
    from core.skills import SkillCatalog
    from core.trace import TraceStore
    from core.tts import create_speaker
    from core.vision import VisionController
    from core.wake import WakeWordDetector
    from core.whisper_speech import create_recognizer
    from core.windows import WindowsController
    from core.windows.system import PlaybackSilencer
    from interface.caption import Caption
    from interface.orb import OrbWidget
    from interface.state import AssistantState, StateManager

    app = QApplication(sys.argv)
    app.setApplicationName(config.APP_NAME)
    app.setQuitOnLastWindowClosed(False)    # only the orb decides when to quit
    signal.signal(signal.SIGINT, signal.SIG_DFL)    # Ctrl+C in the terminal

    states = StateManager()
    fact_store = FactStore() if config.MEMORY_ENABLED else None
    session_store = SessionStore() if config.MEMORY_ENABLED else None
    knowledge_store = KnowledgeStore() if config.KNOWLEDGE_ENABLED else None
    if session_store is not None:
        session_store.prune_empty()
    trace_store = TraceStore() if config.TRACE_ENABLED else None
    audit_logger = AuditLogger() if config.SECURITY_ENABLED else None
    skill_catalog = SkillCatalog()
    skill_catalog.load_all()
    scheduler = TaskScheduler() if config.SCHEDULER_ENABLED else None
    recognizer = create_recognizer()
    ollama = create_engine()
    speaker = create_speaker() if config.TTS_ENABLED else None
    windows = WindowsController(
        fact_store=fact_store,
        knowledge_store=knowledge_store,
        scheduler=scheduler,
        skill_catalog=skill_catalog,
        audit_logger=audit_logger,
        trace_store=trace_store,
        session_store=session_store,
        llm=ollama,
    ) if config.WINDOWS_CONTROL_ENABLED else None
    vision = VisionController(ollama_client=ollama) if config.VISION_ENABLED else None
    wake = WakeWordDetector() if config.WAKE_WORD_ENABLED else None
    assistant = Assistant(states, recognizer=recognizer, ollama_client=ollama,
                          speaker=speaker, windows_controller=windows,
                          vision_controller=vision, wake_detector=wake,
                          auto_end_speech=config.AUTO_END_SPEECH_ENABLED,
                          silencer=PlaybackSilencer() if config.MUTE_PC_WHILE_LISTENING else None,
                          fact_store=fact_store, session_store=session_store,
                          scheduler=scheduler, audit_logger=audit_logger,
                          skill_catalog=skill_catalog)
    if scheduler is not None:
        def _notify_reminder(task) -> None:
            assistant.announce.emit(f"Reminder: {task.message}")

        scheduler._on_trigger = _notify_reminder
        scheduler.start()
    orb = OrbWidget(states)
    orb.set_hands_free_toggle(lambda: assistant.hands_free_enabled, assistant.set_hands_free)
    orb.clicked.connect(assistant.toggle_listening)
    wire_caption(assistant, states, orb, Caption(orb), AssistantState)
    app.aboutToQuit.connect(assistant.shutdown)
    orb.show_on_desktop()
    if speaker is not None and config.KOKORO_PRELOAD and hasattr(speaker, "prewarm"):
        import threading
        threading.Thread(
            target=speaker.prewarm, daemon=True, name="kokoro-prewarm"
        ).start()
    if config.OLLAMA_PRELOAD:
        import threading
        threading.Thread(target=ollama.warm_up, daemon=True, name="model-preload").start()
    if wake is not None:
        assistant.start_wake_standby()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
