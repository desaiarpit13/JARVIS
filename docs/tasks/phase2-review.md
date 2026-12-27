# Task: review and harden Phase 2 (voice recognition)

Project: this folder. Windows, Python 3.14, PySide6, Vosk, sounddevice.
Read `README.md`, `main.py`, `config.py`, `core/` and `interface/` first.

## Do
1. Review the Phase 2 code (`core/audio.py`, `core/speech.py`, `core/listener.py`,
   `core/assistant.py`, `interface/caption.py`, the voice parts of `main.py`)
   for real defects: thread safety, stop/quit races, microphone and model error
   handling, UI blocking. Fix only what is actually wrong, with small edits.
2. A microphone that delivers a near-silent signal (peak sample of about 1-50 out
   of 32767, not exactly zero) passes the silence check, so the orb sits in
   "Listening" with no explanation. Show a non-fatal hint in the caption after a
   few seconds of this, suggesting `python main.py --mic-test`. Keep listening;
   do not switch to ERROR. Keep the threshold and delay in `config.py`.
3. Add `tests/test_voice.py` using only `unittest`, with fake audio sources and
   recognizers, so it needs no microphone, model or network. Cover: click
   start/stop states, error then retry, stop while the model is loading, and
   the new hint.

## Do not
- Add features (no wake word, LLM, TTS, automation).
- Change the orb visuals or animations.
- Touch `Modelfile`, `assets/`, `.venv/`, or delete any file.
- Add dependencies.
- Run shell commands; the reviewer runs the tests.

## Report
End with a short list: each defect found (file and line), what you changed,
and anything you noticed but left alone.
