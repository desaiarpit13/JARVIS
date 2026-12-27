"""Reusable application and browser interaction adapters."""

from core.windows.adapters.browser import BraveBrowserController
from core.windows.adapters.notepad import NotepadAdapter
from core.windows.adapters.youtube import (
    YouTubeCandidate,
    YouTubeController,
    parse_youtube_search_results,
    rank_youtube_candidates,
)

__all__ = [
    "BraveBrowserController",
    "NotepadAdapter",
    "YouTubeCandidate",
    "YouTubeController",
    "parse_youtube_search_results",
    "rank_youtube_candidates",
]
