from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from croniter import croniter

from .api import identity
from .config import load

log = logging.getLogger(__name__)


def due(settings, state, now: datetime):
    """Walk UTC minutes so nonexistent local times disappear; dedupe repeated local times."""
    now = now.astimezone(UTC).replace(second=0, microsecond=0)
    fingerprint = identity([settings.schedule.cron, settings.schedule.timezone])
    cursor_key = "schedule:cursor:" + fingerprint
    previous = state.get(cursor_key)
    cursor = datetime.fromisoformat(previous) if previous else now - timedelta(minutes=1)
    oldest = now - timedelta(hours=settings.schedule.catch_up_max_hours)
    if settings.schedule.catch_up:
        cursor = max(cursor, oldest)
    else:
        cursor = max(cursor, now - timedelta(minutes=1))
    matches = []
    while cursor < now:
        cursor += timedelta(minutes=1)
        local = cursor.astimezone(ZoneInfo(settings.schedule.timezone)).replace(tzinfo=None)
        marker = "schedule:tick:" + fingerprint + ":" + local.isoformat()
        if croniter.match(settings.schedule.cron, local) and not state.get(marker):
            matches.append((cursor, marker))
    # Only the latest missed occurrence is caught up. Earlier ones cannot become duplicate runs later.
    return cursor_key, now, matches[-1:]


def schedule_loop(config_path, state, execute, stop):
    while not stop.is_set():
        try:
            settings = load(config_path)
            if str(state.directory) != settings.runtime.state_dir:
                raise ValueError(
                    "state_dir changed; restart the container to use a different state directory"
                )
            cursor_key, current, matches = due(settings, state, datetime.now(UTC))
            for occurrence, marker in matches:
                # Claim before work; failed runs are visible and retried explicitly with `run`.
                with state.lock():
                    if state.get(marker):
                        continue
                    state.set(marker, {"claimed_at": datetime.now(UTC).isoformat()})
                try:
                    execute(settings, occurrence.astimezone(ZoneInfo(settings.schedule.timezone)).date())
                except Exception as exc:
                    log.error("scheduled run failed: %s", exc)
            state.set(cursor_key, current.isoformat())
            stop.wait(settings.schedule.poll_seconds)
        except Exception as exc:
            log.error("scheduler configuration/state error: %s", exc)
            time.sleep(10)
