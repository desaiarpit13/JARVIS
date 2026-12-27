"""JARVIS entry point:  python main.py  

    --list-mics   list microphones
    --mic-test    show the live input level for a few seconds
"""

import logging
import signal
import sys
from pathlib import Path

LOG_FILE = Path(__file__).with_name("jarvis.log")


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
    assistant.reply.connect(on_reply)
    assistant.hint.connect(on_hint)
    assistant.error.connect(on_error)
    assistant.tts_error.connect(on_tts_error)
    orb.moved.connect(caption.follow)
    # Keep it alive as long as the orb, and close it together with the orb.
    orb.caption = caption


def main() -> int:
    setup_logging()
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
    from core.ollama_client import OllamaClient
    from core.tts import create_speaker
    from core.vision import VisionController
    from core.wake import WakeWordDetector
    from core.whisper_speech import create_recognizer
    from core.windows import WindowsController
    from interface.caption import Caption
    from interface.orb import OrbWidget
    from interface.state import AssistantState, StateManager

    app = QApplication(sys.argv)
    app.setApplicationName(config.APP_NAME)
    app.setQuitOnLastWindowClosed(False)    # only the orb decides when to quit
    signal.signal(signal.SIGINT, signal.SIG_DFL)    # Ctrl+C in the terminal

    states = StateManager()
    recognizer = create_recognizer()
    ollama = OllamaClient()
    speaker = create_speaker() if config.TTS_ENABLED else None
    windows = WindowsController() if config.WINDOWS_CONTROL_ENABLED else None
    vision = VisionController(ollama_client=ollama) if config.VISION_ENABLED else None
    wake = WakeWordDetector() if config.WAKE_WORD_ENABLED else None
    assistant = Assistant(states, recognizer=recognizer, ollama_client=ollama,
                          speaker=speaker, windows_controller=windows,
                          vision_controller=vision, wake_detector=wake,
                          auto_end_speech=config.AUTO_END_SPEECH_ENABLED)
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
    if wake is not None:
        assistant.start_wake_standby()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
