"""Refuse a site deploy from Friday 12:00 to Saturday 21:00 (Israel time).

A phone that is the tracker loads the site's files network-first whenever it restarts (Chrome
closing the tab, the watchdog), so a deploy during Shabbat could change the code under it while
nobody may touch it. In Israel Shabbat is over by 21:00 all year round.
Exit 1 inside that window; FORCE=1 overrides.

    python tools/shabbat_guard.py [--now 2026-12-18T15:00]
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from zoneinfo import ZoneInfo

TZ = ZoneInfo(os.environ.get("GUARD_TZ", "Asia/Jerusalem"))


def blocked(now: dt.datetime) -> bool:
    local = now.astimezone(TZ)
    wd = local.weekday()  # Monday 0 ... Friday 4, Saturday 5
    return (wd == 4 and local.hour >= 12) or (wd == 5 and local.hour < 21)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", help="ISO time to check instead of the current time (in the guard's time zone)")
    a = ap.parse_args(argv)
    now = dt.datetime.fromisoformat(a.now).replace(tzinfo=TZ) if a.now else dt.datetime.now(dt.UTC)
    if not blocked(now):
        print(f"ok to deploy ({now.astimezone(TZ):%a %H:%M} {TZ.key})")
        return 0
    if os.environ.get("FORCE") == "1":
        print(f"inside the Shabbat window ({now.astimezone(TZ):%a %H:%M}), deploying anyway (force)")
        return 0
    print(f"not deploying: {now.astimezone(TZ):%a %H:%M} {TZ.key} is inside Friday 12:00 - Saturday 21:00. "
          "Run again after Shabbat, or with force.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
