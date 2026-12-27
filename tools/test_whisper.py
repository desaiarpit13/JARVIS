"""Standalone faster-whisper evaluation script for JARVIS.

Does NOT modify or integrate into the main JARVIS pipeline.
Reuses ``core.audio.MicrophoneSource`` for live microphone capture and supports
saving, replaying, and comparing WAV recordings across Whisper models.

Examples:
    python tools/test_whisper.py --model base --duration 6
    python tools/test_whisper.py --model small --duration 6 --save tools/recordings/sample.wav
    python tools/test_whisper.py --model both --file tools/recordings/sample.wav --play
    python tools/test_whisper.py --model both --batch tools/recordings
"""

from __future__ import annotations

import argparse
import array
import ctypes
import ctypes.wintypes
import json
import os
import sys
import time
import wave
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
from core.audio import (
    MicrophoneError,
    MicrophoneSource,
    list_input_devices,
    resample_pcm16_to_float32,
)

MODELS_DIR = ROOT / "assets" / "models" / "whisper"
RECORDINGS_DIR = ROOT / "tools" / "recordings"
WHISPER_SAMPLE_RATE = 16000
DEFAULT_MODELS = ("base", "small")


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.wintypes.DWORD),
        ("PageFaultCount", ctypes.wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def get_memory_mb() -> tuple[float, float]:
    """Return (current_rss_mb, peak_rss_mb) for this process on Windows."""
    if sys.platform == "win32":
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.wintypes.HANDLE
        kernel32.K32GetProcessMemoryInfo.argtypes = [
            ctypes.wintypes.HANDLE,
            ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
            ctypes.wintypes.DWORD,
        ]
        kernel32.K32GetProcessMemoryInfo.restype = ctypes.wintypes.BOOL
        proc = kernel32.GetCurrentProcess()
        if kernel32.K32GetProcessMemoryInfo(
            proc, ctypes.byref(counters), counters.cb
        ):
            mib = 1024 * 1024
            return counters.WorkingSetSize / mib, counters.PeakWorkingSetSize / mib
    return 0.0, 0.0


def resolve_device_arg(raw: str | None):
    """Interpret --device as an integer index, a name substring, or None."""
    if raw is None:
        return config.MIC_DEVICE
    try:
        return int(raw)
    except ValueError:
        return raw


def model_cache_size_mb(model_name: str, download_root: Path) -> float | None:
    """Measure unique file bytes cached for a Systran faster-whisper model."""
    repo_dir = download_root / f"models--Systran--faster-whisper-{model_name}"
    if not repo_dir.exists():
        matches = [p for p in download_root.glob(f"*{model_name}*") if p.is_dir()]
        if not matches:
            return None
        repo_dir = matches[0]

    def _dir_bytes(directory: Path) -> int:
        if not directory.exists():
            return 0
        total = 0
        seen: set[tuple[int, int]] = set()
        for path in directory.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            if path.suffix == ".incomplete":
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            key = (st.st_ino, st.st_size)
            if st.st_ino and key in seen:
                continue
            seen.add(key)
            total += st.st_size
        return total

    # On Windows without symlinks, huggingface_hub stores final files in snapshots/.
    blobs_bytes = _dir_bytes(repo_dir / "blobs")
    if blobs_bytes > 0:
        return blobs_bytes / (1024 * 1024)
    snap_bytes = _dir_bytes(repo_dir / "snapshots")
    if snap_bytes > 0:
        return snap_bytes / (1024 * 1024)
    return _dir_bytes(repo_dir) / (1024 * 1024)


def is_model_cached(model_name: str, download_root: Path) -> bool:
    repo_dir = download_root / f"models--Systran--faster-whisper-{model_name}"
    if not repo_dir.exists():
        return False
    return any(repo_dir.glob("snapshots/*/model.bin"))


def pcm16_peak(pcm: bytes) -> int:
    if len(pcm) < 2:
        return 0
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    return max((abs(s) for s in samples), default=0)


def pcm16_to_float32(pcm: bytes, sample_rate: int):
    """Convert 16-bit mono PCM bytes to 16 kHz float32 numpy array."""
    return resample_pcm16_to_float32(pcm, sample_rate, WHISPER_SAMPLE_RATE)


def record_microphone(duration_s: float, device=None) -> tuple[bytes, int, int]:
    """Capture mono 16-bit PCM using JARVIS's existing MicrophoneSource."""
    source = MicrophoneSource(device)
    chunks: list[bytes] = []
    peak_overall = 0
    try:
        source.open()
        rate = source.sample_rate
        print(f"Recording {duration_s:.1f} s at {rate} Hz... Speak now!")
        end = time.monotonic() + duration_s
        last_print = 0.0
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            data = source.read(timeout=min(0.1, remaining))
            if not data:
                continue
            chunks.append(data)
            block_peak = pcm16_peak(data)
            peak_overall = max(peak_overall, block_peak)
            now = time.monotonic()
            if now - last_print >= 0.4:
                bars = "#" * min(30, block_peak // 300)
                print(f"  [{duration_s - remaining:4.1f}s] level {block_peak:5d} {bars}",
                      end="\r", flush=True)
                last_print = now
        source.close()
        for tail in source.drain():
            chunks.append(tail)
            peak_overall = max(peak_overall, pcm16_peak(tail))
        print(" " * 60, end="\r")
        print(f"Recording complete (peak={peak_overall}/32767).")
        return b"".join(chunks), rate, peak_overall
    finally:
        source.close()


def save_wav(path: Path, pcm: bytes, sample_rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)


def load_wav(path: Path) -> tuple[bytes, int, int]:
    """Load a PCM WAV file as mono 16-bit PCM bytes."""
    import numpy as np

    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if sampwidth != 2:
        raise ValueError(f"Unsupported WAV sample width {sampwidth * 8}-bit in {path} "
                         "(expected 16-bit PCM).")
    if channels == 1:
        pcm = raw
    else:
        samples = np.frombuffer(raw, dtype=np.int16).reshape(-1, channels)
        mono = samples.mean(axis=1).astype(np.int16)
        pcm = mono.tobytes()
    return pcm, rate, pcm16_peak(pcm)


def play_pcm(pcm: bytes, sample_rate: int) -> None:
    import numpy as np
    import sounddevice as sd

    audio = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype=np.int16)
    print(f"Playing audio ({len(audio) / sample_rate:.2f} s)...")
    sd.play(audio, samplerate=sample_rate)
    sd.wait()


@dataclass
class RunResult:
    model: str
    compute_type: str
    device: str
    audio_source: str
    audio_duration_s: float
    audio_peak: int
    model_size_mb: float | None
    load_time_s: float
    transcribe_time_s: float
    cpu_time_s: float
    cpu_pct_of_one_core: float
    rtf: float
    language: str
    language_prob: float
    rss_before_mb: float
    rss_after_load_mb: float
    rss_after_transcribe_mb: float
    peak_rss_mb: float
    text: str


def load_whisper_model(
    model_name: str,
    compute_type: str,
    threads: int,
    download_root: Path,
    offline: bool,
):
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    from faster_whisper import WhisperModel

    download_root.mkdir(parents=True, exist_ok=True)
    cached = is_model_cached(model_name, download_root)
    if cached:
        print(f"\nLoading cached model '{model_name}' (cpu, {compute_type}) from {download_root}...")
    elif offline:
        raise FileNotFoundError(
            f"Model '{model_name}' is not cached in {download_root} and --offline was set."
        )
    else:
        print(f"\nModel '{model_name}' not cached yet; downloading to {download_root}...")

    rss_before, _ = get_memory_mb()
    t0 = time.perf_counter()
    model = WhisperModel(
        model_name,
        device="cpu",
        compute_type=compute_type,
        cpu_threads=threads,
        download_root=str(download_root),
        local_files_only=offline,
    )
    load_time = time.perf_counter() - t0
    rss_after_load, _ = get_memory_mb()
    size_mb = model_cache_size_mb(model_name, download_root)
    size_text = f"{size_mb:.1f} MB" if size_mb is not None else "unknown"
    print(f"Loaded '{model_name}' in {load_time:.2f} s "
          f"(disk: {size_text}, RSS: {rss_before:.1f} -> {rss_after_load:.1f} MB)")
    return model, load_time, size_mb, rss_before, rss_after_load


def transcribe_clip(
    model,
    model_name: str,
    compute_type: str,
    load_time: float,
    size_mb: float | None,
    rss_before: float,
    rss_after_load: float,
    audio_source: str,
    pcm: bytes,
    sample_rate: int,
    audio_peak: int,
    language: str | None,
    beam_size: int,
    vad_filter: bool,
    initial_prompt: str | None,
    runs: int,
) -> RunResult:
    audio = pcm16_to_float32(pcm, sample_rate)
    duration_s = len(audio) / WHISPER_SAMPLE_RATE if len(audio) else 0.0

    best_text = ""
    info_lang = "?"
    info_prob = 0.0
    total_wall = 0.0
    total_cpu = 0.0

    for run_idx in range(max(1, runs)):
        wall_start = time.perf_counter()
        cpu_start = time.process_time()
        vad_params = (
            {
                "min_silence_duration_ms": config.WHISPER_VAD_MIN_SILENCE_MS,
                "speech_pad_ms": config.WHISPER_VAD_SPEECH_PAD_MS,
            }
            if vad_filter else None
        )
        segments, info = model.transcribe(
            audio,
            beam_size=beam_size,
            language=language,
            vad_filter=vad_filter,
            vad_parameters=vad_params,
            initial_prompt=initial_prompt,
        )
        parts = [seg.text.strip() for seg in segments if seg.text.strip()]
        cpu_elapsed = time.process_time() - cpu_start
        wall_elapsed = time.perf_counter() - wall_start
        total_wall += wall_elapsed
        total_cpu += cpu_elapsed
        best_text = " ".join(parts)
        info_lang = info.language
        info_prob = info.language_probability
        if runs > 1:
            print(f"  run {run_idx + 1}/{runs}: {wall_elapsed:.3f}s wall, {cpu_elapsed:.3f}s CPU")

    avg_wall = total_wall / max(1, runs)
    avg_cpu = total_cpu / max(1, runs)
    rtf = avg_wall / duration_s if duration_s > 0 else 0.0
    cpu_pct = (avg_cpu / avg_wall * 100.0) if avg_wall > 0 else 0.0
    rss_after, peak_rss = get_memory_mb()

    return RunResult(
        model=model_name,
        compute_type=compute_type,
        device="cpu",
        audio_source=audio_source,
        audio_duration_s=round(duration_s, 3),
        audio_peak=audio_peak,
        model_size_mb=round(size_mb, 2) if size_mb is not None else None,
        load_time_s=round(load_time, 3),
        transcribe_time_s=round(avg_wall, 3),
        cpu_time_s=round(avg_cpu, 3),
        cpu_pct_of_one_core=round(cpu_pct, 1),
        rtf=round(rtf, 3),
        language=info_lang,
        language_prob=round(info_prob, 3),
        rss_before_mb=round(rss_before, 1),
        rss_after_load_mb=round(rss_after_load, 1),
        rss_after_transcribe_mb=round(rss_after, 1),
        peak_rss_mb=round(peak_rss, 1),
        text=best_text,
    )


def print_result(r: RunResult) -> None:
    print("-" * 72)
    print(f"Model        : {r.model} ({r.device}, {r.compute_type})"
          f"  | disk: {r.model_size_mb if r.model_size_mb is not None else '?'} MB")
    print(f"Audio        : {r.audio_source} ({r.audio_duration_s:.2f} s, peak={r.audio_peak})")
    print(f"Language     : {r.language} (p={r.language_prob:.3f})")
    print(f"Timing       : load={r.load_time_s:.2f} s | transcribe={r.transcribe_time_s:.3f} s "
          f"| RTF={r.rtf:.2f}x")
    cores = os.cpu_count() or 1
    cpu_total_pct = r.cpu_pct_of_one_core / cores
    print(f"CPU          : {r.cpu_time_s:.3f} s CPU time "
          f"({r.cpu_pct_of_one_core:.0f}% of 1 core, ~{cpu_total_pct:.0f}% of {cores} logical cores)")
    print(f"RAM (RSS)    : load={r.rss_after_load_mb:.1f} MB "
          f"(+{r.rss_after_load_mb - r.rss_before_mb:.1f} MB) | "
          f"after={r.rss_after_transcribe_mb:.1f} MB | peak={r.peak_rss_mb:.1f} MB")
    print(f"Transcript   : {r.text or '<empty>'}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Standalone faster-whisper benchmark & quality test tool."
    )
    p.add_argument("--model", choices=["base", "small", "both"], default="base",
                   help="Multilingual Whisper model to test (default: base).")
    p.add_argument("--duration", type=float, default=6.0,
                   help="Recording duration in seconds when capturing from mic (default: 6.0).")
    p.add_argument("--device", default=None,
                   help="Microphone index or substring (default: config.MIC_DEVICE).")
    p.add_argument("--list-mics", action="store_true",
                   help="List available input devices and exit.")
    p.add_argument("--file", type=Path, default=None,
                   help="Transcribe an existing WAV file instead of recording.")
    p.add_argument("--batch", type=Path, default=None,
                   help="Transcribe all .wav files in a directory.")
    p.add_argument("--save", type=Path, default=None,
                   help="Save live microphone recording to this WAV path.")
    p.add_argument("--play", action="store_true",
                   help="Play back the recorded or loaded audio clip.")
    p.add_argument("--compute-type", default="int8",
                   help="CTranslate2 compute type (default: int8).")
    p.add_argument("--threads", type=int, default=config.WHISPER_CPU_THREADS,
                   help=f"CPU threads for CTranslate2 (default: {config.WHISPER_CPU_THREADS}).")
    p.add_argument("--language", default=None,
                   help="ISO language code (e.g. en, hi). Default: auto-detect.")
    p.add_argument("--beam-size", type=int, default=config.WHISPER_BEAM_SIZE,
                   help=f"Whisper beam size (default: {config.WHISPER_BEAM_SIZE}).")
    p.add_argument("--vad", action=argparse.BooleanOptionalAction,
                   default=config.WHISPER_VAD_FILTER,
                   help="Enable/disable Silero VAD filter (default: enabled).")
    p.add_argument("--prompt", default=None,
                   help="Optional initial prompt (e.g. ECE terms).")
    p.add_argument("--runs", type=int, default=1,
                   help="Repeat transcription N times to average latency.")
    p.add_argument("--offline", action="store_true",
                   help="Refuse to download models; use cached files only.")
    p.add_argument("--download-root", type=Path, default=MODELS_DIR,
                   help=f"Model cache folder (default: {MODELS_DIR}).")
    p.add_argument("--json", type=Path, default=None,
                   help="Write benchmark results as JSON to this path.")
    return p


def main() -> int:
    args = build_parser().parse_args()

    if args.list_mics:
        try:
            for index, name, api in list_input_devices():
                print(f"{index:3}  {' '.join(name.split())}  [{api}]")
            return 0
        except MicrophoneError as error:
            print(f"ERROR: {error}", file=sys.stderr)
            return 1

    clips: list[tuple[str, bytes, int, int]] = []
    if args.batch is not None:
        wavs = sorted(args.batch.glob("*.wav"))
        if not wavs:
            print(f"No .wav files found in {args.batch}", file=sys.stderr)
            return 1
        for wav in wavs:
            pcm, rate, peak = load_wav(wav)
            clips.append((str(wav), pcm, rate, peak))
    elif args.file is not None:
        pcm, rate, peak = load_wav(args.file)
        clips.append((str(args.file), pcm, rate, peak))
        if args.play:
            play_pcm(pcm, rate)
    else:
        device = resolve_device_arg(args.device)
        try:
            pcm, rate, peak = record_microphone(args.duration, device)
        except MicrophoneError as error:
            print(f"ERROR: {error}", file=sys.stderr)
            return 1
        if args.save is not None:
            save_wav(args.save, pcm, rate)
            print(f"Saved recording to {args.save}")
            label = str(args.save)
        else:
            label = "microphone"
        if args.play:
            play_pcm(pcm, rate)
        clips.append((label, pcm, rate, peak))

    models = list(DEFAULT_MODELS) if args.model == "both" else [args.model]
    results: list[RunResult] = []

    for model_name in models:
        try:
            model, load_time, size_mb, rss_before, rss_after_load = load_whisper_model(
                model_name, args.compute_type, args.threads,
                args.download_root, args.offline,
            )
        except Exception as error:
            print(f"ERROR loading model '{model_name}': {error}", file=sys.stderr)
            return 1
        for label, pcm, rate, peak in clips:
            result = transcribe_clip(
                model=model,
                model_name=model_name,
                compute_type=args.compute_type,
                load_time=load_time,
                size_mb=size_mb,
                rss_before=rss_before,
                rss_after_load=rss_after_load,
                audio_source=label,
                pcm=pcm,
                sample_rate=rate,
                audio_peak=peak,
                language=args.language,
                beam_size=args.beam_size,
                vad_filter=args.vad,
                initial_prompt=args.prompt,
                runs=args.runs,
            )
            results.append(result)
            print_result(result)
        del model

    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps([asdict(r) for r in results], indent=2),
                             encoding="utf-8")
        print(f"\nSaved JSON report to {args.json}")

    print("-" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
