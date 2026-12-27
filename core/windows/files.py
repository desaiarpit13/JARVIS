"""Read-only file and folder opening for Windows (never deletes or modifies)."""

import time
import re
import os
import subprocess
from pathlib import Path

import config
from core.windows.models import ActionRequest, ActionResult, ActionStatus

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _normalize_alias(name: str) -> str:
    return " ".join(name.lower().replace("_", " ").replace("-", " ").split())


def _has_null_byte(text: str) -> bool:
    return "\x00" in text


class FileManager:
    """Safely open folders and validated files with their default Windows app."""

    def __init__(self, common_dirs: dict[str, str] | None = None,
                 blocked_extensions: frozenset[str] | set[str] | None = None,
                 home_dir: Path | None = None,
                 file_opener=None,
                 explorer_opener=None) -> None:
        self._home = Path(home_dir) if home_dir is not None else Path.home()
        raw_dirs = dict(common_dirs if common_dirs is not None else config.WIN_COMMON_DIRS)
        self._common_dirs: dict[str, Path] = {}
        for key, value in raw_dirs.items():
            candidate = Path(value)
            resolved = candidate if candidate.is_absolute() else self._home / candidate
            self._common_dirs[_normalize_alias(key)] = resolved
        exts = (blocked_extensions if blocked_extensions is not None
                else config.WIN_BLOCKED_EXTENSIONS)
        self._blocked_extensions = frozenset(e.lower() for e in exts)
        self._file_opener = file_opener or self._default_open_file
        self._explorer_opener = explorer_opener or self._default_open_explorer

    @staticmethod
    def _default_open_file(path: Path) -> None:
        os.startfile(str(path))  # noqa: S606 - validated non-executable or confirmed

    @staticmethod
    def _default_open_explorer(path: Path) -> None:
        subprocess.Popen(
            ["explorer.exe", str(path)],
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )

    def resolve_path(self, target: str) -> Path | None:
        """Resolve a common folder alias or explicit path safely."""
        if not isinstance(target, str):
            return None
        cleaned = target.strip().strip('"').strip("'")
        if not cleaned or _has_null_byte(cleaned):
            return None
        alias_path = self._common_dirs.get(_normalize_alias(cleaned))
        if alias_path is not None:
            return alias_path.resolve(strict=False)
        expanded = os.path.expandvars(cleaned)
        return Path(expanded).expanduser().resolve(strict=False)

    def search(self, query: str, folder: str | None = None, limit: int = 5,
               time_limit_s: float = 8.0) -> ActionResult:
        """Find files by name in the user's own folders. Reads names only, never contents."""
        words = [w for w in re.findall(r"\w+", (query or "").lower()) if w not in ("the", "my", "file", "called", "named")]
        if not words:
            return ActionResult(ok=False, message="Which file should I look for?",
                                execution_method="file_search", failure_reason="empty_query")
        roots = [folder] if folder else ["desktop", "documents", "downloads", "pictures", "music", "videos"]
        paths = [p for p in (self.resolve_path(r) for r in roots) if p is not None and p.is_dir()]
        if not paths:
            return ActionResult(ok=False, message=f"I could not find the folder {folder}.",
                                execution_method="file_search", failure_reason="not_found")
        deadline = time.monotonic() + time_limit_s
        found: list[tuple[int, float, Path]] = []
        complete = True
        for root in paths:
            for base, dirs, names in os.walk(root):
                if time.monotonic() > deadline:
                    complete = False
                    break
                dirs[:] = [d for d in dirs if not d.startswith((".", "$")) and d not in ("node_modules", "__pycache__")]
                for name in names:
                    low = name.lower()
                    if all(w in low for w in words):
                        path = Path(base) / name
                        try:
                            found.append((len(name), -path.stat().st_mtime, path))
                        except OSError:
                            continue
        note = "" if complete else " I ran out of time before checking every folder."
        if not found:
            return ActionResult(ok=False, message=f"I found no file named {query}.{note}",
                                execution_method="file_search", failure_reason="not_found")
        best = [p for _, _, p in sorted(set(found))[:limit]]
        more = f" and {len(found) - 1} more" if len(found) > 1 else ""
        return ActionResult(
            ok=True, verified=True, execution_method="file_search",
            message=f"I found {best[0].name} in {best[0].parent.name}{more}.{note}",
            data={"path": str(best[0]), "folder": str(best[0].parent), "matches": [str(p) for p in best]})

    def open_directory(self, target: str) -> ActionResult:
        """Open a common directory alias or explicit folder path in File Explorer."""
        path = self.resolve_path(target)
        if path is None:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="Please provide a valid folder path.",
                execution_method="validation",
                failure_reason="invalid_path",
            )
        if not path.exists():
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Folder does not exist: {path}",
                data={"path": str(path)},
                execution_method="path_check",
                failure_reason="not_found",
            )
        if not path.is_dir():
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"That path is a file, not a folder: {path}",
                data={"path": str(path)},
                execution_method="path_check",
                failure_reason="not_a_directory",
            )
        try:
            self._explorer_opener(path)
        except OSError as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not open folder '{path.name}': {error}",
                data={"path": str(path)},
                execution_method="explorer_exe",
                failure_reason=str(error),
            )
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=False,  # launch dispatched; external window handler not guaranteed
            message=f"Opened folder {path.name or path}.",
            data={"path": str(path)},
            execution_method="explorer_exe",
        )

    def open_file(self, target: str, confirmed: bool = False) -> ActionResult:
        """Open an explicit file with its default Windows application."""
        if not isinstance(target, str) or not target.strip() or _has_null_byte(target):
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="Please provide a valid file path.",
                execution_method="validation",
                failure_reason="invalid_path",
            )
        path = self.resolve_path(target)
        if path is None:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message="Please provide a valid file path.",
                execution_method="validation",
                failure_reason="invalid_path",
            )
        if not path.exists():
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"File does not exist: {path}",
                data={"path": str(path)},
                execution_method="path_check",
                failure_reason="not_found",
            )
        if path.is_dir():
            return self.open_directory(str(path))
        if not path.is_file():
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Path is not a regular file: {path}",
                data={"path": str(path)},
                execution_method="path_check",
                failure_reason="not_a_file",
            )

        suffix = path.suffix.lower()
        if suffix in self._blocked_extensions and not confirmed:
            return ActionResult(
                ok=False,
                status=ActionStatus.NEEDS_CONFIRMATION,
                requires_confirmation=True,
                pending_action=ActionRequest("open_file", {"path": str(path)}),
                message=(f"'{path.name}' is an executable or script file ({suffix}). "
                         "Say yes to confirm opening it, or no to cancel."),
                data={"path": str(path), "extension": suffix},
                execution_method="extension_guard",
                failure_reason="needs_confirmation",
            )

        try:
            self._file_opener(path)
        except OSError as error:
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Could not open file '{path.name}': {error}",
                data={"path": str(path)},
                execution_method="os_startfile",
                failure_reason=str(error),
            )
        return ActionResult(
            ok=True,
            status=ActionStatus.SUCCESS,
            verified=False,  # default handler launch dispatched without app-specific window match
            message=f"Opened {path.name}.",
            data={"path": str(path)},
            execution_method="os_startfile",
        )
