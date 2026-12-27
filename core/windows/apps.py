"""Allowlisted application lifecycle management with real window verification."""

import ctypes
import ctypes.wintypes
import difflib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import config
from core.windows.models import ActionResult, ActionStatus

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
_WM_CLOSE = 0x0010
_SUSPICIOUS_APP_RE = re.compile(r"[&|;`$<>\\/\"]|\.\.")
_SKIP_SHORTCUT_TOKENS = ("uninstall", "readme", "release notes", "documentation", "manual", "website", "license")


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.wintypes.DWORD),
        ("cntUsage", ctypes.wintypes.DWORD),
        ("th32ProcessID", ctypes.wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.wintypes.DWORD),
        ("cntThreads", ctypes.wintypes.DWORD),
        ("th32ParentProcessID", ctypes.wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _list_all_processes() -> dict[int, str]:
    """Return {pid: image_name} for all running processes.

    Uses a Toolhelp snapshot (about a millisecond). Spawning tasklist.exe took
    0.3-0.5 s per poll, which used up most of the open/close time budget.
    """
    if os.name != "nt":
        return {}
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
    entry_ptr = ctypes.POINTER(_PROCESSENTRY32W)
    kernel32.Process32FirstW.argtypes = [ctypes.wintypes.HANDLE, entry_ptr]
    kernel32.Process32FirstW.restype = ctypes.wintypes.BOOL
    kernel32.Process32NextW.argtypes = [ctypes.wintypes.HANDLE, entry_ptr]
    kernel32.Process32NextW.restype = ctypes.wintypes.BOOL
    kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return {}
    procs: dict[int, str] = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            procs[int(entry.th32ProcessID)] = entry.szExeFile
            more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return procs


def _default_folder_handler() -> str:
    """Image name of a third-party file manager registered to open folders, or "".

    Some file managers take over the ``Folder`` open verb. Launching explorer.exe
    then opens *their* window and no CabinetWClass window ever appears.
    """
    if os.name != "nt":
        return ""
    import winreg

    for verb in ("open", "explore"):
        try:
            command = winreg.QueryValue(
                winreg.HKEY_CURRENT_USER, rf"Software\Classes\Folder\shell\{verb}\command")
        except OSError:
            continue
        match = re.match(r'\s*(?:"([^"]+)"|(\S+))', command or "")
        image = os.path.basename((match.group(1) or match.group(2)) if match else "")
        if image and image.lower() != "explorer.exe":
            return image
    return ""


def _discover_installed_apps() -> list[dict[str, str]]:
    """Discover installed apps from Start Menu shortcuts, App Paths, and Get-StartApps."""
    apps: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(name: str, kind: str, target: str) -> None:
        norm = _normalize(name)
        if not norm or norm in seen:
            return
        if any(tok in norm for tok in _SKIP_SHORTCUT_TOKENS):
            return
        seen.add(norm)
        apps.append({"name": name.strip(), "norm": norm, "kind": kind, "target": target})

    # 1. Start Menu .lnk shortcuts
    for env_key in ("APPDATA", "ProgramData"):
        base = os.environ.get(env_key)
        if not base:
            continue
        root = Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if not root.is_dir():
            continue
        for lnk in root.rglob("*.lnk"):
            _add(lnk.stem, "lnk", str(lnk))

    # 2. Windows Registry App Paths
    if os.name == "nt":
        try:
            import winreg

            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths") as key:
                        count = winreg.QueryInfoKey(key)[0]
                        for i in range(count):
                            subname = winreg.EnumKey(key, i)
                            try:
                                with winreg.OpenKey(key, subname) as sub:
                                    exe_path = str(winreg.QueryValue(sub, None) or "").strip().strip('"')
                                    if exe_path and os.path.isfile(exe_path):
                                        stem = Path(subname).stem
                                        _add(stem, "exe", exe_path)
                            except OSError:
                                continue
                except OSError:
                    continue
        except ImportError:
            pass

    # 3. UWP / Microsoft Store apps via Get-StartApps
    try:
        proc = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress",
            ],
            shell=False,
            capture_output=True,
            text=True,
            timeout=10.0,
            creationflags=_CREATE_NO_WINDOW,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            if isinstance(data, dict):
                data = [data]
            for item in data:
                name = str(item.get("Name") or "").strip()
                app_id = str(item.get("AppID") or "").strip()
                if name and app_id:
                    _add(name, "uwp", app_id)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    return apps


def _match_catalog_app(query: str, catalog: list[dict[str, str]]) -> dict[str, str] | None:
    norm = _normalize(query)
    if not norm:
        return None
    # Exact match
    for item in catalog:
        if item["norm"] == norm:
            return item
    # Prefix match (prefer shortest name)
    prefixes = [i for i in catalog if i["norm"].startswith(norm + " ")]
    if not prefixes and len(norm) >= 4:     # "not" must not open "Notion"
        prefixes = [i for i in catalog if i["norm"].startswith(norm)]
    if prefixes:
        return min(prefixes, key=lambda i: len(i["norm"]))
    # Whole-word / substring match
    subs = [i for i in catalog if f" {norm} " in f" {i['norm']} "]
    if subs:
        return min(subs, key=lambda i: len(i["norm"]))
    # Fuzzy match
    names = [i["norm"] for i in catalog]
    close = difflib.get_close_matches(norm, names, n=1, cutoff=0.8)
    if close:
        for item in catalog:
            if item["norm"] == close[0]:
                return item
    return None


def _normalize(text: str) -> str:
    cleaned = re.sub(r"[^\w\s]", " ", text.lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"^(?:the|my|an|a)\s+(?=\S)", "", cleaned)    # "close the brave"
    for suffix in (" application", " app", " program"):
        if cleaned.endswith(suffix) and len(cleaned) > len(suffix):
            cleaned = cleaned[: -len(suffix)].strip()
    return cleaned


def _list_pids_by_image(image_names: tuple[str, ...]) -> list[int]:
    """Return running PIDs matching any Windows image name."""
    wanted = {name.lower() for name in image_names if name}
    return [pid for pid, image in _list_all_processes().items() if image.lower() in wanted]


def _enum_visible_windows() -> list[tuple[int, int, str, str]]:
    """Return list of (hwnd, pid, class_name, title) for visible top-level windows."""
    if os.name != "nt":
        return []
    windows: list[tuple[int, int, str, str]] = []
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    enum_proc_type = ctypes.WINFUNCTYPE(
        ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM
    )
    user32.EnumWindows.argtypes = [enum_proc_type, ctypes.wintypes.LPARAM]
    user32.EnumWindows.restype = ctypes.wintypes.BOOL
    user32.IsWindowVisible.argtypes = [ctypes.wintypes.HWND]
    user32.IsWindowVisible.restype = ctypes.wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [
        ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD)
    ]
    user32.GetWindowThreadProcessId.restype = ctypes.wintypes.DWORD
    user32.GetClassNameW.argtypes = [
        ctypes.wintypes.HWND, ctypes.wintypes.LPWSTR, ctypes.c_int
    ]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowTextLengthW.argtypes = [ctypes.wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [
        ctypes.wintypes.HWND, ctypes.wintypes.LPWSTR, ctypes.c_int
    ]
    user32.GetWindowTextW.restype = ctypes.c_int

    dwmapi = ctypes.WinDLL("dwmapi")
    dwmapi.DwmGetWindowAttribute.argtypes = [
        ctypes.wintypes.HWND, ctypes.wintypes.DWORD, ctypes.c_void_p, ctypes.wintypes.DWORD]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    def _is_cloaked(hwnd) -> bool:
        value = ctypes.wintypes.DWORD(0)
        hr = dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(value), 4)  # DWMWA_CLOAKED
        return hr == 0 and value.value != 0

    def _callback(hwnd, _lparam) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        proc_id = ctypes.wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls_buf, 128)
        # Suspended Store apps keep a "visible" but cloaked frame the user cannot see.
        # Other cloaked windows may just be on another virtual desktop, so keep those.
        if cls_buf.value in ("ApplicationFrameWindow", "Windows.UI.Core.CoreWindow") and _is_cloaked(hwnd):
            return True
        tlen = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if tlen > 0:
            tbuf = ctypes.create_unicode_buffer(tlen + 1)
            user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
            title = tbuf.value.strip()
        windows.append((int(hwnd), int(proc_id.value), cls_buf.value, title))
        return True

    user32.EnumWindows(enum_proc_type(_callback), 0)
    return windows


def _post_wm_close_hwnds(hwnds: list[int]) -> int:
    """Post WM_CLOSE to specific window handles (graceful; never force-kills)."""
    if os.name != "nt" or not hwnds:
        return 0
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.PostMessageW.argtypes = [
        ctypes.wintypes.HWND, ctypes.wintypes.UINT,
        ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM,
    ]
    user32.PostMessageW.restype = ctypes.wintypes.BOOL
    sent = 0
    for hwnd in hwnds:
        if user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0):
            sent += 1
    return sent


def _send_wm_close(pids: list[int]) -> int:
    """Post WM_CLOSE to all visible top-level windows belonging to ``pids``."""
    pid_set = set(pids)
    hwnds = [hwnd for hwnd, pid, _cls, _title in _enum_visible_windows() if pid in pid_set]
    return _post_wm_close_hwnds(hwnds)


def _graceful_taskkill(image_names: tuple[str, ...]) -> bool:
    """Send non-forced taskkill (without /F) for each image name."""
    sent = False
    for image in image_names:
        try:
            proc = subprocess.run(
                ["taskkill.exe", "/IM", image],
                shell=False,
                capture_output=True,
                text=True,
                timeout=5.0,
                creationflags=_CREATE_NO_WINDOW,
            )
            if proc.returncode == 0:
                sent = True
        except (OSError, subprocess.SubprocessError):
            continue
    return sent


class AppManager:
    """Open, check, verify, and gracefully close allowlisted Windows apps."""

    def __init__(self, registry: dict[str, dict[str, Any]] | None = None,
                 open_timeout_s: float = config.WIN_OPEN_TIMEOUT_S,
                 close_timeout_s: float = config.WIN_CLOSE_TIMEOUT_S,
                 launcher=None,
                 uri_opener=None,
                 pid_lister=None,
                 window_lister=None,
                 hwnd_closer=None,
                 window_closer=None,
                 taskkill_sender=None,
                 which_fn=None,
                 allow_dynamic: bool | None = None,
                 catalog_loader=None,
                 all_procs_lister=None,
                 file_opener=None,
                 focuser=None,
                 folder_handler=None) -> None:
        self._registry = dict(registry if registry is not None else config.WIN_APPS)
        self._open_timeout_s = max(0.0, float(open_timeout_s))
        self._close_timeout_s = max(0.0, float(close_timeout_s))
        self._launcher = launcher or self._default_launch
        self._focuser = focuser
        self._folder_handler = folder_handler
        self._uri_opener = uri_opener or self._default_open_uri
        self._file_opener = file_opener or self._default_open_uri
        self._pid_lister = pid_lister or _list_pids_by_image
        self._all_procs_lister = all_procs_lister or _list_all_processes
        self._window_lister = window_lister
        self._hwnd_closer = hwnd_closer or _post_wm_close_hwnds
        self._window_closer = window_closer or _send_wm_close
        self._taskkill_sender = taskkill_sender or _graceful_taskkill
        self._which = which_fn or shutil.which
        self._catalog_loader = catalog_loader or _discover_installed_apps
        self._catalog_cache: list[dict[str, str]] | None = None
        if allow_dynamic is None:
            self._allow_dynamic = (
                bool(getattr(config, "WIN_ALLOW_ANY_APP", False))
                and registry is None
                and launcher is None
                and uri_opener is None
                and which_fn is None
                and pid_lister is None
                and window_lister is None
            )
        else:
            self._allow_dynamic = bool(allow_dynamic)

        self._aliases: dict[str, str] = {}
        for key, spec in self._registry.items():
            self._aliases[_normalize(key)] = key
            label = spec.get("label")
            if isinstance(label, str):
                self._aliases[_normalize(label)] = key
            for alias in spec.get("aliases", ()):
                self._aliases[_normalize(alias)] = key

    def resolve(self, name: str) -> tuple[str, dict[str, Any]] | None:
        if not isinstance(name, str) or not name.strip():
            return None
        key = self._aliases.get(_normalize(name))
        if key is None:
            return None
        return key, self._registry[key]

    def list_apps(self) -> list[str]:
        return [spec.get("label", key) for key, spec in self._registry.items()]

    def _find_executable(self, spec: dict[str, Any]) -> str | None:
        exe = spec.get("executable")
        if exe:
            found = self._which(exe)
            if found:
                return found
            if os.path.isabs(exe) and os.path.isfile(exe):
                return exe
        for raw_candidate in spec.get("extra_paths", ()):
            candidate = os.path.expandvars(raw_candidate)
            if os.path.isfile(candidate):
                return candidate
        return None

    def _matching_windows(self, spec: dict[str, Any], pids: list[int]) -> list[tuple[int, int, str, str]]:
        """Find visible windows belonging to the app (including packaged UWP hosts)."""
        lister = self._window_lister
        if lister is None:
            # Skip real Win32 window enum when unit tests only mock pid_lister.
            if self._pid_lister is not _list_pids_by_image:
                return []
            lister = _enum_visible_windows

        pid_set = set(pids)
        host_classes = {c.lower() for c in spec.get("host_classes", ())}
        classes = {c.lower() for c in spec.get("window_classes", ())}
        titles = tuple(t.lower() for t in spec.get("window_title_contains", ()))
        close_windows_only = bool(spec.get("close_windows_only", False))
        handler = self._folder_handler_image() if spec.get("is_file_manager") else ""
        handler_pids = set(self._pid_lister((handler,))) if handler else set()

        matches: list[tuple[int, int, str, str]] = []
        for hwnd, pid, cls_name, title in lister():
            cls_low = cls_name.lower()
            title_low = title.lower()
            if close_windows_only:
                if (classes and cls_low in classes) or (pid in handler_pids and title):
                    matches.append((hwnd, pid, cls_name, title))
                continue
            # Match by PID first (standard Win32 / MSIX Paint / Notepad).
            if pid in pid_set:
                if not classes or cls_low in classes or title_low:
                    matches.append((hwnd, pid, cls_name, title))
                continue
            # Match packaged apps hosted inside ApplicationFrameHost (e.g. Calculator).
            if ((cls_low == "applicationframewindow" or cls_low in host_classes) and titles
                    and any(t in title_low for t in titles)):
                matches.append((hwnd, pid, cls_name, title))
        return matches

    def _folder_handler_image(self) -> str:
        """Third-party file manager image that replaces File Explorer, if any."""
        if self._folder_handler is not None:
            return self._folder_handler()
        return _default_folder_handler() if self._pid_lister is _list_pids_by_image else ""

    def _focus_existing(self, wins: list[tuple[int, int, str, str]]) -> bool:
        """Bring an already-open app to the front, which is what "open X" means to a user."""
        focuser = self._focuser
        if focuser is None:
            if self._window_lister is not None:
                return False        # unit tests with fake window handles
            from core.windows.app_interaction import bring_window_to_foreground
            focuser = bring_window_to_foreground
        titled = [w for w in wins if w[3]] or wins
        return bool(focuser(titled[0][0]))

    @staticmethod
    def _launch_console(argv: list[str]) -> None:
        """Start a console program in its own window.

        DETACHED_PROCESS gives cmd/powershell no console and an empty stdin, so
        they exit at once and nothing ever appears.
        """
        subprocess.Popen(argv, shell=False,
                         creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))

    @staticmethod
    def _default_launch(argv: list[str]) -> None:
        subprocess.Popen(
            argv,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP,
        )

    @staticmethod
    def _default_open_uri(uri: str) -> None:
        os.startfile(uri)  # noqa: S606 - strictly allowlisted URI from config

    def _should_verify_live_windows(self) -> bool:
        if self._window_lister is not None:
            return True
        return (
            self._pid_lister is _list_pids_by_image
            and self._launcher is self._default_launch
            and self._uri_opener is self._default_open_uri
        )

    def _get_catalog(self) -> list[dict[str, str]]:
        if self._catalog_cache is None:
            self._catalog_cache = self._catalog_loader()
        return self._catalog_cache

    def _dynamic_open(self, name: str) -> ActionResult:
        if not isinstance(name, str) or not name.strip() or _SUSPICIOUS_APP_RE.search(name):
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Application '{name}' is not allowed.",
                execution_method="safety_guard",
                failure_reason="invalid_app_name",
            )
        item = _match_catalog_app(name, self._get_catalog())
        if item is None:
            # Last resort: direct executable on PATH (e.g. "wt", "mspaint").
            cleaned_tok = _normalize(name).replace(" ", "")
            found = self._which(cleaned_tok) or self._which(cleaned_tok + ".exe")
            if found:
                item = {"name": name.strip(), "norm": _normalize(name), "kind": "exe", "target": found}
        if item is None:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not find an installed application named '{name}'.",
                execution_method="dynamic_discovery",
                failure_reason="app_not_found",
            )
        label = item["name"]
        kind = item["kind"]
        target = item["target"]
        live = (self._launcher is self._default_launch
                and self._file_opener is self._default_open_uri)
        before = {w[0] for w in _enum_visible_windows()} if live else set()
        existing = self._find_dynamic_targets(label)[0] if live else []
        try:
            if kind == "lnk":
                self._file_opener(target)
            elif kind == "uwp":
                self._launcher(["explorer.exe", f"shell:AppsFolder\\{target}"])
            else:
                self._launcher([target])
        except OSError as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not open {label}: {error}",
                data={"app": label, "kind": kind},
                execution_method="dynamic_launch",
                failure_reason=str(error),
            )
        data = {"app": label, "kind": kind, "target": target}
        if not live:
            return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=False,
                                message=f"Opened {label}.", data=data,
                                execution_method="dynamic_launch")
        deadline = time.monotonic() + self._open_timeout_s
        while time.monotonic() < deadline:
            time.sleep(0.2)
            wins = self._find_dynamic_targets(label)[0]
            fresh = [w for w in wins if w[0] not in before]
            if not fresh:
                # The window title may not contain the app name; accept a new titled window.
                fresh = [w for w in _enum_visible_windows() if w[0] not in before and w[3]]
            if fresh or existing:
                focused = self._focus_existing(fresh or existing)
                data.update(hwnds=[w[0] for w in (fresh or existing)], focused=focused)
                return ActionResult(ok=True, status=ActionStatus.SUCCESS, verified=True,
                                    message=f"Opened {label}.", data=data,
                                    execution_method="dynamic_launch")
        return ActionResult(
            ok=False, status=ActionStatus.PARTIAL, verified=False,
            message=f"I launched {label}, but no window appeared within {self._open_timeout_s:.0f} seconds.",
            data=data, execution_method="dynamic_launch", failure_reason="window_not_visible",
        )

    def _find_dynamic_targets(self, name: str) -> tuple[list[tuple[int, int, str, str]], dict[int, str], str]:
        norm = _normalize(name)
        if not norm:
            return [], {}, ""
        compact = norm.replace(" ", "")
        procs = self._all_procs_lister()
        protected = {p.lower() for p in getattr(config, "WIN_PROTECTED_PROCESSES", ())}
        own_pid = os.getpid()
        lister = self._window_lister or _enum_visible_windows

        matched_wins: list[tuple[int, int, str, str]] = []
        matched_procs: dict[int, str] = {}
        label = name.strip()
        for hwnd, pid, cls_name, title in lister():
            if pid == own_pid:
                continue
            img = procs.get(pid, "")
            img_low = img.lower()
            img_stem = _normalize(Path(img).stem) if img else ""
            title_norm = _normalize(title)
            if img_low in protected:
                continue
            if img_low == "explorer.exe":
                continue
            title_app = _normalize(re.split(r" [-\u2013\u2014|] ", title)[-1]) if title else ""
            if (norm == title_norm or f" {norm} " in f" {title_app} " or (img_stem and (norm in img_stem or compact == img_stem.replace(" ", "")))):
                matched_wins.append((hwnd, pid, cls_name, title))
                if img:
                    matched_procs[pid] = img
                    if label == name.strip() and title:
                        label = title.split(" - ")[-1].strip() or title
        if not matched_wins:
            for pid, img in procs.items():
                if pid == own_pid:
                    continue
                img_low = img.lower()
                if img_low in protected or img_low == "explorer.exe":
                    continue
                img_stem = _normalize(Path(img).stem)
                if img_stem and (img_stem == norm or compact == img_stem.replace(" ", "") or norm in img_stem):
                    matched_procs[pid] = img
                    label = Path(img).stem
        return matched_wins, matched_procs, label

    def _dynamic_is_running(self, name: str) -> ActionResult:
        if not isinstance(name, str) or not name.strip() or _SUSPICIOUS_APP_RE.search(name):
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Application '{name}' is not allowed.",
                execution_method="safety_guard", failure_reason="invalid_app_name",
            )
        wins, procs, label = self._find_dynamic_targets(name)
        running = bool(wins or procs)
        return ActionResult(
            ok=True, status=ActionStatus.SUCCESS, verified=True,
            message=f"{label} is currently running." if running else f"{name} is not running.",
            data={"app": label, "running": running, "pids": sorted(procs.keys()),
                  "window_count": len(wins)},
            execution_method="dynamic_process_check",
        )

    def _dynamic_close(self, name: str) -> ActionResult:
        if not isinstance(name, str) or not name.strip() or _SUSPICIOUS_APP_RE.search(name):
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Application '{name}' is not allowed.",
                execution_method="safety_guard", failure_reason="invalid_app_name",
            )
        protected = {p.lower() for p in getattr(config, "WIN_PROTECTED_PROCESSES", ())}
        if _normalize(name).replace(" ", "") + ".exe" in protected or _normalize(name) in ("windows", "system", "jarvis"):
            return ActionResult(
                ok=False, status=ActionStatus.FAILED,
                message=f"Closing {name} is blocked for safety.",
                execution_method="safety_guard", failure_reason="protected_process",
            )
        wins, procs, label = self._find_dynamic_targets(name)
        if not wins and not procs:
            return ActionResult(
                ok=True, status=ActionStatus.SUCCESS, verified=True,
                message=f"{name} is not running.",
                data={"app": name, "closed": False, "was_running": False},
                execution_method="dynamic_process_check",
            )
        if wins:
            self._hwnd_closer([w[0] for w in wins])
            method = "wm_close_dynamic"
        else:
            self._taskkill_sender(tuple(sorted(set(procs.values()))))
            method = "taskkill_graceful_dynamic"
        deadline = time.monotonic() + self._close_timeout_s
        while time.monotonic() < deadline:
            time.sleep(0.15)
            rem_wins, rem_procs, _ = self._find_dynamic_targets(name)
            if not rem_wins and (wins or not rem_procs):
                return ActionResult(
                    ok=True, status=ActionStatus.SUCCESS, verified=True,
                    message=f"Closed {label}.",
                    data={"app": label, "closed": True, "was_running": True},
                    execution_method=method,
                )
        rem_wins, rem_procs, _ = self._find_dynamic_targets(name)
        if not rem_wins and (wins or not rem_procs):
            return ActionResult(
                ok=True, status=ActionStatus.SUCCESS, verified=True,
                message=f"Closed {label}.",
                data={"app": label, "closed": True, "was_running": True},
                execution_method=method,
            )
        return ActionResult(
            ok=False, status=ActionStatus.FAILED, verified=False,
            message=(f"Sent a close request to {label}, but it is still open "
                     "(it may be asking to save changes or running in the background)."),
            data={"app": label, "closed": False, "was_running": True,
                  "remaining_pids": sorted(rem_procs.keys()),
                  "remaining_windows": len(rem_wins)},
            execution_method=method, failure_reason="still_running",
        )

    def open_app(self, name: str) -> ActionResult:
        entry = self.resolve(name)
        if entry is None:
            if self._allow_dynamic:
                return self._dynamic_open(name)
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=(f"Application '{name}' is not in the allowed app list. "
                         f"Allowed apps include: {', '.join(self.list_apps()[:6])}."),
                execution_method="allowlist_check",
                failure_reason="not_allowlisted",
            )
        key, spec = entry
        label = spec.get("label", key)
        process_names = tuple(spec.get("process_names", ()))
        close_windows_only = bool(spec.get("close_windows_only", False))
        verify_windows = self._should_verify_live_windows()

        # Check whether the app already has a visible window (avoid duplicate launches).
        if verify_windows:
            existing_pids = self._pid_lister(process_names) if process_names else []
            existing_wins = self._matching_windows(spec, existing_pids)
            if existing_wins:
                focused = self._focus_existing(existing_wins)
                return ActionResult(
                    ok=True,
                    status=ActionStatus.SUCCESS,
                    verified=True,
                    message=(f"{label} was already open, so I brought it to the front."
                             if focused else f"{label} is already open."),
                    data={"app": key, "already_running": True, "focused": focused,
                          "window_count": len(existing_wins),
                          "hwnds": [w[0] for w in existing_wins]},
                    execution_method="window_check",
                )

        uri = spec.get("uri")
        if uri:
            if not isinstance(uri, str) or not uri.startswith("ms-settings:"):
                return ActionResult(
                    ok=False,
                    status=ActionStatus.FAILED,
                    message=f"Refused to open unapproved URI for {label}.",
                    execution_method="uri_validation",
                    failure_reason="unapproved_uri",
                )
            try:
                self._uri_opener(uri)
            except OSError as error:
                return ActionResult(
                    ok=False,
                    status=ActionStatus.FAILED,
                    message=f"Could not open {label}: {error}",
                    execution_method="os_startfile_uri",
                    failure_reason=str(error),
                )
            if verify_windows and process_names:
                return self._verify_launched(key, label, spec, process_names,
                                             "os_startfile_uri", close_windows_only)
            return ActionResult(
                ok=True,
                status=ActionStatus.SUCCESS,
                verified=True,
                message=f"Opened {label}.",
                data={"app": key, "uri": uri},
                execution_method="os_startfile_uri",
            )

        path = self._find_executable(spec)
        if not path:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not find {label} on this computer.",
                data={"app": key},
                execution_method="which_lookup",
                failure_reason="executable_not_found",
            )
        args = [str(a) for a in spec.get("args", ())]
        launch = self._launcher
        if spec.get("console") and launch is self._default_launch:
            launch = self._launch_console
        before = ({w[0] for w in (self._window_lister or _enum_visible_windows)()}
                  if verify_windows else set())
        try:
            launch([path, *args])
        except OSError as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not open {label}: {error}",
                data={"app": key},
                execution_method="subprocess_popen",
                failure_reason=str(error),
            )

        if verify_windows and process_names:
            return self._verify_launched(key, label, spec, process_names,
                                         "subprocess_popen", close_windows_only, path, before)
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=False,
            message=f"Opened {label}.",
            data={"app": key, "executable": path},
            execution_method="subprocess_popen",
        )

    def _verify_launched(self, key: str, label: str, spec: dict[str, Any],
                         process_names: tuple[str, ...], method: str,
                         close_windows_only: bool, path: str = "",
                         before: set[int] | None = None) -> ActionResult:
        deadline = time.monotonic() + self._open_timeout_s
        saw_process = False
        while True:
            pids = self._pid_lister(process_names)
            if pids and not close_windows_only:
                saw_process = True
            wins = self._matching_windows(spec, pids)
            if not wins and spec.get("host_classes") and before is not None:
                # Console apps may be hosted by Windows Terminal under any title.
                hosts = {c.lower() for c in spec["host_classes"]}
                wins = [w for w in (self._window_lister or _enum_visible_windows)()
                        if w[0] not in before and w[2].lower() in hosts]
            if wins:
                shown = label
                if spec.get("is_file_manager") and wins[0][2].lower() not in {
                        c.lower() for c in spec.get("window_classes", ())}:
                    handler = Path(self._folder_handler_image()).stem
                    shown = f"{handler}, your default file manager" if handler else label
                data = {"app": key, "window_count": len(wins),
                        "hwnds": [w[0] for w in wins], "pids": pids}
                if path:
                    data["executable"] = path
                return ActionResult(
                    ok=True,
                    status=ActionStatus.SUCCESS,
                    verified=True,
                    message=f"Opened {shown}.",
                    data=data,
                    execution_method=method,
                )
            if time.monotonic() >= deadline:
                break
            time.sleep(0.15)

        if saw_process:
            return ActionResult(
                ok=False,
                status=ActionStatus.PARTIAL,
                verified=False,
                message=(f"{label} process started, but no visible window appeared "
                         f"within {self._open_timeout_s:.0f}s."),
                data={"app": key, "executable": path},
                execution_method=method,
                failure_reason="window_not_visible",
            )
        return ActionResult(
            ok=False,
            status=ActionStatus.FAILED,
            verified=False,
            message=f"Tried to open {label}, but it did not start.",
            data={"app": key, "executable": path},
            execution_method=method,
            failure_reason="process_not_started",
        )

    def is_running(self, name: str) -> ActionResult:
        entry = self.resolve(name)
        if entry is None:
            if self._allow_dynamic:
                return self._dynamic_is_running(name)
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Application '{name}' is not in the allowed app list.",
                execution_method="allowlist_check",
                failure_reason="not_allowlisted",
            )
        key, spec = entry
        label = spec.get("label", key)
        process_names = tuple(spec.get("process_names", ()))
        if not process_names:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"No process name is configured for {label}.",
                data={"app": key},
                execution_method="config_check",
                failure_reason="missing_process_name",
            )
        pids = self._pid_lister(process_names)
        wins = self._matching_windows(spec, pids) if self._should_verify_live_windows() else []
        if spec.get("close_windows_only", False) and self._should_verify_live_windows():
            running = len(wins) > 0
            msg = (f"{label} has {len(wins)} open window"
                   f"{'s' if len(wins) != 1 else ''}."
                   if running else f"No {label} windows are open.")
            return ActionResult(
                ok=True,
                status=ActionStatus.SUCCESS,
                verified=True,
                message=msg,
                data={"app": key, "running": running, "pids": pids,
                      "window_count": len(wins), "hwnds": [w[0] for w in wins]},
                execution_method="window_check",
            )
        running = len(pids) > 0 or len(wins) > 0
        msg = (f"{label} is currently running ({len(pids)} process"
               f"{'es' if len(pids) != 1 else ''})."
               if running else f"{label} is not running.")
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=True,
            message=msg,
            data={"app": key, "running": running, "pids": pids,
                  "window_count": len(wins)},
            execution_method="tasklist_check",
        )

    def close_app(self, name: str) -> ActionResult:
        """Attempt graceful shutdown (never force-kills; never kills Windows shell)."""
        entry = self.resolve(name)
        if entry is None:
            if self._allow_dynamic:
                return self._dynamic_close(name)
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Application '{name}' is not in the allowed app list.",
                execution_method="allowlist_check",
                failure_reason="not_allowlisted",
            )
        key, spec = entry
        label = spec.get("label", key)
        if not spec.get("can_close", True):
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Closing {label} is disabled for safety.",
                data={"app": key},
                execution_method="safety_guard",
                failure_reason="close_disabled",
            )
        process_names = tuple(spec.get("process_names", ()))
        if not process_names:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"No process name is configured for {label}.",
                data={"app": key},
                execution_method="config_check",
                failure_reason="missing_process_name",
            )

        close_windows_only = bool(spec.get("close_windows_only", False))
        verify_windows = self._should_verify_live_windows()

        # File Explorer special safe handling: close CabinetWClass folder windows ONLY.
        if close_windows_only:
            wins = self._matching_windows(spec, [])
            if not wins:
                return ActionResult(
                    ok=True,
                    status=ActionStatus.SUCCESS,
                    verified=True,
                    message=f"No {label} windows are open.",
                    data={"app": key, "closed": False, "was_running": False},
                    execution_method="wm_close_window",
                )
            hwnds = [w[0] for w in wins]
            self._hwnd_closer(hwnds)
            deadline = time.monotonic() + self._close_timeout_s
            while time.monotonic() < deadline:
                time.sleep(0.15)
                if not self._matching_windows(spec, []):
                    return ActionResult(
                        ok=True,
                        status=ActionStatus.SUCCESS,
                        verified=True,
                        message=f"Closed {label}.",
                        data={"app": key, "closed": True, "was_running": True,
                              "closed_windows": len(hwnds)},
                        execution_method="wm_close_window",
                    )
            remaining_wins = self._matching_windows(spec, [])
            if not remaining_wins:
                return ActionResult(
                    ok=True,
                    status=ActionStatus.SUCCESS,
                    verified=True,
                    message=f"Closed {label}.",
                    data={"app": key, "closed": True, "was_running": True,
                          "closed_windows": len(hwnds)},
                    execution_method="wm_close_window",
                )
            return ActionResult(
                ok=False,
                status=ActionStatus.PARTIAL if len(remaining_wins) < len(hwnds) else ActionStatus.FAILED,
                verified=False,
                message=(f"Sent a close request to {label}, but "
                         f"{len(remaining_wins)} window(s) are still open."),
                data={"app": key, "closed": False, "was_running": True,
                      "remaining_windows": len(remaining_wins)},
                execution_method="wm_close_window",
                failure_reason="windows_still_open",
            )

        pids = self._pid_lister(process_names)
        wins = self._matching_windows(spec, pids) if verify_windows else []
        if not pids and not wins:
            return ActionResult(
                ok=True,
                status=ActionStatus.SUCCESS,
                verified=True,
                message=f"{label} is not running.",
                data={"app": key, "closed": False, "was_running": False},
                execution_method="tasklist_check",
            )

        if verify_windows and not wins:
            # Background-only processes (updaters, tray helpers). Nothing on screen to
            # close, and killing every process with that image name is not what was asked.
            return ActionResult(
                ok=True, status=ActionStatus.SUCCESS, verified=True,
                message=f"{label} has no open window; it is only running in the background.",
                data={"app": key, "closed": False, "was_running": True,
                      "background_processes": len(pids)},
                execution_method="window_check",
            )

        # Graceful close: prefer matched window handles (handles UWP ApplicationFrameWindow).
        if wins:
            sent_windows = self._hwnd_closer([w[0] for w in wins])
            method = "wm_close_window"
        else:
            sent_windows = self._window_closer(pids)
            method = "wm_close_pid"
        if sent_windows == 0:
            self._taskkill_sender(process_names)
            method = "taskkill_graceful"

        deadline = time.monotonic() + self._close_timeout_s
        remaining_pids = pids
        while time.monotonic() < deadline:
            time.sleep(0.15)
            remaining_pids = self._pid_lister(process_names)
            remaining_wins = self._matching_windows(spec, remaining_pids) if verify_windows else []
            if not remaining_wins and (wins or not remaining_pids):
                # Browsers and chat apps keep background processes after their last
                # window closes; the app is closed once its windows are gone.
                return ActionResult(
                    ok=True,
                    status=ActionStatus.SUCCESS,
                    verified=True,
                    message=f"Closed {label}.",
                    data={"app": key, "closed": True, "was_running": True},
                    execution_method=method,
                )

        remaining_pids = self._pid_lister(process_names)
        remaining_wins = self._matching_windows(spec, remaining_pids) if verify_windows else []
        if not remaining_wins and (wins or not remaining_pids):
            return ActionResult(
                ok=True,
                status=ActionStatus.SUCCESS,
                verified=True,
                message=f"Closed {label}.",
                data={"app": key, "closed": True, "was_running": True},
                execution_method=method,
            )
        return ActionResult(
            ok=False,
            status=ActionStatus.FAILED,
            verified=False,
            message=(f"Sent a close request to {label}, but it is still open "
                     "(it may be asking to save changes or running in the background)."),
            data={"app": key, "closed": False, "was_running": True,
                  "remaining_pids": remaining_pids,
                  "remaining_windows": len(remaining_wins)},
            execution_method=method,
            failure_reason="still_running",
        )
