"""YouTube music search, ranking, playback, verification, and media controls via Brave."""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

import config
from core.windows.adapters.browser import BraveBrowserController, detect_page_blocker
from core.windows.app_interaction import TaskRunner
from core.windows.input import InputController
from core.windows.media_session import MediaSession, MediaSessions, titles_match
from core.windows.models import ActionResult, ActionStatus

yt_log = logging.getLogger("jarvis.actions")

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_UNWANTED_MARKERS = (
    "reaction", "karaoke", "cover", "tutorial", "piano cover", "guitar cover",
    "remix", "slowed", "reverb", "8d audio", "lyrics prank", "interview",
    "behind the scenes", "teaser", "trailer", "shorts", "1 hour", "10 hours",
    "live concert", "fan cam", "fancam", "ringtone", "mashup",
)

_OFFICIAL_MARKERS = (
    "official music video", "official video", "official audio", "official lyric video",
    "official visualizer", "vevo",
)


@dataclass(frozen=True)
class YouTubeCandidate:
    video_id: str
    title: str
    channel: str
    duration_text: str = ""
    view_count_text: str = ""
    is_verified: bool = False
    is_official_artist: bool = False

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


def _extract_text(node: Any) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if "simpleText" in node and isinstance(node["simpleText"], str):
            return node["simpleText"]
        runs = node.get("runs")
        if isinstance(runs, list):
            return "".join(str(r.get("text", "")) for r in runs if isinstance(r, dict))
    return ""


def _walk_video_renderers(obj: Any, out: list[dict[str, Any]]) -> None:
    if isinstance(obj, dict):
        if "videoRenderer" in obj and isinstance(obj["videoRenderer"], dict):
            out.append(obj["videoRenderer"])
            return
        for val in obj.values():
            _walk_video_renderers(val, out)
    elif isinstance(obj, list):
        for item in obj:
            _walk_video_renderers(item, out)


def _extract_yt_initial_data(html_text: str) -> dict[str, Any] | None:
    if not isinstance(html_text, str) or not html_text:
        return None
    for marker in ("var ytInitialData = ", "window[\"ytInitialData\"] = ", "ytInitialData = "):
        idx = html_text.find(marker)
        if idx < 0:
            continue
        start = html_text.find("{", idx + len(marker))
        if start < 0:
            continue
        decoder = json.JSONDecoder()
        try:
            data, _ = decoder.raw_decode(html_text[start:])
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            continue
    return None


def parse_youtube_search_results(html_text: str, max_results: int = 10) -> list[YouTubeCandidate]:
    """Parse structured ``YouTubeCandidate`` entries from YouTube search HTML."""
    data = _extract_yt_initial_data(html_text)
    if data is None:
        return []
    renderers: list[dict[str, Any]] = []
    _walk_video_renderers(data, renderers)

    seen: set[str] = set()
    candidates: list[YouTubeCandidate] = []
    for vr in renderers:
        vid = str(vr.get("videoId", "")).strip()
        if not vid or vid in seen or not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", vid):
            continue
        seen.add(vid)
        title = _extract_text(vr.get("title")).strip()
        channel = _extract_text(vr.get("ownerText") or vr.get("longBylineText")).strip()
        duration = _extract_text(vr.get("lengthText")).strip()
        views = _extract_text(vr.get("viewCountText")).strip()
        if not title:
            continue

        is_verified = False
        is_official_artist = False
        badges = vr.get("ownerBadges") or []
        for badge in badges:
            style = str(badge.get("metadataBadgeRenderer", {}).get("style", "")).upper()
            if "ARTIST" in style:
                is_official_artist = True
                is_verified = True
            elif "VERIFIED" in style:
                is_verified = True
        if channel.lower().endswith(" - topic") or "vevo" in channel.lower():
            is_official_artist = True

        candidates.append(YouTubeCandidate(
            video_id=vid,
            title=title,
            channel=channel,
            duration_text=duration,
            view_count_text=views,
            is_verified=is_verified,
            is_official_artist=is_official_artist,
        ))
        if len(candidates) >= max(1, int(max_results)):
            break
    return candidates


def _norm_tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _score_candidate(
    cand: YouTubeCandidate,
    query: str,
    artist: str | None = None,
) -> float:
    q_low = (query or "").strip().lower()
    t_low = cand.title.lower()
    c_low = cand.channel.lower()
    q_tokens = _norm_tokens(query)
    t_tokens = _norm_tokens(cand.title)
    c_tokens = _norm_tokens(cand.channel)

    score = 0.0
    if q_tokens:
        overlap = len(q_tokens & (t_tokens | c_tokens)) / len(q_tokens)
        score += overlap * 50.0
    if q_low and q_low in t_low:
        score += 20.0

    if artist:
        a_tokens = _norm_tokens(artist)
        if a_tokens:
            artist_overlap = len(a_tokens & (t_tokens | c_tokens)) / len(a_tokens)
            score += artist_overlap * 30.0
            if artist.lower() in c_low:
                score += 15.0

    if cand.is_official_artist:
        score += 28.0
    elif cand.is_verified:
        score += 14.0

    if any(m in t_low for m in _OFFICIAL_MARKERS):
        score += 16.0

    for marker in _UNWANTED_MARKERS:
        if marker in t_low and marker not in q_low:
            score -= 22.0

    return score


def rank_youtube_candidates(
    candidates: list[YouTubeCandidate],
    query: str,
    artist: str | None = None,
) -> list[tuple[float, YouTubeCandidate]]:
    scored = [(_score_candidate(c, query, artist=artist), c) for c in candidates]
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored


def _is_ambiguous(
    ranked: list[tuple[float, YouTubeCandidate]],
    query: str,
    artist: str | None = None,
) -> bool:
    """Return True if two clearly different artists have nearly identical top songs."""
    if artist or len(ranked) < 2:
        return False
    q_low = (query or "").strip().lower()
    # Generic mood/genre queries ("relaxing music", "instrumental music") should just play top match.
    if any(tok in q_low for tok in ("music", "playlist", "mix", "instrumental", "relaxing", "lofi", "lo-fi", "songs")):
        return False
    top_score, top_c = ranked[0]
    sec_score, sec_c = ranked[1]
    if top_score < 20.0:
        return False
    # If both are official/verified, different channels, and scores are very close: ask user!
    if (
        top_c.channel.lower() != sec_c.channel.lower()
        and top_c.is_verified
        and sec_c.is_verified
        and (top_score - sec_score) <= 6.0
        and top_c.title.lower() != sec_c.title.lower()
    ):
        return True
    return False


class YouTubeController:
    """Searches, opens, plays, verifies, and controls YouTube playback in Brave."""

    def __init__(
        self,
        browser: BraveBrowserController | None = None,
        input_ctrl: InputController | None = None,
        opener=None,
        search_timeout_s: float | None = None,
        verify_timeout_s: float | None = None,
        audio_threshold: float | None = None,
        media: MediaSessions | None = None,
    ) -> None:
        self._media = media
        self.browser = browser or BraveBrowserController()
        self._input = input_ctrl or InputController()
        self._opener = opener or urllib.request.urlopen
        self._search_timeout_s = float(
            config.YOUTUBE_SEARCH_TIMEOUT_S if search_timeout_s is None else search_timeout_s
        )
        self._verify_timeout_s = float(
            config.BROWSER_MEDIA_VERIFY_TIMEOUT_S if verify_timeout_s is None else verify_timeout_s
        )
        self._audio_threshold = float(
            config.BROWSER_AUDIO_PEAK_THRESHOLD if audio_threshold is None else audio_threshold
        )

    def search_candidates(self, query: str, max_results: int | None = None) -> tuple[bool, list[YouTubeCandidate], str]:
        cleaned = (query or "").strip()
        if not cleaned:
            return False, [], "No song title was provided."
        limit = max(1, int(max_results or config.YOUTUBE_MAX_CANDIDATES))
        search_url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(cleaned)
        req = urllib.request.Request(
            search_url,
            headers={"User-Agent": _USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
            method="GET",
        )
        problem = ""
        for attempt in range(2):    # one retry: a dropped connection is common, a loop is not useful
            if attempt:
                time.sleep(0.6)
            try:
                with self._opener(req, timeout=self._search_timeout_s) as resp:
                    html_text = resp.read().decode("utf-8", errors="replace")
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                yt_log.warning("YT_SEARCH attempt=%d error=%s", attempt + 1, error)
                problem = "I could not reach YouTube. Please check the internet connection."
                continue
            cands = parse_youtube_search_results(html_text, max_results=limit)
            if cands:
                return True, cands, ""
            problem = f"No YouTube results found for '{cleaned}'."
        return False, [], problem

    def play(
        self,
        query: str,
        artist: str | None = None,
        latest: bool = False,
        video_id: str | None = None,
        title_hint: str = "",
        channel_hint: str = "",
        on_progress: Callable[[str], None] | None = None,
    ) -> ActionResult:
        runner = TaskRunner(on_progress=on_progress)
        cleaned_query = (query or "").strip()
        if not cleaned_query and not video_id:
            return runner.fail(
                "validate",
                "Which song would you like me to play?",
                failure_reason="empty_query",
                execution_method="validation",
            )

        selected: YouTubeCandidate | None = None
        if video_id:
            if not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", video_id):
                return runner.fail(
                    "validate",
                    "Invalid YouTube video identifier.",
                    failure_reason="invalid_video_id",
                    execution_method="validation",
                )
            selected = YouTubeCandidate(
                video_id=video_id,
                title=title_hint or cleaned_query or video_id,
                channel=channel_hint,
            )
            runner.record("select_video", ActionStatus.SUCCESS, selected.title)
        else:
            search_term = cleaned_query
            if artist and artist.lower() not in search_term.lower():
                search_term = f"{search_term} {artist}"
            if latest and "latest" not in search_term.lower():
                search_term = f"latest song by {artist or cleaned_query}"
            runner.report(f"Searching YouTube for {cleaned_query}…")
            ok, candidates, err = self.search_candidates(search_term)
            if not ok:
                return runner.fail(
                    "youtube_search",
                    err,
                    failure_reason="search_failed",
                    execution_method="youtube_search",
                )
            ranked = rank_youtube_candidates(candidates, cleaned_query, artist=artist)
            if not ranked or ranked[0][0] < 10.0:
                return runner.fail(
                    "select_video",
                    f"I could not find a clear YouTube match for '{cleaned_query}'.",
                    failure_reason="no_relevant_match",
                    execution_method="youtube_rank",
                )
            if _is_ambiguous(ranked, cleaned_query, artist=artist):
                choices = [
                    {
                        "video_id": c.video_id,
                        "title": c.title,
                        "channel": c.channel,
                    }
                    for _sc, c in ranked[:3]
                ]
                prompt = (
                    f"I found a few songs matching '{cleaned_query}'. "
                    f"Did you mean {choices[0]['title']} by {choices[0]['channel']}, "
                    f"or {choices[1]['title']} by {choices[1]['channel']}?"
                )
                return ActionResult(
                    ok=False,
                    status=ActionStatus.NEEDS_USER_INTERACTION,
                    message=prompt,
                    data={
                        "clarify_type": "youtube_choice",
                        "clarify_choices": choices,
                        "query": cleaned_query,
                    },
                    execution_method="youtube_disambiguate",
                    failure_reason="ambiguous_results",
                )
            selected = ranked[0][1]
            runner.record(
                "select_video",
                ActionStatus.SUCCESS,
                f"{selected.title} ({selected.channel})",
            )

        # A new tab does not stop the old one, so whatever Brave was already playing
        # would play over the new song (and used to be mistaken for it).
        self._pause_other_playback()

        # Open in Brave (reusing existing window!)
        runner.report(f"Opening {selected.title} in Brave…")
        nav_ok, nav_method, nav_data = self.browser.navigate(
            selected.url,
            reuse_tab=True,
            prefer_domain="youtube.com",
            wait_for_title_not=("YouTube", "New Tab - Brave", "Brave"),
        )
        if not nav_ok:
            return runner.fail(
                "open_in_brave",
                nav_method,
                failure_reason=str(nav_data.get("reason", "navigate_failed")),
                execution_method="brave_navigate",
                data={"video_id": selected.video_id, "url": selected.url},
            )
        runner.record("open_in_brave", ActionStatus.SUCCESS, nav_method)

        hwnd = int(nav_data.get("hwnd") or 0)
        ws_url = str(nav_data.get("ws_url") or "")
        page_title = str(nav_data.get("title") or "")

        # Verify playback (CDP first, then UIA + Core Audio peak fallback)
        runner.report("Checking playback…")
        if ws_url:
            return self._verify_via_cdp(runner, selected, ws_url, nav_method)
        return self._verify_via_uia_and_audio(runner, selected, hwnd, page_title, nav_method)

    @staticmethod
    def _is_brave(session: MediaSession) -> bool:
        return "brave" in session.app.lower()

    def _pause_other_playback(self) -> None:
        if self._media is None:
            return
        for session in self._media.list() or []:
            if session.playing and self._is_brave(session):
                self._media.control("pause", session.app)
                return

    def _verify_via_cdp(
        self,
        runner: TaskRunner,
        selected: YouTubeCandidate,
        ws_url: str,
        nav_method: str,
    ) -> ActionResult:
        clicked_play = False
        deadline = time.monotonic() + self._verify_timeout_s
        last_time = -1.0
        while time.monotonic() < deadline:
            state = self.browser.get_cdp_media_state(ws_url)
            if state is None:
                time.sleep(0.25)
                continue
            blocker = detect_page_blocker(str(state.get("text", "")), str(state.get("url", "")))
            if blocker is not None:
                code, msg = blocker
                return runner.fail(
                    "check_blockers",
                    msg,
                    failure_reason=code,
                    execution_method=nav_method,
                    status=ActionStatus.NEEDS_USER_INTERACTION,
                    data={"video_id": selected.video_id, "url": selected.url, "blocker": code},
                )
            if state.get("found"):
                paused = bool(state.get("paused"))
                ended = bool(state.get("ended"))
                ready = int(state.get("readyState") or 0)
                cur_t = float(state.get("currentTime") or 0.0)
                if not paused and not ended and ready >= 2:
                    if last_time >= 0 and cur_t > last_time + 0.05:
                        by_txt = f" by {selected.channel}" if selected.channel else ""
                        return runner.succeed(
                            "verify_playback",
                            f"Now playing {selected.title}{by_txt} on YouTube in Brave.",
                            verified=True,
                            execution_method=f"{nav_method}+cdp_media",
                            data={
                                "video_id": selected.video_id,
                                "title": selected.title,
                                "channel": selected.channel,
                                "url": selected.url,
                                "playing": True,
                            },
                        )
                    last_time = cur_t
                elif paused and not clicked_play:
                    clicked_play = True
                    runner.report("Autoplay blocked — clicking Play…")
                    self.browser.click_cdp_selector(ws_url, ".ytp-play-button")
            time.sleep(0.35)

        by_txt = f" by {selected.channel}" if selected.channel else ""
        return runner.succeed(
            "verify_playback",
            f"Opened {selected.title}{by_txt} in Brave, but could not confirm playback started. You may need to press Play.",
            verified=False,
            execution_method=f"{nav_method}+cdp_media",
            status=ActionStatus.PARTIAL,
            data={"video_id": selected.video_id, "title": selected.title, "url": selected.url, "playing": False},
        )

    def _verify_via_uia_and_audio(
        self,
        runner: TaskRunner,
        selected: YouTubeCandidate,
        hwnd: int,
        page_title: str,
        nav_method: str,
    ) -> ActionResult:
        clicked_play = False
        other_title = ""
        by_txt = f" by {selected.channel}" if selected.channel else ""
        base = {
            "video_id": selected.video_id,
            "title": selected.title,
            "channel": selected.channel,
            "url": selected.url,
        }

        def _playing(method: str, **extra: Any) -> ActionResult:
            yt_log.info("YT_VERIFY method=%s+%s video_id=%s playing=True",
                        nav_method, method, selected.video_id)
            return runner.succeed(
                "verify_playback",
                f"Now playing {selected.title}{by_txt} on YouTube in Brave.",
                verified=True,
                execution_method=f"{nav_method}+{method}",
                data={**base, **extra, "playing": True},
            )

        deadline = time.monotonic() + self._verify_timeout_s
        while time.monotonic() < deadline:
            page_open = any(titles_match(selected.title, t) for t in self.browser.window_titles())

            # 1. Ask Windows what is playing. This names the song, so it is the best evidence.
            sessions = self._media.list() if self._media is not None else None
            for session in sessions or []:
                if not self._is_brave(session):
                    continue
                if titles_match(selected.title, session.title):
                    if session.playing:
                        return _playing("media_session", now_playing=session.title)
                    if not clicked_play:
                        clicked_play = True
                        runner.report("Autoplay blocked, pressing Play…")
                        after = self._media.control("resume", session.app) or []
                        if any(a.playing and titles_match(selected.title, a.title) for a in after):
                            return _playing("media_session_play", now_playing=session.title)
                elif session.playing:
                    other_title = session.title

            # 2. Without media sessions, sound from Brave counts only while the requested
            #    video is the page being shown. Any audio at all proves nothing.
            if sessions is None and page_open:
                peak = self.browser.get_media_audio_peak()
                if peak is not None and peak >= self._audio_threshold:
                    return _playing("core_audio_peak", audio_peak=round(peak, 4))

            # 3. Look at the page for blockers and the player button.
            snap = self.browser.inspect_elements(hwnd=hwnd)
            if snap is not None:
                visible_text = " ".join(e.name for e in snap.elements if e.name)
                blocker = detect_page_blocker(visible_text, url="")
                if blocker is not None:
                    code, msg = blocker
                    return runner.fail(
                        "check_blockers",
                        msg,
                        failure_reason=code,
                        execution_method=f"{nav_method}+uia",
                        status=ActionStatus.NEEDS_USER_INTERACTION,
                        data={"video_id": selected.video_id, "url": selected.url, "blocker": code},
                    )

                def _button(pattern: str):
                    return next((e for e in snap.elements if e.control_type == "Button"
                                 and re.fullmatch(pattern, e.name.strip().lower())), None)

                on_page = page_open or titles_match(selected.title, snap.window_title)
                if on_page and _button(r"pause(?:\s*\(k\))?") is not None:
                    return _playing("uia_player_state")
                play_btn = _button(r"play(?:\s*\(k\))?")
                if on_page and play_btn is not None and not clicked_play:
                    clicked_play = True
                    runner.report("Autoplay blocked, clicking Play…")
                    self.browser.click_element(hwnd, play_btn.name, "Button")

            time.sleep(0.5)

        note = (f" Brave is still playing {other_title}." if other_title
                else " You may need to press Play.")
        return runner.succeed(
            "verify_playback",
            f"I opened {selected.title}{by_txt} in Brave, but could not confirm that it is playing.{note}",
            verified=False,
            execution_method=f"{nav_method}+unconfirmed",
            status=ActionStatus.PARTIAL,
            data={**base, "page_title": page_title, "playing": False, "other_playing": other_title},
        )

    def _control_media_session(self, cmd: str) -> ActionResult | None:
        """Control playback through Windows media sessions and verify the new state."""
        sessions = self._media.list() if self._media is not None else None
        if sessions is None:
            return None
        def _result(ok: bool, message: str, reason: str = "", **data: Any) -> ActionResult:
            return ActionResult(
                ok=ok, status=ActionStatus.SUCCESS if ok else ActionStatus.FAILED, verified=ok,
                message=message, data={"command": cmd, **data},
                execution_method="media_session", failure_reason=reason)

        playing = [s for s in sessions if s.playing]
        ordered = sorted(sessions, key=lambda s: (not s.playing, not self._is_brave(s)))
        if cmd in ("pause", "stop") and not playing:
            return _result(True, "Nothing is playing right now.", already=True)
        if not ordered:
            return _result(False, "I can't find any music or video to control.", "no_media_session")
        if cmd == "resume" and playing:
            return _result(True, f"{playing[0].title or 'Media'} is already playing.", already=True)
        target = ordered[0]
        after = self._media.control(cmd, target.app)
        now = next((a for a in after or [] if a.app == target.app), None)
        if cmd == "stop" and now is not None and now.playing:
            # Browsers often ignore Stop; pausing gives the silence that was asked for.
            after = self._media.control("pause", target.app)
            now = next((a for a in after or [] if a.app == target.app), None)
        name = target.title or "playback"
        if cmd in ("pause", "stop"):
            ok = after is not None and (now is None or not now.playing)
            return _result(ok, f"{'Paused' if cmd == 'pause' else 'Stopped'} {name}." if ok
                           else f"I asked Windows to {cmd} {name}, but it is still playing.",
                           "" if ok else "still_playing", title=name)
        if cmd == "resume":
            ok = now is not None and now.playing
            return _result(ok, f"Resumed {now.title or name}." if ok
                           else "I asked Windows to resume playback, but nothing started playing.",
                           "" if ok else "not_playing", title=name)
        for _ in range(4):      # the next track takes a moment to load its title
            if now is not None and now.title and now.title != target.title:
                return _result(True, f"Now playing {now.title}.", title=now.title)
            time.sleep(0.4)
            now = next((a for a in self._media.list() or [] if a.app == target.app), None)
        return _result(False, f"I asked for the {cmd} track, but {name} did not change.",
                       "track_unchanged", title=name)

    def control_media(self, command: str) -> ActionResult:
        """Control YouTube/Brave playback: pause, resume, stop, next, previous."""
        cmd = (command or "").strip().lower()
        if cmd not in ("pause", "resume", "stop", "next", "previous"):
            return ActionResult(
                ok=False,
                status=ActionStatus.FAILED,
                message=f"Unsupported media command: '{command}'.",
                execution_method="validation",
                failure_reason="unsupported_media_command",
            )

        # 1. Try CDP directly if available on a YouTube tab.
        if self.browser.is_cdp_available():
            tab = self.browser._cdp.pick_tab(prefer_domain="youtube.com")
            ws = str(tab.get("webSocketDebuggerUrl", "")) if tab else ""
            if ws:
                if cmd == "pause":
                    self.browser._cdp.eval_value(
                        ws, "(function(){var v=document.querySelector('video');if(v){v.pause();}})()"
                    )
                    st = self.browser.get_cdp_media_state(ws)
                    paused = bool(st and st.get("paused"))
                    return ActionResult(
                        ok=paused,
                        status=ActionStatus.SUCCESS if paused else ActionStatus.PARTIAL,
                        verified=paused,
                        message="Paused playback." if paused else "Sent pause, but playback did not report paused.",
                        data={"command": cmd, "paused": paused},
                        execution_method="cdp_media",
                    )
                if cmd == "resume":
                    self.browser._cdp.eval_value(
                        ws, "(function(){var v=document.querySelector('video');if(v){v.play();}})()"
                    )
                    time.sleep(0.25)
                    st = self.browser.get_cdp_media_state(ws)
                    playing = bool(st and st.get("found") and not st.get("paused"))
                    return ActionResult(
                        ok=playing,
                        status=ActionStatus.SUCCESS if playing else ActionStatus.PARTIAL,
                        verified=playing,
                        message="Resumed playback." if playing else "Sent play, but playback did not confirm active.",
                        data={"command": cmd, "playing": playing},
                        execution_method="cdp_media",
                    )
                if cmd == "stop":
                    self.browser._cdp.eval_value(
                        ws,
                        "(function(){var v=document.querySelector('video');if(v){v.pause();v.currentTime=0;}})()",
                    )
                    st = self.browser.get_cdp_media_state(ws)
                    stopped = bool(st and st.get("paused"))
                    return ActionResult(
                        ok=stopped,
                        status=ActionStatus.SUCCESS if stopped else ActionStatus.PARTIAL,
                        verified=stopped,
                        message="Stopped playback." if stopped else "Sent stop, but could not confirm playback stopped.",
                        data={"command": cmd, "paused": stopped},
                        execution_method="cdp_media",
                    )
                if cmd == "next":
                    clicked = self.browser.click_cdp_selector(ws, ".ytp-next-button")
                    return ActionResult(
                        ok=clicked,
                        status=ActionStatus.SUCCESS if clicked else ActionStatus.FAILED,
                        verified=clicked,
                        message="Skipped to the next song." if clicked else "Could not find the Next button in YouTube.",
                        data={"command": cmd},
                        execution_method="cdp_media",
                    )
                if cmd == "previous":
                    clicked = self.browser.click_cdp_selector(ws, ".ytp-prev-button")
                    return ActionResult(
                        ok=clicked,
                        status=ActionStatus.SUCCESS if clicked else ActionStatus.FAILED,
                        verified=clicked,
                        message="Went back to the previous song." if clicked else "Could not find the Previous button in YouTube.",
                        data={"command": cmd},
                        execution_method="cdp_media",
                    )

        # 2. Windows media sessions: explicit pause/play with a verified result.
        session_result = self._control_media_session(cmd)
        if session_result is not None:
            return session_result

        # 3. Try UI Automation player button inside existing Brave window.
        win = self.browser.find_window()
        if win is not None:
            snap = self.browser.inspect_elements(hwnd=win.hwnd)
            if snap is not None:
                patterns = {
                    "pause": r"pause(?:\s*\(k\))?",
                    "resume": r"play(?:\s*\(k\))?",
                    "stop": r"pause(?:\s*\(k\))?",
                    "next": r"next(?:\s*\(shift\+n\))?",
                    "previous": r"previous(?:\s*\(shift\+p\))?",
                }
                btn = next(
                    (
                        e for e in snap.elements
                        if e.control_type == "Button"
                        and re.fullmatch(patterns[cmd], e.name.strip().lower())
                    ),
                    None,
                )
                if btn is not None:
                    ok, detail = self.browser.click_element(win.hwnd, btn.name, "Button")
                    if ok:
                        labels = {
                            "pause": "Paused playback.",
                            "resume": "Resumed playback.",
                            "stop": "Stopped playback.",
                            "next": "Skipped to the next song.",
                            "previous": "Went back to the previous song.",
                        }
                        return ActionResult(
                            ok=True,
                            status=ActionStatus.SUCCESS,
                            verified=False,     # clicked, but the new state was not read back
                            message=labels[cmd],
                            data={"command": cmd, "button": btn.name},
                            execution_method="uia_media_button",
                        )

        # 4. Global Win32 media key fallback.
        key_map = {
            "pause": "play pause",
            "resume": "play pause",
            "stop": "media stop",
            "next": "next track",
            "previous": "previous track",
        }
        res = self._input.press_key(key_map[cmd])
        if not res.ok:
            return res
        labels = {
            "pause": "Sent pause media command.",
            "resume": "Sent resume media command.",
            "stop": "Sent stop media command.",
            "next": "Sent next track media command.",
            "previous": "Sent previous track media command.",
        }
        return ActionResult(
            ok=True,
            status=ActionStatus.PARTIAL,
            verified=False,
            message=labels[cmd],
            data={"command": cmd},
            execution_method="win32_media_key",
        )
