"""Microphone capture and safe PCM helpers (no speech recognition or UI).

Audio arrives on PortAudio's own callback thread and is queued; ``read`` hands
it to whoever is consuming it. Output is 16-bit mono PCM.
"""

import array
import logging
import math
import queue
import time

import config

log = logging.getLogger("jarvis")


class MicrophoneError(Exception):
    """A problem the user can understand and act on."""


PRIVACY_HINT = ("Check Windows Settings > Privacy & security > Microphone "
                "(allow desktop apps), and that the mic is not muted.")


def pcm16_peak(data: bytes) -> int:
    """Return max absolute sample amplitude (0..32768) for 16-bit mono PCM."""
    usable = len(data) - (len(data) % 2)
    if usable <= 0:
        return 0
    samples = array.array("h")
    samples.frombytes(data[:usable])
    return max((abs(s) for s in samples), default=0)


def pcm16_rms(data: bytes) -> float:
    """Return RMS sample amplitude for 16-bit mono PCM."""
    usable = len(data) - (len(data) % 2)
    if usable <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(data[:usable])
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def pcm16_clip_ratio(data: bytes, threshold: int | None = None) -> float:
    """Fraction of samples at or above ``threshold`` (default: config.MIC_CLIP_PEAK)."""
    usable = len(data) - (len(data) % 2)
    if usable <= 0:
        return 0.0
    limit = config.MIC_CLIP_PEAK if threshold is None else threshold
    samples = array.array("h")
    samples.frombytes(data[:usable])
    clipped = sum(1 for s in samples if abs(s) >= limit)
    return clipped / len(samples)


def resample_pcm16_to_float32(pcm: bytes, src_rate: int, dst_rate: int = 16000):
    """Convert mono 16-bit PCM bytes to normalized float32 at ``dst_rate`` Hz.

    Uses PyAV's band-limited FIR resampler when ``src_rate != dst_rate`` so
    downsampling from 44.1/48 kHz avoids aliasing. Falls back to linear
    interpolation only if PyAV is unavailable.
    """
    import numpy as np

    usable = len(pcm) - (len(pcm) % 2)
    if usable <= 0:
        return np.zeros(0, dtype=np.float32)
    samples = np.frombuffer(pcm[:usable], dtype=np.int16)
    if src_rate == dst_rate or samples.size == 0:
        return samples.astype(np.float32) / 32768.0

    try:
        import av

        frame = av.AudioFrame.from_ndarray(
            samples.reshape(1, -1), format="s16", layout="mono"
        )
        frame.sample_rate = int(src_rate)
        resampler = av.audio.resampler.AudioResampler(
            format="fltp", layout="mono", rate=int(dst_rate)
        )
        out_frames = list(resampler.resample(frame))
        out_frames.extend(resampler.resample(None))
        if out_frames:
            chunks = [f.to_ndarray().reshape(-1) for f in out_frames]
            return np.concatenate(chunks).astype(np.float32, copy=False)
    except Exception:
        log.debug("PyAV resampler unavailable; falling back to linear interp",
                  exc_info=True)

    audio = samples.astype(np.float32) / 32768.0
    out_len = max(1, int(round(audio.size * dst_rate / src_rate)))
    x_old = np.linspace(0.0, 1.0, num=audio.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=out_len, endpoint=False)
    return np.interp(x_new, x_old, audio).astype(np.float32)


class StreamingPCMResampler:
    """Stateful mono 16-bit PCM resampler (keeps filter continuity across blocks)."""

    def __init__(self, src_rate: int, dst_rate: int = 16000) -> None:
        self.src_rate = int(src_rate)
        self.dst_rate = int(dst_rate)
        self._av = None
        self._resampler = None
        if self.src_rate != self.dst_rate:
            try:
                import av

                self._av = av
                self._resampler = av.audio.resampler.AudioResampler(
                    format="s16", layout="mono", rate=self.dst_rate
                )
            except Exception:
                log.debug("PyAV streaming resampler unavailable; using linear fallback",
                          exc_info=True)

    def resample(self, pcm: bytes) -> bytes:
        usable = len(pcm) - (len(pcm) % 2)
        if usable <= 0:
            return b""
        if self.src_rate == self.dst_rate:
            return pcm[:usable]
        import numpy as np

        samples = np.frombuffer(pcm[:usable], dtype=np.int16)
        if samples.size == 0:
            return b""
        if self._resampler is not None and self._av is not None:
            try:
                frame = self._av.AudioFrame.from_ndarray(
                    samples.reshape(1, -1), format="s16", layout="mono"
                )
                frame.sample_rate = self.src_rate
                out_frames = list(self._resampler.resample(frame))
                if not out_frames:
                    return b""
                chunks = [f.to_ndarray().reshape(-1) for f in out_frames]
                return np.concatenate(chunks).astype(np.int16, copy=False).tobytes()
            except Exception:
                log.debug("PyAV streaming resample failed; resetting to linear",
                          exc_info=True)
                self._resampler = None
        audio = samples.astype(np.float32)
        out_len = max(1, int(round(audio.size * self.dst_rate / self.src_rate)))
        x_old = np.linspace(0.0, 1.0, num=audio.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=out_len, endpoint=False)
        return np.clip(np.interp(x_new, x_old, audio), -32768, 32767).astype(np.int16).tobytes()

    def reset(self) -> None:
        if self._av is not None and self.src_rate != self.dst_rate:
            try:
                self._resampler = self._av.audio.resampler.AudioResampler(
                    format="s16", layout="mono", rate=self.dst_rate
                )
            except Exception:
                self._resampler = None


def _sounddevice():
    try:
        import sounddevice
    except (ImportError, OSError) as error:
        raise MicrophoneError(f"Audio library unavailable: {error}. "
                              "Run: pip install -r requirements.txt") from error
    return sounddevice


def list_input_devices() -> list[tuple[int, str, str]]:
    """(index, name, host API) for every device that can record."""
    sd = _sounddevice()
    apis = sd.query_hostapis()
    return [(i, d["name"], apis[d["hostapi"]]["name"])
            for i, d in enumerate(sd.query_devices())
            if d["max_input_channels"] > 0]


def _prefer_wasapi_match(sd, default_index: int,
                         devices: list[tuple[int, str, str]]) -> int:
    """Prefer the WASAPI endpoint matching ``default_index`` if available."""
    if not getattr(config, "MIC_PREFER_WASAPI", False):
        return default_index
    default_name = ""
    default_api = ""
    for index, name, api in devices:
        if index == default_index:
            default_name = name.lower().strip()
            default_api = api
            break
    if "wasapi" in default_api.lower() or not default_name:
        return default_index
    # MME truncates device names to 31 chars, so compare by prefix.
    prefix = default_name[:20]
    for index, name, api in devices:
        if "wasapi" in api.lower() and name.lower().strip().startswith(prefix):
            return index
    return default_index


def _resolve_device(sd, wanted):
    """Turn config.MIC_DEVICE (None, index or part of a name) into an index."""
    devices = list_input_devices()
    if not devices:
        raise MicrophoneError("No microphone found. Connect one and click again.")
    if wanted is None:
        default = sd.default.device[0]
        chosen = default if default >= 0 else devices[0][0]
        return _prefer_wasapi_match(sd, chosen, devices)
    for index, name, _api in devices:
        if wanted == index or (isinstance(wanted, str)
                               and wanted.lower() in name.lower()):
            return index
    raise MicrophoneError(f"Microphone {wanted!r} not found. "
                          "See: python main.py --list-mics")


class MicrophoneSource:
    """One recording: open(), read() repeatedly, close()."""

    def __init__(self, device=None) -> None:
        self.device = device
        self.sample_rate = config.SAMPLE_RATE
        self.device_name = ""
        self.host_api = ""
        self.status_warnings = 0
        self._stream = None
        self._queue: queue.Queue[bytes] = queue.Queue()
        self._last_data = 0.0
        self._opened = 0.0
        self._heard_signal = False
        self._last_status_log = 0.0

    def open(self) -> None:
        sd = _sounddevice()
        try:
            # Refresh PortAudio's device list so newly plugged mics are seen.
            sd._terminate()
            sd._initialize()
            index = _resolve_device(sd, self.device)
            fallback = sd.default.device[0] if self.device is None else index
            try:
                self._open_device(sd, index)
            except sd.PortAudioError:
                if fallback >= 0 and fallback != index:
                    log.warning("Preferred mic index %d failed; falling back to default %d",
                                index, fallback)
                    self.close()
                    self._open_device(sd, fallback)
                else:
                    raise
        except sd.PortAudioError as error:
            self.close()
            raise MicrophoneError(f"Could not open the microphone ({error}). "
                                  f"{PRIVACY_HINT}") from error

    def _open_device(self, sd, index: int) -> None:
        info = sd.query_devices(index)
        apis = sd.query_hostapis()
        self.device_name = info["name"]
        self.host_api = apis[info["hostapi"]]["name"]
        try:
            self._start(sd, index, config.SAMPLE_RATE)
        except sd.PortAudioError:
            # Some drivers (e.g. WASAPI) only record at their native rate.
            self.close()
            rate = int(info["default_samplerate"])
            self._start(sd, index, rate)
        log.info("Microphone opened: %s [%s] at %d Hz",
                 self.device_name, self.host_api, self.sample_rate)

    def _start(self, sd, index, rate) -> None:
        self.sample_rate = rate
        self._opened = self._last_data = time.monotonic()
        self._heard_signal = False
        self.status_warnings = 0
        self._stream = sd.RawInputStream(
            samplerate=rate, blocksize=max(1, rate // 10), device=index,
            channels=1, dtype="int16", callback=self._callback)
        self._stream.start()

    def _callback(self, data, _frames, _time, status) -> None:
        if status:
            self.status_warnings += 1
            now = time.monotonic()
            if now - self._last_status_log >= 5.0:
                self._last_status_log = now
                log.warning("Audio stream status: %s", status)
        self._queue.put(bytes(data))

    def read(self, timeout: float = 0.1) -> bytes | None:
        """Next block of audio, or None if nothing arrived within timeout."""
        try:
            data = self._queue.get(timeout=timeout)
        except queue.Empty:
            if time.monotonic() - self._last_data > config.MIC_TIMEOUT_S:
                raise MicrophoneError("The microphone stopped sending audio. "
                                      "Was it unplugged?")
            return None
        self._last_data = time.monotonic()
        if not self._heard_signal:
            # A blocked or hardware-muted mic often delivers pure zeros.
            if any(data):
                self._heard_signal = True
            elif self._last_data - self._opened > config.MIC_TIMEOUT_S:
                raise MicrophoneError(f"The microphone is silent. {PRIVACY_HINT}")
        return data

    def drain(self) -> list[bytes]:
        """Audio still queued after close()."""
        blocks = []
        while not self._queue.empty():
            blocks.append(self._queue.get_nowait())
        return blocks

    def close(self) -> None:
        stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            stream.stop()
        finally:
            stream.close()
