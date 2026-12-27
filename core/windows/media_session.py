"""Read and control what Windows says is playing (the volume-flyout media card).

Browsers and music apps publish their title, artist and playing/paused status through
GlobalSystemMediaTransportControls. That makes two things possible that audio levels
and toggle keys cannot do: checking that the *requested* song is the one playing, and
pausing without the risk of resuming something that was already paused.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

COMMANDS = {
    "pause": "TryPauseAsync",
    "resume": "TryPlayAsync",
    "stop": "TryStopAsync",
    "next": "TrySkipNextAsync",
    "previous": "TrySkipPreviousAsync",
}

# The method and app id arrive through environment variables; the method is checked
# against the fixed list above and again inside the script.
_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
    if (-not $task.Wait(3000)) { throw 'timeout' }
    $task.Result
}
$mgr = Await ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
$method = $env:JARVIS_MEDIA_METHOD
$allowed = 'TryPauseAsync','TryPlayAsync','TryStopAsync','TrySkipNextAsync','TrySkipPreviousAsync'
if ($method -and ($allowed -contains $method)) {
    foreach ($s in $mgr.GetSessions()) {
        if ($s.SourceAppUserModelId -eq $env:JARVIS_MEDIA_APP) {
            $null = Await ($s.$method()) ([bool])
            break
        }
    }
    Start-Sleep -Milliseconds 500
}
$rows = @(foreach ($s in $mgr.GetSessions()) {
    try { $p = Await ($s.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties]) } catch { $p = $null }
    [pscustomobject]@{ app = $s.SourceAppUserModelId; title = [string]$p.Title; artist = [string]$p.Artist; status = [string]$s.GetPlaybackInfo().PlaybackStatus }
})
ConvertTo-Json -Compress -InputObject $rows
"""

# Words that say nothing about which song it is.
_NOISE = frozenset(
    "official video music audio lyric lyrics lyrical full song hd 4k the a an of and ft feat "
    "with by on in from youtube brave new".split())


def title_tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"\w+", (text or "").lower()) if t not in _NOISE}


def titles_match(expected: str, actual: str) -> bool:
    """True when ``actual`` is recognisably the same recording as ``expected``.

    Players shorten titles ("Believer" for "Imagine Dragons - Believer (Official Music
    Video)"), so the shorter title must be mostly contained in the longer one.
    """
    want, have = title_tokens(expected), title_tokens(actual)
    if not want or not have:
        return bool(expected) and expected.strip().lower() == (actual or "").strip().lower()
    return len(want & have) / min(len(want), len(have)) >= 0.6


@dataclass(frozen=True)
class MediaSession:
    app: str
    title: str
    artist: str
    status: str

    @property
    def playing(self) -> bool:
        return self.status.lower() == "playing"


class MediaSessions:
    """Windows media sessions. Every call returns the state *after* the call."""

    def __init__(self, runner=None, timeout_s: float = 8.0) -> None:
        self._runner = runner or self._run
        self._timeout_s = timeout_s

    def _run(self, env_vars: dict[str, str]) -> str:
        if os.name != "nt":
            raise OSError("Media sessions need Windows.")
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _SCRIPT],
            shell=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
            env={**os.environ, **env_vars}, timeout=self._timeout_s,
            creationflags=_CREATE_NO_WINDOW,
        )
        if proc.returncode != 0:
            raise OSError((proc.stderr or "media session query failed").strip()[:160])
        return proc.stdout

    def _query(self, env_vars: dict[str, str]) -> list[MediaSession] | None:
        try:
            rows = json.loads(self._runner(env_vars).strip() or "[]")
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        rows = rows if isinstance(rows, list) else [rows]
        return [MediaSession(str(r.get("app") or ""), str(r.get("title") or ""),
                             str(r.get("artist") or ""), str(r.get("status") or ""))
                for r in rows if isinstance(r, dict)]

    def list(self) -> list[MediaSession] | None:
        """Current sessions, or None when Windows could not be asked."""
        return self._query({"JARVIS_MEDIA_METHOD": "", "JARVIS_MEDIA_APP": ""})

    def control(self, command: str, app: str) -> list[MediaSession] | None:
        return self._query({"JARVIS_MEDIA_METHOD": COMMANDS[command], "JARVIS_MEDIA_APP": app})
