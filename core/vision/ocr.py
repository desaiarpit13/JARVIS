"""Local, zero-dependency OCR using built-in Windows.Media.Ocr in memory.

Encodes screenshots to BMP bytes in RAM and pipes them via stdin to WinRT's
``InMemoryRandomAccessStream`` so no temporary image file is written to disk.
"""

import json
import subprocess
import threading
import time

import config
from core.vision.models import (
    CapturedImage,
    OcrLine,
    OcrResult,
    OcrWord,
    Rect,
    VisionCancelledError,
    VisionError,
)

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_WINRT_OCR_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Globalization.Language, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.DataWriter, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRT($op, $resultType) {
    $task = $asTaskGeneric.MakeGenericMethod($resultType).Invoke($null, @($op))
    $task.Wait()
    return $task.Result
}

$stdin = [Console]::OpenStandardInput()
$ms = New-Object System.IO.MemoryStream
$stdin.CopyTo($ms)
$bytes = $ms.ToArray()
$ms.Dispose()
if ($bytes.Length -lt 54) {
    Write-Output '{"language":"","lines":[]}'
    exit 0
}

$ras = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
$writer = New-Object Windows.Storage.Streams.DataWriter($ras.GetOutputStreamAt(0))
$writer.WriteBytes($bytes)
$null = Await-WinRT ($writer.StoreAsync()) ([uint32])
$null = Await-WinRT ($writer.FlushAsync()) ([bool])
$writer.DetachStream() | Out-Null
$writer.Dispose()
$ras.Seek(0)

$decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($ras)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$engine = $null
if ($env:JARVIS_OCR_LANG) {
    $lang = New-Object Windows.Globalization.Language($env:JARVIS_OCR_LANG)
    if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang)) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    }
}
if ($null -eq $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}
if ($null -eq $engine) {
    throw 'No Windows OCR language pack is installed.'
}

$result = Await-WinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
$linesOut = @()
foreach ($line in $result.Lines) {
    $wordsOut = @()
    $minX = [int]::MaxValue; $minY = [int]::MaxValue
    $maxX = 0; $maxY = 0
    foreach ($w in $line.Words) {
        $r = $w.BoundingRect
        $x = [int][math]::Round($r.X)
        $y = [int][math]::Round($r.Y)
        $wd = [int][math]::Round($r.Width)
        $ht = [int][math]::Round($r.Height)
        if ($x -lt $minX) { $minX = $x }
        if ($y -lt $minY) { $minY = $y }
        if (($x + $wd) -gt $maxX) { $maxX = $x + $wd }
        if (($y + $ht) -gt $maxY) { $maxY = $y + $ht }
        $wordsOut += @{ text = $w.Text; x = $x; y = $y; w = $wd; h = $ht }
    }
    if ($minX -eq [int]::MaxValue) { $minX = 0; $minY = 0 }
    $linesOut += @{
        text = $line.Text
        x = $minX; y = $minY; w = [math]::Max(0, $maxX - $minX); h = [math]::Max(0, $maxY - $minY)
        words = $wordsOut
    }
}
$payload = @{ language = $engine.RecognizerLanguage.LanguageTag; lines = $linesOut }
Write-Output ($payload | ConvertTo-Json -Depth 5 -Compress)
"""


def _terminate_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2.0)
    except OSError:
        pass


def _sort_reading_order(lines: list[OcrLine]) -> list[OcrLine]:
    """Sort OCR lines top-to-bottom in row bands, then left-to-right."""
    if not lines:
        return []
    avg_h = sum(max(10, line.rect.height) for line in lines) / len(lines)
    band = max(8, int(avg_h * 0.6))
    return sorted(lines, key=lambda ln: (ln.rect.top // band, ln.rect.left))


def _default_ocr_runner(bmp_bytes: bytes, language: str, timeout: float,
                        cancel_event: threading.Event | None) -> str:
    import os

    env = os.environ.copy()
    env["JARVIS_OCR_LANG"] = language
    try:
        proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive",
             "-Command", _WINRT_OCR_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            creationflags=_CREATE_NO_WINDOW,
        )
    except OSError as error:
        raise VisionError(f"Could not start Windows OCR: {error}") from error

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def _drain(stream, bucket: list[bytes]) -> None:
        if stream is not None:
            try:
                bucket.append(stream.read())
            except OSError:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    try:
        if proc.stdin is not None:
            try:
                proc.stdin.write(bmp_bytes)
            except OSError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                _terminate_proc(proc)
                raise VisionCancelledError("OCR cancelled.")
            if time.monotonic() >= deadline:
                _terminate_proc(proc)
                raise VisionError(f"OCR timed out after {timeout:.0f}s.")
            time.sleep(0.05)

        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        if cancel_event is not None and cancel_event.is_set():
            raise VisionCancelledError("OCR cancelled.")
        if proc.returncode != 0:
            detail = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
            raise VisionError(
                f"Windows OCR failed (code {proc.returncode})"
                + (f": {detail[:240]}" if detail else ".")
            )
        return b"".join(out_chunks).decode("utf-8", errors="replace").strip()
    finally:
        _terminate_proc(proc)


class WindowsOcrEngine:
    """Offline OCR powered by built-in Windows.Media.Ocr (no temp files)."""

    def __init__(self, language: str = config.VISION_OCR_LANGUAGE,
                 timeout_s: float = config.VISION_OCR_TIMEOUT_S,
                 runner=None) -> None:
        self.language = language
        self.timeout_s = float(timeout_s)
        self._runner = runner or _default_ocr_runner

    def extract_text(self, image: CapturedImage,
                     cancel_event: threading.Event | None = None) -> OcrResult:
        if cancel_event is not None and cancel_event.is_set():
            raise VisionCancelledError("OCR cancelled.")
        if image is None or image.width <= 0 or image.height <= 0 or not image.bgra_bytes:
            return OcrResult(text="", lines=(), language=self.language)
        if image.is_blank():
            return OcrResult(text="", lines=(), language=self.language)

        bmp = image.to_bmp_bytes()
        raw_json = self._runner(bmp, self.language, self.timeout_s, cancel_event)
        if not raw_json:
            return OcrResult(text="", lines=(), language=self.language)
        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError as error:
            raise VisionError(f"OCR returned invalid JSON: {error}") from error

        raw_lines = payload.get("lines") or []
        if isinstance(raw_lines, dict):
            raw_lines = [raw_lines]

        lines: list[OcrLine] = []
        ox, oy = image.left, image.top
        for item in raw_lines:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text", "")).strip()
            if not text:
                continue
            raw_words = item.get("words") or []
            if isinstance(raw_words, dict):
                raw_words = [raw_words]
            words = tuple(
                OcrWord(
                    text=str(w.get("text", "")),
                    rect=Rect(
                        ox + int(w.get("x", 0)),
                        oy + int(w.get("y", 0)),
                        int(w.get("w", 0)),
                        int(w.get("h", 0)),
                    ),
                )
                for w in raw_words
                if isinstance(w, dict) and str(w.get("text", "")).strip()
            )
            rect = Rect(
                ox + int(item.get("x", 0)),
                oy + int(item.get("y", 0)),
                int(item.get("w", 0)),
                int(item.get("h", 0)),
            )
            lines.append(OcrLine(text=text, rect=rect, words=words))

        ordered = _sort_reading_order(lines)
        full_text = "\n".join(line.text for line in ordered)
        return OcrResult(
            text=full_text,
            lines=tuple(ordered),
            language=str(payload.get("language", self.language)),
        )
