# JARVIS

Floating desktop orb with offline speech recognition (multilingual Whisper by default, legacy Vosk fallback), local Ollama AI (`Qwen3.5-2B`), neural offline TTS (`Kokoro-82M`), Windows control, and local computer vision.

## Setup (PowerShell)

```powershell
Set-Location H:\JARVIS
uv venv --python 3.14 .venv      # skip if .venv already exists
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
```

## Speech models (offline)

- **Default engine (`STT_ENGINE = "whisper"` in `config.py`):** multilingual `faster-whisper` (`small`, CPU `int8`, `cpu_threads=4`, `beam_size=5`, auto-detect language for English/Hinglish, speech-preserving Silero VAD), cached in `assets/models/whisper/`.
- **Legacy fallback (`STT_ENGINE = "vosk"`):** `vosk-model-small-en-in-0.4` in `assets/models/vosk-model-small-en-in-0.4/`.

Recognition runs completely offline (`WHISPER_OFFLINE_ONLY = True`).

To download a Whisper model once (if not cached yet):

```powershell
.\.venv\Scripts\python.exe tools\test_whisper.py --model small --duration 4
```

## Run

```powershell
.\.venv\Scripts\python.exe main.py
```

Click the orb, speak normally, then click again to stop and transcribe. Drag to move, right-click for the menu, ESC (with the orb focused) to exit.

## Choosing and testing a microphone

```powershell
.\.venv\Scripts\python.exe main.py --list-mics
```

`MIC_PREFER_WASAPI = True` prefers native WASAPI capture when available (resampled cleanly to 16 kHz via PyAV) and falls back to the Windows default automatically. Set `MIC_DEVICE` in `config.py` to an index or part of a name if needed.

Check live input level while speaking:

```powershell
.\.venv\Scripts\python.exe main.py --mic-test
```

Normal speech should pass 1000 without staying pegged above 32000. If nothing is recognized or soft leading consonants are clipped, check Windows Sound settings for `Microphone Array` (input volume, mute key, and **Audio Enhancements** / aggressive noise gating) and Privacy & security > Microphone.

## Benchmark standalone Whisper

```powershell
.\.venv\Scripts\python.exe tools\test_whisper.py --model small --file tools\recordings\my_voice.wav --offline
.\.venv\Scripts\python.exe tools\test_whisper.py --model both --duration 8 --save tools\recordings\sample.wav --play
```

## Run tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Orb states

| Colour / motion | Meaning |
|---|---|
| Slow breathing | Idle, microphone off |
| Expanding rings | Listening, microphone on |
| Orbiting dots | Loading the model, transcribing, thinking, or running an action |
| Red | Error; click to retry |

## Layout

| File | Role |
|---|---|
| `core/audio.py` | Microphone capture, WASAPI preference, status logging, anti-aliased resampling |
| `core/whisper_speech.py` | Default multilingual `faster-whisper` CPU INT8 recognizer |
| `core/speech.py` | Legacy Vosk speech-to-text |
| `core/listener.py` | Background thread supporting streaming and utterance recognizers |
| `core/ollama_client.py` | Local Ollama client (`jarvis:latest` — `Qwen3.5-2B` Q4_K_M) |
| `core/tts.py` | Offline neural TTS (`Kokoro-82M` INT8 ONNX, legacy SAPI fallback) |
| `core/windows/` | Phase 6 allowlisted Windows control |
| `core/vision/` | Phase 7 local screen capture, WinRT OCR, UI Automation, safe navigation |
| `core/assistant.py` | Coordinator & state machine |
| `interface/` | Orb, caption, animations |
