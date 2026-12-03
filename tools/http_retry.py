"""Retry explicit HTTP 429 responses; propagate all other failures."""
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError
from urllib.request import urlopen as _urlopen

DELAYS = (10, 30, 60, 180, 300, 600)

def urlopen(*args, **kwargs):
    for attempt in range(len(DELAYS) + 1):
        try:
            return _urlopen(*args, **kwargs)
        except HTTPError as exc:
            if exc.code != 429 or attempt == len(DELAYS):
                raise
            delay = DELAYS[attempt]
            hint = exc.headers.get('Retry-After') if exc.headers else None
            if hint:
                try:
                    seconds = int(hint)
                except ValueError:
                    try:
                        seconds = (parsedate_to_datetime(hint) - datetime.now(timezone.utc)).total_seconds()
                    except (ValueError, TypeError, OverflowError):
                        seconds = 0
                delay = max(delay, seconds)
            exc.close()
            print(f'HTTP 429: retry {attempt + 1}/{len(DELAYS)} in {delay}s', flush=True)
            time.sleep(delay)
