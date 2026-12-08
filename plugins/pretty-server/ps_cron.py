"""Cron helpers. Times follow the DriveCat host local timezone (R3), like the host's own jobs."""

from datetime import UTC, datetime


def local_zone():
    try:
        from tzlocal import get_localzone
        return get_localzone()
    except Exception:  # noqa: BLE001 - tzlocal ships with APScheduler, but never break on it
        return datetime.now().astimezone().tzinfo


def zone_name():
    zone = local_zone()
    return getattr(zone, "key", None) or getattr(zone, "zone", None) or str(zone)


def trigger(expr):
    from apscheduler.triggers.cron import CronTrigger
    text = " ".join(str(expr or "").split())
    if len(text.split(" ")) != 5:
        raise ValueError("Cron 需为 5 段：分 时 日 月 星期")
    try:
        cron = CronTrigger.from_crontab(text, timezone=local_zone())
    except ValueError as exc:
        raise ValueError(f"Cron 无效：{exc}") from None
    # APScheduler proves "never" by scanning to year 9999 (~1 s on the event loop): check months first.
    if not _has_day(cron) or cron.get_next_fire_time(None, datetime.now(local_zone())) is None:
        raise ValueError("Cron 永远不会触发（例如 2 月 30 日），请检查日期")
    return cron


def _has_day(cron):
    """Some month has a matching day (leap year, so Feb 29 counts). Weekdays always recur, so ignore them."""
    try:
        fields = {f.name: f for f in cron.fields}
        for month in range(1, 13):
            first = datetime(2028, month, 1, tzinfo=UTC)
            if fields["month"].get_next_value(first) == month and fields["day"].get_next_value(first) is not None:
                return True
        return False
    except Exception:  # noqa: BLE001 - APScheduler internals changed: let get_next_fire_time decide
        return True


def normalize(expr):
    trigger(expr)
    return " ".join(str(expr).split())


def next_fire(expr, after=None, count=1):
    """Next fire times (timezone-aware) strictly after `after` (default: now), compared as instants."""
    cron = trigger(expr)
    zone = local_zone()
    floor = (after or datetime.now(zone)).timestamp()
    start = floor + 1e-6
    result = []
    for _ in range(count * 200):  # bounded: each retry moves at least a minute
        if len(result) >= count:
            break
        # APScheduler returns the first fire time >= start. Inside a DST fall-back hour (zoneinfo) it can
        # answer a time at or before start, which would re-fire every tick: step past it in real time.
        fire = cron.get_next_fire_time(None, datetime.fromtimestamp(start, zone))
        if fire is None:
            break
        if fire.timestamp() <= floor:
            start += 60
            continue
        result.append(fire)
        floor = fire.timestamp()
        start = floor + 1e-6
    return result
