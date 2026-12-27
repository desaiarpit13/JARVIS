"""The assistant's coordinator: turns clicks and speech events into states.

    click -> LISTENING (mic on) -> click -> THINKING (finishing) -> IDLE
    any microphone or recognition problem -> ERROR; click to try again

Planned integrations (not implemented yet):
    * "JARVIS" wake word           -> call start_listening()
    * Ollama model "jarvis"        -> feed it from the ``phrase`` signal
    * text-to-speech               -> SPEAKING while talking
    * Windows app control, internet search, SQLite memory

Anything slow must run off the GUI thread (see core/listener.py) and report
back with signals. Otherwise the animation will freeze.
"""

import queue
import time

from PySide6.QtCore import QObject, QTimer, Signal

import config
from core.audio import MicrophoneSource
from core.listener import ListenSession
from core.ollama_client import ReplySession, StreamReplySession
from core.speech import SpeechRecognizer
from core.suggestions import SuggestionEngine
from core.tts import SpeechSession, StreamSpeechSession
from core.vision import (
    VisionAction,
    VisionResult,
    VisionSession,
    parse_vision_command,
)
from core.wake import WakeSession, play_wake_chime
from core.windows import (
    ActionRequest,
    ActionResult,
    ActionSession,
    ActionStatus,
    check_ambiguous_command,
    parse_confirmation,
    parse_direct_command,
    parse_llm_action,
)
from interface.state import AssistantState, StateManager


def _iter_tts_queue(q: "queue.Queue"):
    while True:
        item = q.get()
        if item is None:
            return
        yield item


class Assistant(QObject):
    partial = Signal(str)
    phrase = Signal(str)
    reply = Signal(str)
    hint = Signal(str)
    error = Signal(str)
    tts_error = Signal(str)
    hands_free_changed = Signal(bool)

    def __init__(self, states: StateManager, parent: QObject | None = None,
                 recognizer=None, source_factory=None,
                 ollama_client=None, speaker=None,
                 windows_controller=None, vision_controller=None,
                 wake_detector=None,
                 auto_end_speech: bool | None = None,
                 eos_factory=None) -> None:
        super().__init__(parent)
        self.states = states
        self.recognizer = recognizer or SpeechRecognizer(config.SPEECH_MODEL_DIR)
        self._source_factory = source_factory or (
            lambda: MicrophoneSource(config.MIC_DEVICE))
        self._ollama = ollama_client
        self._speaker = speaker
        self._windows = windows_controller
        self._vision = vision_controller
        self._wake_detector = wake_detector
        self._hands_free = bool(wake_detector is not None and config.WAKE_WORD_ENABLED)
        self._auto_end_speech = (
            bool(auto_end_speech)
            if auto_end_speech is not None
            else bool(wake_detector is not None and config.AUTO_END_SPEECH_ENABLED)
        )
        self._eos_factory = eos_factory
        self._session: ListenSession | None = None
        self._wake_session: WakeSession | None = None
        self._reply_session: ReplySession | StreamReplySession | None = None
        self._speech_session: SpeechSession | StreamSpeechSession | None = None
        self._action_session: ActionSession | None = None
        self._vision_session: VisionSession | None = None
        self._pending_action: ActionRequest | None = None
        self._pending_vision_action: VisionAction | None = None
        self._pending_expires_at: float = 0.0
        self._listen_started_at: float = 0.0
        self._queued_action: ActionRequest | None = None
        self._queued_ai_prompt: str = ""
        self._last_prompt: str = ""
        self._pending_parts: list[str] = []
        self._pending_reply_text: str = ""
        self._last_action_request: ActionRequest | None = None
        self._last_vision_action: VisionAction | None = None
        self._suggestions = SuggestionEngine()
        self._stream_tts_queue: queue.Queue | None = None
        self._stream_chunks: list[str] = []
        self._stream_playback_started = False
        self._stopping = False
        self._timed_out = False
        self._shutting_down = False

        self._settle = QTimer(self)     # keeps THINKING visible briefly
        self._settle.setSingleShot(True)
        self._settle.setInterval(config.THINKING_MIN_MS)
        self._settle.timeout.connect(self._on_settle_done)

        self._speaking_hold = QTimer(self)  # placeholder until TTS exists
        self._speaking_hold.setSingleShot(True)
        self._speaking_hold.setInterval(config.SPEAKING_HOLD_MS)
        self._speaking_hold.timeout.connect(self._on_speaking_done)

        self._wake_cooldown = QTimer(self)
        self._wake_cooldown.setSingleShot(True)
        self._wake_cooldown.setInterval(int(config.WAKE_COOLDOWN_S * 1000))
        self._wake_cooldown.timeout.connect(self._maybe_start_wake)

        self.states.state_changed.connect(self._on_state_changed)

    @property
    def hands_free_enabled(self) -> bool:
        return self._hands_free

    def set_hands_free(self, enabled: bool) -> None:
        """Enable or disable continuous 'Hey Jarvis' wake-word standby."""
        want = bool(enabled) and self._wake_detector is not None
        if want == self._hands_free:
            return
        self._hands_free = want
        self.hands_free_changed.emit(want)
        if want:
            self._schedule_wake()
        else:
            self._stop_wake()

    def start_wake_standby(self) -> None:
        """Begin hands-free wake-word standby if enabled and idle."""
        self._maybe_start_wake()

    def _on_settle_done(self) -> None:
        self.states.set_state(AssistantState.IDLE)

    def _on_state_changed(self, state: AssistantState) -> None:
        if state is AssistantState.IDLE:
            self._schedule_wake()
        else:
            self._wake_cooldown.stop()

    def _schedule_wake(self) -> None:
        if not self._hands_free or self._shutting_down:
            return
        if self.states.state is not AssistantState.IDLE:
            return
        if (self._session is not None or self._reply_session is not None
                or self._speech_session is not None
                or self._action_session is not None
                or self._vision_session is not None):
            return
        self._wake_cooldown.start()

    def _maybe_start_wake(self) -> None:
        if not self._hands_free or self._shutting_down or self._wake_detector is None:
            return
        if self._wake_session is not None:
            return
        if (self._session is not None or self._reply_session is not None
                or self._speech_session is not None
                or self._action_session is not None
                or self._vision_session is not None):
            return
        if self.states.state is not AssistantState.IDLE:
            return
        session = WakeSession(self._source_factory(), self._wake_detector, self)
        session.woke.connect(self._on_wake_triggered)
        session.failed.connect(self._on_wake_failed)
        session.finished.connect(self._on_wake_finished)
        self._wake_session = session
        session.start()

    def _stop_wake(self, wait_ms: int = 1500) -> None:
        self._wake_cooldown.stop()
        session, self._wake_session = self._wake_session, None
        if session is not None:
            session.cancel()
            session.wait(wait_ms)
            session.deleteLater()

    def _on_wake_triggered(self, _phrase: str, open_source) -> None:
        wake = self._wake_session
        self._wake_session = None
        if wake is not None:
            wake.wait(500)
            wake.deleteLater()
        if (self._shutting_down or not self._hands_free
                or self._session is not None or self._reply_session is not None
                or self._speech_session is not None
                or self._action_session is not None
                or self._vision_session is not None):
            try:
                open_source.close()
            except Exception:
                pass
            return
        if config.WAKE_PLAY_CHIME:
            play_wake_chime()
        self.start_listening(source=open_source, pre_opened=True, auto_end=True)

    def _on_wake_failed(self, message: str) -> None:
        # Don't lock the orb in ERROR for standby glitches; surface via error signal.
        self.error.emit(message)
        self.states.set_state(AssistantState.ERROR)

    def _on_wake_finished(self) -> None:
        if self._wake_session is not None:
            self._wake_session.deleteLater()
            self._wake_session = None

    def toggle_listening(self) -> None:
        """Left click on the orb."""
        if self._vision_session is not None:
            self.cancel_vision()
            return
        if self._reply_session is not None or self._action_session is not None:
            return
        if self._speech_session is not None:
            self.stop_speaking()
            return
        if self._session is None:
            self.start_listening()
        elif not self._stopping:
            self.stop()

    def start_listening(self, source=None, pre_opened: bool = False,
                        auto_end: bool | None = None) -> None:
        if (self._session is not None or self._reply_session is not None
                or self._speech_session is not None
                or self._action_session is not None
                or self._vision_session is not None):
            return
        if not pre_opened:
            self._stop_wake()
        self._settle.stop()
        self._speaking_hold.stop()
        self._pending_parts.clear()
        self._stopping = False
        self._timed_out = False
        self._listen_started_at = time.monotonic()
        use_auto_end = self._auto_end_speech if auto_end is None else bool(auto_end)
        eos = self._eos_factory() if (use_auto_end and self._eos_factory is not None) else None
        mic = source if source is not None else self._source_factory()
        session = ListenSession(
            mic,
            self.recognizer,
            self,
            auto_end=use_auto_end,
            eos_detector=eos,
            pre_opened=pre_opened,
        )
        session.mic_opened.connect(self._on_mic_opened)
        session.partial.connect(self.partial)
        session.phrase.connect(self._on_phrase)
        session.hint.connect(self.hint)
        session.timed_out.connect(self._on_listen_timed_out)
        session.failed.connect(self._on_failed)
        session.finished.connect(self._on_finished)
        self._session = session
        # If handing off an already-open mic from wake standby, enter LISTENING right away.
        if pre_opened and self.recognizer.is_loaded:
            self.states.set_state(AssistantState.LISTENING)
        else:
            self.states.set_state(AssistantState.IDLE if self.recognizer.is_loaded
                                  else AssistantState.THINKING)
        session.start()

    def _on_listen_timed_out(self) -> None:
        self._timed_out = True
        self._pending_parts.clear()

    def stop(self) -> None:
        if self._session is None:
            if (self._reply_session is None and self._action_session is None
                    and self._vision_session is None):
                self.states.set_state(AssistantState.IDLE)
            return
        self._stopping = True
        self.states.set_state(AssistantState.THINKING)
        self._session.stop()

    def run_vision(self, action: VisionAction, confirmed: bool = False) -> bool:
        """Run a user-initiated screen vision request off the GUI thread."""
        if (self._vision is None or not isinstance(action, VisionAction)
                or self._vision_session is not None
                or self._action_session is not None
                or self._reply_session is not None
                or self._speech_session is not None):
            return False
        self._settle.stop()
        self._speaking_hold.stop()
        self.states.set_state(AssistantState.THINKING)
        self._last_vision_action = action
        worker = VisionSession(self._vision, action, confirmed=confirmed, parent=self)
        worker.completed.connect(self._on_vision_completed)
        worker.failed.connect(self._on_vision_failed)
        worker.finished.connect(self._on_vision_finished)
        self._vision_session = worker
        worker.start()
        return True

    def cancel_vision(self) -> None:
        """Cancel an active vision operation without blocking the GUI."""
        if self._vision_session is not None:
            self._vision_session.cancel()

    def run_action(self, request: ActionRequest, confirmed: bool = False,
                   original_command: str = "", transcription: str = "") -> bool:
        """Execute a validated Windows control action off the GUI thread."""
        if (self._windows is None or not isinstance(request, ActionRequest)
                or self._action_session is not None
                or self._vision_session is not None
                or self._reply_session is not None
                or self._speech_session is not None):
            return False
        self._settle.stop()
        self._speaking_hold.stop()
        self._last_prompt = original_command or self._last_prompt
        self._last_action_request = request
        self.states.set_state(AssistantState.THINKING)
        worker = ActionSession(
            self._windows,
            request,
            confirmed=confirmed,
            original_command=original_command,
            transcription=transcription,
            parent=self,
        )
        worker.completed.connect(self._on_action_completed)
        worker.failed.connect(self._on_action_failed)
        worker.finished.connect(self._on_action_finished)
        self._action_session = worker
        worker.start()
        return True

    def clear_pending_action(self) -> None:
        self._pending_action = None
        self._pending_vision_action = None
        self._pending_expires_at = 0.0

    def ask_ai(self, prompt: str) -> bool:
        """Send prompt to Ollama on a background thread. Returns False if ignored."""
        cleaned = prompt.strip() if isinstance(prompt, str) else ""
        if (not cleaned or self._ollama is None
                or self._reply_session is not None
                or self._speech_session is not None
                or self._action_session is not None
                or self._vision_session is not None):
            return False
        self._stop_wake()
        self._settle.stop()
        self._speaking_hold.stop()
        self._last_prompt = cleaned
        self._pending_reply_text = ""
        self._stream_chunks.clear()
        self._stream_playback_started = False
        self.states.set_state(AssistantState.THINKING)

        use_stream = (
            self._speaker is not None
            and config.TTS_ENABLED
            and callable(getattr(self._ollama, "ask_stream", None))
            and callable(getattr(self._speaker, "speak_chunks", None))
        )
        if use_stream:
            self._stream_tts_queue = queue.Queue()
            worker = StreamReplySession(self._ollama, cleaned, self)
            worker.chunk_ready.connect(self._on_stream_chunk)
            worker.replied.connect(self._on_stream_reply_complete)
            worker.failed.connect(self._on_reply_failed)
            worker.finished.connect(self._on_reply_finished)
            self._reply_session = worker
            worker.start()
            return True

        worker = ReplySession(self._ollama, cleaned, self)
        worker.replied.connect(self._on_reply)
        worker.failed.connect(self._on_reply_failed)
        worker.finished.connect(self._on_reply_finished)
        self._reply_session = worker
        worker.start()
        return True

    def _close_stream_queue(self) -> None:
        q, self._stream_tts_queue = self._stream_tts_queue, None
        if q is not None:
            q.put(None)

    def _on_stream_chunk(self, chunk: str) -> None:
        if not chunk or self._stream_tts_queue is None:
            return
        self._stream_chunks.append(chunk)
        if self._speech_session is None:
            worker = StreamSpeechSession(
                self._speaker,
                _iter_tts_queue(self._stream_tts_queue),
                self,
            )
            worker.playback_started.connect(self._on_stream_playback_started)
            worker.finished_speaking.connect(self._on_speaking_done)
            worker.failed.connect(self._on_speech_failed)
            worker.finished.connect(self._on_speech_finished)
            self._speech_session = worker
            worker.start()
        self._stream_tts_queue.put(chunk)
        if self._stream_playback_started:
            self.reply.emit(" ".join(self._stream_chunks))

    def _on_stream_playback_started(self) -> None:
        self._stream_playback_started = True
        self.states.set_state(AssistantState.SPEAKING)
        text = self._pending_reply_text or " ".join(self._stream_chunks)
        if text:
            self.reply.emit(text)

    def _on_stream_reply_complete(self, text: str) -> None:
        started_tts = self._speech_session is not None
        self._close_stream_queue()
        if not started_tts:
            self._on_reply(text)
            return
        self._pending_reply_text = text
        if self._stream_playback_started and text:
            self.reply.emit(text)

    def speak(self, text: str) -> bool:
        """Speak ``text`` on a background thread. Returns False if ignored."""
        cleaned = text.strip() if isinstance(text, str) else ""
        if (not cleaned or self._speaker is None
                or self._speech_session is not None):
            return False
        self._stop_wake()
        self._settle.stop()
        self._speaking_hold.stop()
        self._pending_reply_text = cleaned
        # Stay in THINKING until the first audio frame starts playing so the
        # caption and SPEAKING state appear in sync with the voice.
        self.states.set_state(AssistantState.THINKING)
        worker = SpeechSession(self._speaker, cleaned, self)
        worker.playback_started.connect(self._on_playback_started)
        worker.finished_speaking.connect(self._on_speaking_done)
        worker.failed.connect(self._on_speech_failed)
        worker.finished.connect(self._on_speech_finished)
        self._speech_session = worker
        worker.start()
        return True

    def _on_playback_started(self) -> None:
        text, self._pending_reply_text = self._pending_reply_text, ""
        self.states.set_state(AssistantState.SPEAKING)
        if text:
            self.reply.emit(text)

    def stop_speaking(self) -> None:
        """Interrupt active speech playback without blocking the GUI."""
        if self._speech_session is not None:
            self._speech_session.stop()

    def shutdown(self) -> None:
        """Release the microphone and wait for background threads before quitting."""
        self._shutting_down = True
        self._settle.stop()
        self._speaking_hold.stop()
        self._wake_cooldown.stop()
        self._queued_action = None
        self._queued_ai_prompt = ""
        self.clear_pending_action()
        self._close_stream_queue()
        self._stop_wake(wait_ms=5000)
        if self._session is not None:
            self._stopping = True
            self._session.cancel()
            self._session.wait(10000)
        if self._reply_session is not None:
            self._reply_session.cancel()
            self._reply_session.wait(10000)
        if self._action_session is not None:
            self._action_session.cancel()
            self._action_session.wait(10000)
        if self._vision_session is not None:
            self._vision_session.cancel()
            self._vision_session.wait(10000)
        if self._speech_session is not None:
            self._speech_session.stop()
            self._speech_session.wait(10000)
        close_rec = getattr(self.recognizer, "close", None)
        if callable(close_rec):
            close_rec()
        close_wake = getattr(self._wake_detector, "close", None)
        if callable(close_wake):
            close_wake()
        close_spk = getattr(self._speaker, "close", None)
        if callable(close_spk):
            close_spk()

    def _on_mic_opened(self) -> None:
        if not self._stopping:
            self.states.set_state(AssistantState.LISTENING)

    def _on_phrase(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        self.phrase.emit(cleaned)
        if self._ollama is not None or self._windows is not None or self._vision is not None:
            self._pending_parts.append(cleaned)

    def _on_failed(self, message: str) -> None:
        self._stopping = True
        self._pending_parts.clear()
        self.states.set_state(AssistantState.ERROR)
        self.error.emit(message)

    def _emit_response(self, text: str) -> None:
        if self._speaker is not None and config.TTS_ENABLED:
            if not self.speak(text):
                self.reply.emit(text)
                self.states.set_state(AssistantState.IDLE)
        else:
            self.reply.emit(text)
            self.states.set_state(AssistantState.SPEAKING)
            self._speaking_hold.start()

    def _on_finished(self) -> None:
        if self._session is not None:
            self._session.deleteLater()
            self._session = None
        self._stopping = False
        timed_out, self._timed_out = self._timed_out, False
        prompt = " ".join(self._pending_parts).strip()
        self._pending_parts.clear()
        if timed_out:
            if self.states.state is not AssistantState.ERROR:
                self.states.set_state(AssistantState.IDLE)
                self._schedule_wake()
            return
        if self.states.state is AssistantState.ERROR:
            return
        listen_started_at, self._listen_started_at = self._listen_started_at, 0.0
        if (self._pending_action is not None or self._pending_vision_action is not None) and prompt:
            # Measure expiry from when the user started responding, not after
            # slow CPU speech-to-text finishes transcribing.
            if (listen_started_at or time.monotonic()) > self._pending_expires_at:
                self.clear_pending_action()
            else:
                decision = parse_confirmation(prompt)
                if decision is True:
                    pending_win = self._pending_action
                    pending_vis = self._pending_vision_action
                    self.clear_pending_action()
                    if pending_win is not None:
                        self.run_action(
                            pending_win,
                            confirmed=True,
                            original_command=prompt,
                            transcription=prompt,
                        )
                    elif pending_vis is not None:
                        self.run_vision(pending_vis, confirmed=True)
                    return
                if decision is False:
                    self.clear_pending_action()
                    self._emit_response("Okay, cancelled.")
                    return
                self.clear_pending_action()
        if self._vision is not None and prompt:
            vis_action = parse_vision_command(prompt)
            if vis_action is not None:
                self.run_vision(vis_action)
                return
        if self._windows is not None and prompt:
            clarification = check_ambiguous_command(prompt)
            if clarification is not None:
                self._emit_response(clarification)
                return
            request = parse_direct_command(prompt)
            if request is not None:
                self.run_action(request, original_command=prompt, transcription=prompt)
                return
        if self._ollama is not None and prompt:
            self.ask_ai(prompt)
        else:
            self._settle.start()

    def _on_reply(self, text: str) -> None:
        if self._windows is not None:
            request = parse_llm_action(text, user_prompt=self._last_prompt)
            if request is not None:
                self._queued_action = request
                return
        self._emit_response(text)

    def _on_action_completed(self, result: ActionResult) -> None:
        if result.requires_confirmation and result.pending_action is not None:
            self._pending_action = result.pending_action
            self._pending_expires_at = time.monotonic() + config.WIN_CONFIRM_TIMEOUT_S
            self._emit_response(result.message)
        elif result.status is ActionStatus.SUCCESS and result.ok:
            # Summarize live web search snippets concisely with Ollama when available.
            if (result.execution_method == "ddg_html_search"
                    and self._ollama is not None
                    and result.data.get("results")):
                snippets = "\n".join(
                    f"- {r.get('title', '')}: {r.get('snippet', '')}"
                    for r in result.data["results"][:4]
                )
                query = result.data.get("query", "")
                self._queued_ai_prompt = (
                    f"Answer the user's web search '{query}' in 1 to 2 short spoken "
                    f"sentences using only these live search results (no URLs, no markdown):\n"
                    f"{snippets}"
                )
                return
            message = result.message
            if getattr(config, "SUGGESTIONS_ENABLED", True):
                suggestion = self._suggestions.for_action(self._last_action_request, result)
                if suggestion:
                    message = f"{message} {suggestion}"
            self._emit_response(message)
        else:
            self.states.set_state(AssistantState.ERROR)
            self.error.emit(result.message)

    def _on_action_failed(self, message: str) -> None:
        self.states.set_state(AssistantState.ERROR)
        self.error.emit(message)

    def _on_action_finished(self) -> None:
        if self._action_session is not None:
            self._action_session.deleteLater()
            self._action_session = None
        prompt, self._queued_ai_prompt = self._queued_ai_prompt, ""
        if prompt:
            self.ask_ai(prompt)
            return
        self._schedule_wake()

    def _on_vision_completed(self, result: VisionResult) -> None:
        if result.requires_confirmation and result.pending_action is not None:
            self._pending_vision_action = result.pending_action
            self._pending_expires_at = time.monotonic() + config.WIN_CONFIRM_TIMEOUT_S
            self._emit_response(result.message)
        elif result.ok:
            message = result.message
            if getattr(config, "SUGGESTIONS_ENABLED", True) and self._last_vision_action is not None:
                suggestion = self._suggestions.for_vision(
                    self._last_vision_action.action,
                    result.ok,
                    result.requires_confirmation,
                )
                if suggestion:
                    message = f"{message} {suggestion}"
            self._emit_response(message)
        else:
            self.states.set_state(AssistantState.ERROR)
            self.error.emit(result.message)

    def _on_vision_failed(self, message: str) -> None:
        self.states.set_state(AssistantState.ERROR)
        self.error.emit(message)

    def _on_vision_finished(self) -> None:
        if self._vision_session is not None:
            self._vision_session.deleteLater()
            self._vision_session = None
        if self.states.state is AssistantState.THINKING:
            self.states.set_state(AssistantState.IDLE)
        self._schedule_wake()

    def _on_reply_failed(self, message: str) -> None:
        self._close_stream_queue()
        if self._speech_session is not None:
            self._speech_session.stop()
        self._pending_reply_text = ""
        self.states.set_state(AssistantState.ERROR)
        self.error.emit(message)

    def _on_reply_finished(self) -> None:
        if self._reply_session is not None:
            self._reply_session.deleteLater()
            self._reply_session = None
        self._close_stream_queue()
        queued, self._queued_action = self._queued_action, None
        if queued is not None:
            self.run_action(
                queued,
                original_command=self._last_prompt,
                transcription=self._last_prompt,
            )
        else:
            self._schedule_wake()

    def _on_speech_failed(self, message: str) -> None:
        pending, self._pending_reply_text = self._pending_reply_text, ""
        if pending and not self._stream_playback_started:
            self.reply.emit(pending)
        elif not pending and self._stream_chunks and not self._stream_playback_started:
            self.reply.emit(" ".join(self._stream_chunks))
        self.tts_error.emit(message)
        if self.states.state in (AssistantState.SPEAKING, AssistantState.THINKING):
            self.states.set_state(AssistantState.IDLE)

    def _on_speech_finished(self) -> None:
        if self._speech_session is not None:
            self._speech_session.deleteLater()
            self._speech_session = None
        self._pending_reply_text = ""
        self._stream_chunks.clear()
        self._stream_playback_started = False
        if self.states.state in (AssistantState.SPEAKING, AssistantState.THINKING):
            self.states.set_state(AssistantState.IDLE)
        self._schedule_wake()

    def _on_speaking_done(self) -> None:
        if self.states.state in (AssistantState.SPEAKING, AssistantState.THINKING):
            self.states.set_state(AssistantState.IDLE)
