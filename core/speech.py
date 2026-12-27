"""Offline speech-to-text using Vosk (no audio capture and no UI here).

To use a different engine later, provide the same three things: ``is_loaded``,
``load()`` and ``stream(sample_rate)`` returning feed/partial/finish.
"""

import json
import threading
from pathlib import Path


class RecognitionError(Exception):
    """A problem the user can understand and act on."""


class SpeechRecognizer:
    """Holds the model. Loading takes a moment, so it is done once, off the UI."""

    def __init__(self, model_dir: Path) -> None:
        self.model_dir = Path(model_dir)
        self._model = None
        self._lock = threading.Lock()

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def load(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            if not (self.model_dir / "am" / "final.mdl").is_file():
                raise RecognitionError(
                    f"Speech model not found in {self.model_dir}. "
                    "See README.md, 'Speech model'.")
            try:
                import vosk
                vosk.SetLogLevel(-1)    # silence Kaldi's console chatter
                self._model = vosk.Model(str(self.model_dir))
            except Exception as error:  # Vosk raises plain Exception
                raise RecognitionError(
                    f"Could not load the speech model: {error}") from error

    def stream(self, sample_rate: int) -> "RecognitionStream":
        self.load()
        import vosk
        return RecognitionStream(vosk.KaldiRecognizer(self._model, sample_rate))


class RecognitionStream:
    """Recognition of one continuous recording."""

    def __init__(self, recognizer) -> None:
        self._rec = recognizer

    def feed(self, data: bytes) -> str | None:
        """Add audio. Returns the sentence if a pause just completed one."""
        if self._rec.AcceptWaveform(data):
            return json.loads(self._rec.Result()).get("text", "")
        return None

    def partial(self) -> str:
        return json.loads(self._rec.PartialResult()).get("partial", "")

    def finish(self) -> str:
        """Text for whatever was said since the last completed sentence."""
        return json.loads(self._rec.FinalResult()).get("text", "")
