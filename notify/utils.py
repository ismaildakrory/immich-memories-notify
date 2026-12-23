"""Utility functions: retry logic, location formatting, delay calculation."""

import io
import random
import re
import time
from datetime import datetime, timedelta


def with_retry(func, max_attempts: int = 3, delay: int = 5, logger=None):
    """Execute function with retry logic."""
    last_error = None
    for attempt in range(1, max_attempts + 1):
        try:
            return func()
        except Exception as e:
            last_error = e
            if logger:
                logger.warning(f"Attempt {attempt}/{max_attempts} failed: {e}")
            if attempt < max_attempts:
                time.sleep(delay)
    raise last_error


def ensure_jpeg(data: bytes) -> bytes:
    """Re-encode WebP image data as JPEG.

    ntfy clients only render a preview for JPEG/PNG/GIF attachments, and show
    just "Attachment: <name>" for WebP. Immich serves its small thumbnails as
    WebP, and its preview format is configurable, so normalise before sending.
    """
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return data
    from PIL import Image
    out = io.BytesIO()
    Image.open(io.BytesIO(data)).convert("RGB").save(out, "JPEG", quality=85)
    return out.getvalue()


_PLURAL_RE = re.compile(r"\b1 (years|months|weeks|days|photos|moments|memories)\b")


def fix_plurals(text: str) -> str:
    """Turn '1 years ago' into '1 year ago' after template formatting."""
    if not text:
        return text
    return _PLURAL_RE.sub(lambda m: "1 " + ("memory" if m.group(1) == "memories" else m.group(1)[:-1]), text)


def format_template(template: str, fallback: str, **fields) -> str:
    """Fill a user-edited template; a broken one gives the fallback instead of an exception."""
    try:
        return template.format(**fields)
    except (KeyError, ValueError, IndexError, AttributeError):
        return fallback


def format_location(exif_info: dict) -> dict:
    """
    Extract location from exifInfo.
    Returns dict with 'location', 'city', 'country' keys.
    Location is formatted as "City, Country" or just one if other is missing.
    """
    if not exif_info:
        return {"location": "", "city": "", "country": ""}

    city = exif_info.get("city", "")
    country = exif_info.get("country", "")

    # Build location string
    if city and country:
        location = f"{city}, {country}"
    elif city:
        location = city
    elif country:
        location = country
    else:
        location = ""

    return {
        "location": location,
        "city": city,
        "country": country,
    }


def get_primary_album(asset_details: dict, albums: list = None) -> str | None:
    """
    Get the first album name for an asset.

    Immich v2 embedded an 'albums' array in asset details; v3 removed it, so
    callers on v3 pass the result of fetch_asset_albums() as `albums`.
    Returns album name or None if not in any album.
    """
    if albums is None:
        albums = asset_details.get("albums", [])
    if albums:
        return albums[0].get("albumName")
    return None


def calculate_random_delay(window_start: str, window_end: str, test_mode: bool = False, now: datetime = None) -> int:
    """
    Calculate random delay in seconds within a time window.
    window_start/window_end format: "HH:MM"
    Returns seconds to sleep. `now` is injectable for tests.
    """
    if test_mode:
        # In test mode, use 1-5 second delay
        return random.randint(1, 5)

    now = now or datetime.now()

    # Parse window times
    start_hour, start_min = map(int, window_start.split(":"))
    end_hour, end_min = map(int, window_end.split(":"))

    window_start_time = now.replace(hour=start_hour, minute=start_min, second=0, microsecond=0)
    window_end_time = now.replace(hour=end_hour, minute=end_min, second=0, microsecond=0)

    # Handle overnight windows (e.g., 23:00 to 01:00)
    if window_end_time <= window_start_time:
        window_end_time += timedelta(days=1)

    # If we're already past window start, random time from now to window end
    if now >= window_start_time:
        if now >= window_end_time:
            # Past window, no delay
            return 0
        # Random time between now and window end
        remaining_seconds = int((window_end_time - now).total_seconds())
        return random.randint(0, max(0, remaining_seconds))
    else:
        # Before window start, delay to random time in window
        window_duration = int((window_end_time - window_start_time).total_seconds())
        delay_to_start = int((window_start_time - now).total_seconds())
        random_offset = random.randint(0, window_duration)
        return delay_to_start + random_offset


def normalize_click_base(external_url: str) -> str:
    """Ensure the external URL has a scheme (users often omit it)."""
    base = (external_url or "").strip().rstrip("/")
    if base and not base.startswith(("http://", "https://")):
        base = f"https://{base}"
    return base


def build_click_url(notification: dict, click_base: str, mode: str = "app") -> str | None:
    """Pick the tap target for a notification.

    mode "app": Immich app deep links (immich://asset|album|memory?id=...), which
    open the mobile app directly. Features may set `app_click_url` for a
    better target (memory lane, trip album); otherwise the asset itself.
    mode "web": plain https links on the external URL (Apprise always uses
    this, since Telegram/email can't open app schemes).
    """
    asset_id = notification.get("asset_id")
    if mode == "app":
        if notification.get("app_click_url"):
            return notification["app_click_url"]
        if asset_id:
            return f"immich://asset?id={asset_id}"
    web = notification.get("click_url")
    if web and web.startswith(("http://", "https://")):
        return web
    if click_base:
        return f"{click_base}/photos/{asset_id}" if asset_id else f"{click_base}/"
    return None
