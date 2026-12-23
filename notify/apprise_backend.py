"""Apprise notification backend: sends notifications via Telegram, Discord, etc."""

import logging
import os
import tempfile

import apprise

from .immich import fetch_thumbnail
from .utils import build_click_url, ensure_jpeg, normalize_click_base, with_retry


def send_single_notification(
    user: dict,
    notification: dict,
    config: dict,
    logger: logging.Logger,
    thumbnail_override: bytes = None,
) -> bool:
    """Send a notification via Apprise."""
    name = user["name"]
    asset_id = notification.get("asset_id")
    apprise_url = user.get("apprise_url", "")

    if not apprise_url:
        logger.error(f"  [{name}] No apprise_url configured")
        return False

    immich_url = config["immich"]["url"]
    click_base = normalize_click_base(config["immich"].get("external_url"))
    retry_config = config["settings"]["retry"]
    api_key = user["immich_api_key"]

    # Thumbnail: use a freshly rendered composite directly (no preview exists yet in Immich)
    thumbnail_data = None
    if thumbnail_override:
        thumbnail_data = thumbnail_override
    elif asset_id:
        try:
            thumbnail_data = with_retry(
                lambda: ensure_jpeg(fetch_thumbnail(immich_url, api_key, asset_id, size="preview")),
                max_attempts=retry_config["max_attempts"],
                delay=retry_config["delay_seconds"],
                logger=logger,
            )
            logger.debug(f"  [{name}] Thumbnail: {len(thumbnail_data):,} bytes")
        except Exception as e:
            logger.warning(f"  [{name}] Could not fetch thumbnail: {e}")

    # Build message body — append click URL since Apprise has no Click header.
    # App-scheme deep links (immich://...) only work inside the Immich app, so
    # for Telegram/Discord/email use a plain web link instead.
    click_url = build_click_url(notification, click_base, mode="web")

    body = notification["message"]
    if click_url:
        body = f"{body}\n\n{click_url}"

    title = notification["title"]

    # One Apprise instance per URL (whitespace-separated for multi-target), so a
    # retry only repeats the target that failed
    targets = []
    for url in apprise_url.split():
        ap = apprise.Apprise()
        if ap.add(url):
            targets.append(ap)

    if not targets:
        logger.error(f"  [{name}] No valid Apprise URLs configured")
        return False

    # Send with attachment if available
    tmp_path = None
    try:
        attach = None
        if thumbnail_data:
            tmp_fd, tmp_path = tempfile.mkstemp(suffix=".jpg", prefix="memnotify-")
            os.write(tmp_fd, thumbnail_data)
            os.close(tmp_fd)
            attach = apprise.AppriseAttachment()
            attach.add(tmp_path)

        def notify_target(target):
            # Apprise reports a failed delivery by returning False, not by raising
            if not target.notify(title=title, body=body, attach=attach):
                raise RuntimeError("Apprise could not deliver the notification")

        delivered = 0
        for number, target in enumerate(targets, 1):
            try:
                with_retry(
                    lambda target=target: notify_target(target),
                    max_attempts=retry_config["max_attempts"],
                    delay=retry_config["delay_seconds"],
                    logger=logger,
                )
                delivered += 1
            except Exception as e:
                logger.error(f"  [{name}] Apprise target {number} of {len(targets)} failed: {e}")
        # Counts as sent once any target has it: sending again would repeat it there
        return delivered > 0

    except Exception as e:
        logger.error(f"  [{name}] Apprise notification failed: {e}")
        return False
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
