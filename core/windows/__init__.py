"""Phase 6 Windows control package (apps, volume/brightness, files, commands)."""

from core.windows.adapters import (
    BraveBrowserController,
    NotepadAdapter,
    YouTubeCandidate,
    YouTubeController,
    parse_youtube_search_results,
    rank_youtube_candidates,
)
from core.windows.app_interaction import (
    BaseAppAdapter,
    TaskRunner,
    WindowInfo,
    bring_window_to_foreground,
    find_app_windows,
)
from core.windows.apps import AppManager
from core.windows.commands import CommandRunner
from core.windows.controller import (
    ALLOWED_ACTIONS,
    ActionSession,
    WindowsController,
    check_ambiguous_command,
    parse_confirmation,
    parse_direct_command,
    parse_llm_action,
)
from core.windows.files import FileManager
from core.windows.input import InputController
from core.windows.models import (
    ActionRequest,
    ActionResult,
    ActionStatus,
    WindowsControlError,
)
from core.windows.power import (
    POWER_SPECS,
    PowerApiError,
    PowerCapabilities,
    PowerController,
    PowerOperation,
    get_power_spec,
    is_dangerous_power_confusion,
    parse_power_command,
    resolve_power_operation,
)
from core.windows.system import BrightnessController, VolumeController

__all__ = [
    "ALLOWED_ACTIONS",
    "ActionRequest",
    "ActionResult",
    "ActionSession",
    "ActionStatus",
    "AppManager",
    "BaseAppAdapter",
    "BraveBrowserController",
    "BrightnessController",
    "CommandRunner",
    "FileManager",
    "NotepadAdapter",
    "POWER_SPECS",
    "PowerApiError",
    "PowerCapabilities",
    "PowerController",
    "PowerOperation",
    "TaskRunner",
    "VolumeController",
    "WindowInfo",
    "WindowsControlError",
    "WindowsController",
    "YouTubeCandidate",
    "YouTubeController",
    "bring_window_to_foreground",
    "check_ambiguous_command",
    "find_app_windows",
    "get_power_spec",
    "is_dangerous_power_confusion",
    "parse_confirmation",
    "parse_direct_command",
    "parse_llm_action",
    "parse_power_command",
    "parse_youtube_search_results",
    "rank_youtube_candidates",
    "resolve_power_operation",
]
