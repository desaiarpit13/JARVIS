"""Checks against the real PC. Nothing is mocked, so this is never run by unittest discovery.

    python tests/integration/run_windows_checks.py            quick, reversible checks
    python tests/integration/run_windows_checks.py voice      a spoken command, end to end
    python tests/integration/run_windows_checks.py model      the local model and a web skill
    python tests/integration/run_windows_checks.py youtube    opens a tab and plays a song

Volume and brightness are put back afterwards. Power operations are only checked for support:
nothing here shuts down, restarts, sleeps, hibernates or locks the PC.
"""

import os
import sys
import tempfile
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

import config  # noqa: E402
from core.skills import SkillCatalog  # noqa: E402
from core.trace import TraceStore  # noqa: E402
from core.windows import ActionRequest, WindowsController  # noqa: E402

failures: list[str] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")
    if not ok:
        failures.append(name)


def controller(tmp: str, **kw) -> WindowsController:
    return WindowsController(trace_store=TraceStore(Path(tmp) / "t.db"),
                             skill_catalog=SkillCatalog(ROOT / "assets" / "skills"), **kw)


def run(c: WindowsController, action: str, label: str = "", /, **params):
    result = c.execute(ActionRequest(action, params))
    check(label or action, result.ok and result.verified, f"{result.duration_ms:.0f} ms  {result.message[:110]}")
    return result


def quick(tmp: str) -> None:
    from core.planner import plan_request
    c = controller(tmp)
    volume, light = c.volume.get_volume(), c.brightness.get_brightness()
    try:
        run(c, "set_volume", percent=20)
        check("volume read back", c.volume.get_volume().data.get("volume") == 20)
        if light.ok:
            run(c, "set_brightness", percent=70)
            check("brightness read back", c.brightness.get_brightness().data.get("brightness") == 70)
        already = c.apps.is_running("paint")
        if already.data.get("running"):
            print("SKIP  multi-step: Paint is already open and may hold your work")
        else:
            r = c.execute(plan_request("Open Paint and set the volume to 25 and then close Paint"))
            check("three steps in order", r.ok and r.verified, r.message)
        r = c.execute(plan_request("open nosuchapp xyz and set the volume to 90"))
        check("stops at a failed step", not r.ok and c.volume.get_volume().data.get("volume") != 90, r.message)
        check("failure is in the trace", bool(c.trace_store.recent(1, failed_only=True)))
    finally:
        c.volume.set_volume(volume.data["volume"])
        c.volume.set_mute(bool(volume.data.get("muted")))
        if light.ok:
            c.brightness.set_brightness(light.data["brightness"])
    run(c, "system_status")
    run(c, "skill_run", "skill: system-monitoring", name="system-monitoring")
    folder = Path(tmp) / "find"
    folder.mkdir()
    (folder / "jarvis check note.txt").write_text("x")
    r = c.files.search("check note", str(folder))
    check("file search", r.ok and r.data["path"].endswith("jarvis check note.txt"), r.message)
    for op in ("lock", "sleep", "hibernate", "restart", "shutdown"):
        ok, reason, _ = c.power.check_support(op)
        asked = c.execute(ActionRequest("power_action", {"operation": op}))
        print(f"INFO  {op}: supported={ok} {reason}; asks first={asked.requires_confirmation}")
        check(f"{op} never runs without a yes", asked.requires_confirmation or not ok)


def model(tmp: str) -> None:
    from core.engine import create_engine
    llm = create_engine()
    health = llm.health()
    check("model health", health.ok, health.detail)
    if health.ok:
        c = controller(tmp, llm=llm)
        run(c, "skill_run", "skill: research-assistant", name="research-assistant", input="solid state batteries")


def youtube(tmp: str) -> None:
    c = controller(tmp)
    run(c, "youtube_play", query="Pesamale")
    for command in ("pause", "resume", "pause"):
        run(c, "media_control", command, command=command)


class _WavSource:
    """Plays a recording to JARVIS as if it came from the microphone, then stays quiet."""

    device_name = host_api = "file"

    def __init__(self, path: Path) -> None:
        with wave.open(str(path)) as w:
            self.sample_rate, self._pcm = w.getframerate(), w.readframes(w.getnframes())
        self._at = 0

    def open(self) -> None: ...
    def close(self) -> None: ...

    def drain(self) -> list:
        return []

    def read(self, _timeout=0.1) -> bytes:
        time.sleep(0.02)
        size = self.sample_rate // 10 * 2
        block, self._at = self._pcm[self._at:self._at + size], self._at + size
        return block.ljust(size, b"\0")


def voice(tmp: str) -> None:
    """Speech in, action out: real voice detection, Whisper, routing, Windows and reply."""
    recording = Path(os.environ.get("JARVIS_TEST_WAV", ""))
    if not recording.is_file():
        print("SKIP  set JARVIS_TEST_WAV to a recording of: Set the brightness to forty percent")
        return
    from PySide6.QtCore import QCoreApplication
    from core.assistant import Assistant
    from core.whisper_speech import WhisperSpeechRecognizer
    from interface.state import StateManager
    app = QCoreApplication([])
    config.TTS_ENABLED = False
    c = controller(tmp)
    before = c.brightness.get_brightness()
    c.brightness.set_brightness(65)     # so that reaching 40 proves the command did it
    heard, replies = [], []
    recognizer = WhisperSpeechRecognizer(model_dir=os.environ.get("JARVIS_WHISPER_DIR", config.WHISPER_MODEL_DIR))
    a = Assistant(StateManager(), recognizer=recognizer, source_factory=lambda: _WavSource(recording),
                  windows_controller=c, auto_end_speech=True)
    a.phrase.connect(heard.append)
    a.reply.connect(replies.append)
    a.error.connect(lambda m: replies.append("ERROR " + m))
    start = time.monotonic()
    a.start_listening()
    while not replies and time.monotonic() - start < 60:
        app.processEvents()
        time.sleep(0.01)
    level = c.brightness.get_brightness().data.get("brightness")
    check("spoken command changed the brightness", level == 40,
          f"heard={heard} said={replies} in {time.monotonic() - start:.1f} s")
    a.shutdown()
    c.brightness.set_brightness(before.data["brightness"])


if __name__ == "__main__":
    wanted = sys.argv[1] if len(sys.argv) > 1 else "quick"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        {"quick": quick, "voice": voice, "model": model, "youtube": youtube}[wanted](folder)
    print(f"\n{len(failures)} failed" + (f": {', '.join(failures)}" if failures else ""))
    sys.exit(bool(failures))
