"""Spoken Morning Digest briefing generator (time, weather, reminders, news)."""

from __future__ import annotations

from datetime import datetime

import config
from core.tools.builtins import fetch_rss_headlines, fetch_weather


def generate_morning_digest(
    city: str | None = None,
    scheduler=None,
    weather_fn=None,
    news_fn=None,
    include_news: bool = True,
) -> str:
    """Build a concise, natural spoken daily briefing."""
    now = datetime.now()
    greeting = (
        "Good morning" if now.hour < 12 else ("Good afternoon" if now.hour < 17 else "Good evening")
    )
    parts = [f"{greeting}. It is {now.strftime('%A, %d %B %Y, %I:%M %p')}."]

    wx = (weather_fn or fetch_weather)(city or config.DEFAULT_CITY)
    if wx.ok:
        parts.append(wx.content)

    if scheduler is not None:
        active = scheduler.list_active()
        if active:
            if len(active) == 1:
                parts.append(f"You have 1 reminder: {active[0].message}.")
            else:
                names = ", ".join(t.message for t in active[:3])
                parts.append(f"You have {len(active)} reminders, including {names}.")
        else:
            parts.append("You have no pending reminders.")

    if include_news:
        news = (news_fn or fetch_rss_headlines)(max_items=config.DIGEST_MAX_HEADLINES)
        if news.ok:
            parts.append(news.content)

    return " ".join(parts)
