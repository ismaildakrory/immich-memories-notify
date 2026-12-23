"""
Immich Memories Notify
======================
Sends daily memory notifications to all configured users.

Layered priority system (birthday pre-empts window 1):
  1. Pending specials (T&N/Trip/Collage) claim the first eligible
     window that lists them. One special per day per user.
  2. Otherwise: pick from the window's regular events
     (memory/person/album) with memory getting a 10% weight boost.
Every window works the same way; window 1 lists only `memory` by default,
add more events to it to let it vary.
Fallback is always a person photo.

Usage:
    python -m notify --slot 1        # Send notifications for window 1
    python -m notify --slot 1 --test # Test mode (uses any available date)
    python -m notify --slot 1 --dry-run # Show what would be sent without sending
    python -m notify --check-updates # Check GitHub for new releases
    python -m notify --catch-up      # Run any window missed today (container was down)
"""

import argparse
import contextlib
import logging
import random
import sys
import time
from datetime import date, datetime

import requests

from .config import (
    append_history,
    engine_lock,
    get_assets_sent_today,
    get_context_last_tried,
    get_context_last_used,
    get_ever_sent_assets,
    get_lane_ids,
    get_recent_assets,
    get_slots_sent_today,
    get_window_events,
    is_feature_ready,
    load_config,
    load_state,
    mark_asset_sent_recent,
    mark_context_tried,
    mark_context_used,
    mark_feature_fired,
    mark_run_done,
    mark_run_started,
    mark_slot_sent,
    mark_special_sent_today,
    record_lane,
    running_slots,
    save_state,
    setup_logging,
    slot_run_lock,
    slots_due_for_catch_up,
    was_special_sent_today,
)
from .defaults import DEFAULT_SETTINGS
from .dispatcher import send_notification
from .features.albums import prepare_album_notification
from .features.birthday import find_birthday_people, prepare_birthday_notification
from .features.context import cleanup_lanes, normalize_themes, prepare_context_notification
from .features.memories import prepare_memory_notification
from .features.persons import prepare_person_notification
from .features.then_and_now import find_then_and_now_candidate, prepare_then_and_now_notification
from .features.trip import find_trip_candidate, prepare_trip_notification
from .immich import (
    PickPolicy,
    fetch_memories,
    fetch_people,
    filter_todays_memories,
    get_top_persons,
    parse_memories,
)
from .utils import calculate_random_delay, with_retry

SPECIAL_EVENTS = {"then_and_now", "trip_highlights", "collage"}
REGULAR_EVENTS = {"memory", "person", "album", "context"}

MEMORY_WEIGHT = 1.1
NORMAL_WEIGHT = 1.0


def select_event_type(eligible_events: list) -> str:
    """Pick a regular event type randomly. Memory gets 10% boost."""
    if not eligible_events:
        return "person"
    weights = [MEMORY_WEIGHT if e == "memory" else NORMAL_WEIGHT for e in eligible_events]
    return random.choices(eligible_events, weights=weights, k=1)[0]


def process_user_window(
    user: dict,
    config: dict,
    state: dict,
    target_date: date,
    slot: int,
    test_mode: bool = False,
    dry_run: bool = False,
    force: bool = False,
    logger: logging.Logger = None,
) -> dict:
    """
    Process a single notification window for a user.

    Birthday pre-empts window 1.
    Layer 1: If a special (T&N/Trip/Collage) is pending and listed in the
             window's events, it claims the window. One special per day per user.
    Layer 2: Otherwise, pick from the window's regular events (memory/person/album)
             with memory getting a 10% boost.
    Fallback is always a person photo.

    Returns dict with 'success' bool and 'asset_id' if sent.
    """
    name = user["name"]
    api_key = user["immich_api_key"]
    enabled = user.get("enabled", True)

    result = {"success": True, "name": name, "asset_id": None}

    if not enabled:
        logger.info(f"  [{name}] Skipped (disabled)")
        return result

    if not api_key:
        logger.error(f"  [{name}] No API key configured")
        result["success"] = False
        return result

    # Check if window already sent today
    slots_sent = get_slots_sent_today(state, name, target_date)
    if not force and not test_mode and slot in slots_sent:
        logger.info(f"  [{name}] Window {slot} already sent today, skipping")
        return result

    immich_url = config["immich"]["url"]
    click_base = config["immich"].get("external_url") or ""
    if click_base and not click_base.startswith(("http://", "https://")):
        click_base = f"https://{click_base}"
    retry_config = config["settings"]["retry"]
    settings = config["settings"]

    # Templates for the person-photo fallback; everything else lives in _execute_event
    person_messages = config.get("person_messages", [])
    video_person_messages = config.get("video_person_messages", [])
    person_titles = config.get("person_titles", [])

    top_persons_limit = settings.get("top_persons_limit", 5)
    exclude_recent_days = settings.get("exclude_recent_days", 30)
    user_album_names = user.get("album_names", [])

    logger.info(f"  [{name}] Processing slot {slot}...")

    # Avoid repeats: anything sent today plus anything sent within asset_repeat_days
    repeat_days = settings.get("asset_repeat_days", DEFAULT_SETTINGS["asset_repeat_days"])
    assets_sent_today = get_assets_sent_today(state, name, target_date)
    assets_sent = assets_sent_today | get_recent_assets(state, name, target_date, repeat_days)
    # Picking policy: favour never-sent photos and favourites, skip screenshots
    policy = PickPolicy(
        seen_ids=get_ever_sent_assets(state, name),
        skip_screenshots=settings.get("skip_screenshots", DEFAULT_SETTINGS["skip_screenshots"]),
    )

    # Fetch memories with retry
    try:
        memories = with_retry(
            lambda: fetch_memories(immich_url, api_key),
            max_attempts=retry_config["max_attempts"],
            delay=retry_config["delay_seconds"],
            logger=logger,
        )
    except Exception as e:
        logger.error(f"  [{name}] Failed to fetch memories: {e}")
        result["success"] = False
        return result

    # Lanes this app created are memories too: never read them back as "on this day"
    lane_ids = get_lane_ids(state, name)
    memories = [m for m in memories if m.get("id") not in lane_ids]

    # Filter for today
    todays = filter_todays_memories(memories, target_date)

    # In test mode, find any date with memories
    if test_mode and not todays:
        for memory in memories[:10]:
            show_at = memory.get("showAt", "")
            if show_at:
                test_date = datetime.strptime(show_at[:10], "%Y-%m-%d").date()
                todays = filter_todays_memories(memories, test_date)
                if todays:
                    logger.info(f"  [{name}] Test mode: using date {test_date}")
                    break

    # Parse memories by year
    parsed = parse_memories(todays) if todays else {"years": [], "by_year": {}}
    has_memories = bool(parsed["years"])

    if has_memories:
        logger.debug(f"  [{name}] Memories: {parsed['total_assets']} assets")

    # Fetch all people once (shared by birthday check and top persons)
    try:
        all_people = with_retry(
            lambda: fetch_people(immich_url, api_key),
            max_attempts=retry_config["max_attempts"],
            delay=retry_config["delay_seconds"],
            logger=logger,
        )
    except Exception as e:
        logger.warning(f"  [{name}] Could not fetch people: {e}")
        all_people = []

    # Get top persons for this user
    try:
        top_persons = get_top_persons(immich_url, api_key, limit=top_persons_limit, logger=logger, people=all_people)
        top_person_ids = {p["id"] for p in top_persons}
    except Exception as e:
        logger.warning(f"  [{name}] Could not fetch top persons: {e}")
        top_persons = []
        top_person_ids = set()

    notification = None

    # --- Birthday check (pre-empts everything on window 1) ---
    birthday_enabled = settings.get("birthday_enabled", True)
    if birthday_enabled and slot == 1:
        birthday_messages = config.get("birthday_messages", [])
        birthday_titles = config.get("birthday_titles", [])
        try:
            birthday_people = find_birthday_people(
                immich_url=immich_url,
                api_key=api_key,
                target_date=target_date,
                logger=logger,
                people=all_people,
            )
            if birthday_people:
                person = random.choice(birthday_people)
                notification = prepare_birthday_notification(
                    birthday_person=person,
                    immich_url=immich_url,
                    api_key=api_key,
                    messages=birthday_messages,
                    test_mode=test_mode,
                    logger=logger,
                    title_templates=birthday_titles,
                    exclude_asset_ids=assets_sent,
                    exclude_days=exclude_recent_days,
                    policy=policy,
                )
                if notification:
                    logger.info(f"  [{name}] Sending birthday notification for {person['name']}")
        except Exception as e:
            logger.warning(f"  [{name}] Birthday check failed: {e}")

    # --- Housekeeping: remove old memory lanes this app created (real runs only) ---
    if not (test_mode or dry_run):
        try:
            lane_keep_days = settings.get("lane_keep_days", DEFAULT_SETTINGS["lane_keep_days"])
            cleanup_lanes(immich_url, api_key, state, name, lane_keep_days, target_date, logger)
        except Exception as e:
            logger.warning(f"  [{name}] Memory lane cleanup failed: {e}")

    # --- Layered event selection ---
    if not notification:
        window_events = get_window_events(config, slot)

        # Layer 1: Special priority (one per day)
        tan_enabled = settings.get("then_and_now_enabled", True)
        trip_enabled = settings.get("trip_highlights_enabled", True)
        collage_enabled = settings.get("weekly_collage_enabled", False)
        tan_cooldown = settings.get("then_and_now_cooldown_days", 7)
        trip_cooldown = settings.get("trip_highlights_cooldown_days", 7)
        collage_cooldown = settings.get("collage_cooldown_days", 7)
        tan_ready = tan_enabled and (test_mode or is_feature_ready(state, name, "last_tan_date", tan_cooldown, target_date))
        trip_ready = trip_enabled and (test_mode or is_feature_ready(state, name, "last_trip_date", trip_cooldown, target_date))
        collage_ready = collage_enabled and (test_mode or is_feature_ready(state, name, "last_collage_date", collage_cooldown, target_date))

        special_already_sent = not test_mode and was_special_sent_today(state, name, target_date)

        if not special_already_sent:
            pending = []
            if tan_ready and "then_and_now" in window_events:
                pending.append("then_and_now")
            if trip_ready and "trip_highlights" in window_events:
                pending.append("trip_highlights")
            if collage_ready and "collage" in window_events:
                pending.append("collage")

            if pending:
                selected_special = random.choice(pending)
                notification = _execute_event(
                    selected_special, user=user, config=config, state=state,
                    target_date=target_date, slot=slot, parsed=parsed,
                    assets_sent=assets_sent, assets_sent_today=assets_sent_today, top_persons=top_persons,
                    top_person_ids=top_person_ids, test_mode=test_mode,
                    logger=logger, click_base=click_base, dry_run=dry_run, policy=policy,
                )
                if not notification:
                    logger.warning(
                        f"  [{name}] {selected_special} produced no content, "
                        f"falling back to a regular event"
                    )

        # Layer 2: Regular events (memory/person/album/context)
        if not notification:
            # At most one themed memory a day: each one creates a lane in Immich (test runs create none)
            context_ready = bool(normalize_themes(settings.get("context_themes"))) and (
                test_mode or target_date.isoformat() not in get_context_last_used(state, name).values()
            )
            eligible = [e for e in window_events
                        if e in REGULAR_EVENTS
                        and not (e == "memory" and not has_memories)
                        and not (e == "album" and not user_album_names)
                        and not (e == "context" and not context_ready)]

            for _attempt in range(3):
                if not eligible:
                    break
                selected = select_event_type(eligible)
                try:
                    notification = _execute_event(
                        selected, user=user, config=config, state=state,
                        target_date=target_date, slot=slot, parsed=parsed,
                        assets_sent=assets_sent, assets_sent_today=assets_sent_today, top_persons=top_persons,
                        top_person_ids=top_person_ids, test_mode=test_mode,
                        logger=logger, click_base=click_base, dry_run=dry_run, policy=policy,
                    )
                except Exception as e:
                    logger.warning(f"  [{name}] {selected} failed, trying another event: {e}")
                if notification:
                    break
                eligible.remove(selected)

        # Fallback: person photo
        if not notification:
            notification = prepare_person_notification(
                top_persons=top_persons,
                assets_sent=assets_sent,
                immich_url=immich_url,
                api_key=api_key,
                exclude_days=exclude_recent_days,
                person_messages=person_messages,
                test_mode=test_mode,
                logger=logger,
                settings=settings,
                video_person_messages=video_person_messages,
                title_templates=person_titles,
                policy=policy,
            )

    if not notification or not notification.get("has_content"):
        logger.warning(f"  [{name}] No content available for slot {slot}, nothing sent")
        return result

    if dry_run:
        logger.info(f"  [{name}] [DRY RUN] Would send: {notification['title']} - {notification['message']}")
        if notification.get("location"):
            logger.debug(f"  [{name}] Location: {notification['location']}")
        if notification.get("album_name"):
            logger.debug(f"  [{name}] Album: {notification['album_name']}")
        return result

    # Send the notification
    thumbnail_override = (
        notification.get("composite_image") if notification.get("is_then_and_now")
        else notification.get("collage_data") if notification.get("is_trip") or notification.get("is_collage")
        else None
    )
    success = send_notification(
        user=user,
        notification=notification,
        config=config,
        logger=logger,
        thumbnail_override=thumbnail_override,
    )

    if success:
        logger.info(f"  [{name}] Notification sent for slot {slot}!")
        result["asset_id"] = notification.get("asset_id")

        if not test_mode:
            mark_slot_sent(state, name, target_date, slot, notification.get("asset_id"))
            # A lane shows several photos: all of them count as sent
            for sent_asset_id in notification.get("asset_ids") or [notification.get("asset_id")]:
                mark_asset_sent_recent(state, name, target_date, sent_asset_id)
            append_history(state, name, {
                "date": target_date.isoformat(),
                "time": datetime.now().isoformat(timespec="seconds"),
                "slot": slot,
                "kind": _notification_kind(notification),
                "asset_id": notification.get("asset_id"),
                "title": notification.get("title"),
                "person": notification.get("person_name"),
                "year": notification.get("year"),
                "video": bool(notification.get("is_video")),
            })
            # Mark feature cooldowns
            if notification.get("is_trip"):
                mark_feature_fired(state, name, "last_trip_date", target_date)
                trip_key = notification.get("trip_key", "")
                if trip_key:
                    user_state = state.setdefault("users", {}).setdefault(name, {})
                    shown = user_state.setdefault("trips_shown", {})
                    shown[trip_key] = target_date.isoformat()
                    repeat_days = settings.get("trip_highlights_repeat_days", 90)
                    for key in list(shown):
                        try:
                            if (target_date - date.fromisoformat(shown[key])).days >= repeat_days:
                                del shown[key]
                        except (ValueError, TypeError):
                            del shown[key]
            elif notification.get("is_then_and_now"):
                mark_feature_fired(state, name, "last_tan_date", target_date)
                user_state = state.setdefault("users", {}).setdefault(name, {})
                person_id = notification.get("person_id", "")
                if person_id:
                    used = user_state.setdefault("tan_persons_used", [])
                    used.append(person_id)
                    user_state["tan_persons_used"] = used[-20:]
                pair_key = notification.get("tan_pair_key", "")
                if pair_key:
                    pairs = user_state.setdefault("tan_pairs_used", [])
                    pairs.append(pair_key)
                    user_state["tan_pairs_used"] = pairs[-50:]
            elif notification.get("is_collage"):
                mark_feature_fired(state, name, "last_collage_date", target_date)
            elif notification.get("is_context"):
                mark_context_used(state, name, notification["context_theme"], target_date)
            # Track that a special fired today (one per day)
            if notification.get("is_trip") or notification.get("is_then_and_now") or notification.get("is_collage"):
                mark_special_sent_today(state, name, target_date)
    else:
        result["success"] = False

    return result


def _execute_event(
    event_type: str,
    user: dict,
    config: dict,
    state: dict,
    target_date: date,
    slot: int,
    parsed: dict,
    assets_sent: set,
    top_persons: list,
    top_person_ids: set,
    test_mode: bool,
    logger: logging.Logger,
    click_base: str,
    assets_sent_today: set = None,
    dry_run: bool = False,
    policy: PickPolicy = None,
) -> dict:
    """Execute a specific event type and return notification dict or None."""
    # Test/dry-run runs must not write to the Immich library (albums, uploads)
    upload = not (test_mode or dry_run)
    immich_url = config["immich"]["url"]
    api_key = user["immich_api_key"]
    settings = config["settings"]
    name = user["name"]

    messages = config.get("messages", [])
    person_messages = config.get("person_messages", [])
    video_messages = config.get("video_messages", [])
    video_person_messages = config.get("video_person_messages", [])
    memory_titles = config.get("memory_titles", [])
    person_titles = config.get("person_titles", [])
    album_messages = config.get("album_messages", [])
    video_album_messages = config.get("video_album_messages", [])
    album_titles = config.get("album_titles", [])
    context_messages = config.get("context_messages", [])
    context_titles = config.get("context_titles", [])
    tan_messages = config.get("then_and_now_messages", [])
    tan_titles = config.get("then_and_now_titles", [])
    trip_messages = config.get("trip_highlights_messages", [])
    trip_titles = config.get("trip_highlights_titles", [])

    exclude_recent_days = settings.get("exclude_recent_days", 30)
    user_album_names = user.get("album_names", [])

    if event_type == "memory":
        return prepare_memory_notification(
            parsed=parsed,
            slot=slot,
            assets_sent=assets_sent,
            top_person_ids=top_person_ids,
            immich_url=immich_url,
            api_key=api_key,
            messages=messages,
            test_mode=test_mode,
            logger=logger,
            settings=settings,
            video_messages=video_messages,
            target_date=target_date,
            title_templates=memory_titles,
            assets_sent_today=assets_sent_today,
            policy=policy,
        )

    elif event_type == "person":
        return prepare_person_notification(
            top_persons=top_persons,
            assets_sent=assets_sent,
            immich_url=immich_url,
            api_key=api_key,
            exclude_days=exclude_recent_days,
            person_messages=person_messages,
            test_mode=test_mode,
            logger=logger,
            settings=settings,
            video_person_messages=video_person_messages,
            title_templates=person_titles,
            policy=policy,
        )

    elif event_type == "album":
        return prepare_album_notification(
            album_names=user_album_names,
            assets_sent=assets_sent,
            immich_url=immich_url,
            api_key=api_key,
            album_messages=album_messages,
            test_mode=test_mode,
            logger=logger,
            settings=settings,
            video_album_messages=video_album_messages,
            title_templates=album_titles,
            target_date=target_date,
            policy=policy,
        )

    elif event_type == "context":
        skipped = []
        try:
            notification = prepare_context_notification(
                themes=settings.get("context_themes", []),
                assets_sent=assets_sent,
                immich_url=immich_url,
                api_key=api_key,
                messages=context_messages,
                test_mode=test_mode,
                logger=logger,
                settings=settings,
                title_templates=context_titles,
                last_used=get_context_last_used(state, name),
                last_tried=get_context_last_tried(state, name),
                skipped=skipped,
                upload=upload,
                click_base=click_base,
                policy=policy,
            )
        except Exception as e:
            logger.warning(f"  [{name}] Themed memory failed: {e}")
            return None
        if upload:
            mark_context_tried(state, name, skipped, target_date)
        if upload and notification and notification.get("lane_id"):
            # Tracked as soon as it exists, so it is cleaned up even if sending fails. The theme also
            # counts as used right away: a failed send must not create another lane in the next window.
            record_lane(state, name, notification["lane_id"], target_date)
            mark_context_used(state, name, notification["context_theme"], target_date)
        return notification

    elif event_type == "then_and_now":
        tan_min_gap = settings.get("then_and_now_min_gap", 3)
        year_range = settings.get("year_range", 5)
        try:
            user_tan_state = state.get("users", {}).get(name, {})
            used_persons = user_tan_state.get("tan_persons_used", [])
            used_pairs = user_tan_state.get("tan_pairs_used", [])
            candidate = find_then_and_now_candidate(
                immich_url=immich_url,
                api_key=api_key,
                top_persons=top_persons,
                target_date=target_date,
                min_gap=tan_min_gap,
                year_range=year_range,
                logger=logger,
                used_person_ids=used_persons,
                used_pairs=used_pairs,
                policy=policy,
            )
            if candidate:
                notification = prepare_then_and_now_notification(
                    candidate=candidate,
                    immich_url=immich_url,
                    api_key=api_key,
                    messages=tan_messages,
                    test_mode=test_mode,
                    logger=logger,
                    title_templates=tan_titles,
                    upload=upload,
                )
                if notification:
                    logger.info(f"  [{name}] Sending Then & Now ({candidate['then_year']} → {candidate['now_year']})")
                return notification
        except Exception as e:
            logger.warning(f"  [{name}] Then & Now failed: {e}")
        return None

    elif event_type == "trip_highlights":
        home_cities = user.get("home_cities") or ([user["home_city"]] if user.get("home_city") else [])
        trip_min_photos = settings.get("trip_highlights_min_photos", 5)
        year_range = settings.get("year_range", 5)
        trip_repeat_days = settings.get("trip_highlights_repeat_days", 90)
        try:
            trips_shown = state.get("users", {}).get(name, {}).get("trips_shown", {})
            trip = find_trip_candidate(
                immich_url=immich_url,
                api_key=api_key,
                target_date=target_date,
                home_cities=home_cities,
                min_photos=trip_min_photos,
                year_range=year_range,
                logger=logger,
                used_trips=trips_shown,
                repeat_days=trip_repeat_days,
                policy=policy,
            )
            if trip:
                notification = prepare_trip_notification(
                    trip=trip,
                    immich_url=immich_url,
                    api_key=api_key,
                    messages=trip_messages,
                    test_mode=test_mode,
                    logger=logger,
                    title_templates=trip_titles,
                    click_base=click_base,
                    upload=upload,
                )
                if notification:
                    logger.info(f"  [{name}] Sending Trip Highlights ({trip['city']}, {trip['year']})")
                return notification
        except Exception as e:
            logger.warning(f"  [{name}] Trip Highlights failed: {e}")
        return None

    elif event_type == "collage":
        from .features.collage import generate_weekly_collage
        try:
            collage_notification = generate_weekly_collage(
                user=user,
                config=config,
                target_date=target_date,
                settings=settings,
                logger=logger,
                test_mode=test_mode,
                upload=upload,
                policy=policy,
            )
            if collage_notification and collage_notification.get("has_content"):
                collage_notification["is_collage"] = True
                logger.info(f"  [{name}] Sending Weekly Collage")
                return collage_notification
        except Exception as e:
            logger.warning(f"  [{name}] Collage failed: {e}")
        return None

    return None


def _notification_kind(notification: dict) -> str:
    for flag, kind in (("is_birthday", "birthday"), ("is_then_and_now", "then_and_now"), ("is_trip", "trip"),
                       ("is_collage", "collage"), ("is_context", "context"), ("is_album_photo", "album"),
                       ("is_person_photo", "person")):
        if notification.get(flag):
            return kind
    return "memory"


TAG_BACKFILL_VERSION = 2


def _tag_existing_generated(config_path: str):
    """One-time backfill: find assets uploaded by the app and tag them."""
    from .immich import (
        GENERATED_FILENAME_PREFIX,
        GENERATED_TAG_NAME,
        LEGACY_GENERATED_FILENAMES,
        _get_or_create_tag,
        is_generated_search_item,
    )

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    logger = logging.getLogger("immich-memories-notify")
    config = load_config(config_path)
    immich_url = config["immich"]["url"]

    for user in config.get("users", []):
        if not user.get("enabled", True):
            continue
        name = user["name"]
        api_key = user["immich_api_key"]
        logger.info(f"[{name}] Scanning for app-generated assets...")

        tag_id = _get_or_create_tag(immich_url, api_key)
        if not tag_id:
            logger.error(f"[{name}] Could not create tag '{GENERATED_TAG_NAME}'")
            continue

        # Search by filename: current uploads use memnotify-collage-*.jpg, older ones
        # were plain "collage.jpg". Immich matches originalFileName as a substring, so
        # confirm each hit with the same check the pickers use.
        headers = {"Accept": "application/json", "x-api-key": api_key, "Content-Type": "application/json"}
        asset_ids = []
        for term in (GENERATED_FILENAME_PREFIX, *LEGACY_GENERATED_FILENAMES):
            page = 1
            while True:
                resp = requests.post(
                    f"{immich_url}/api/search/metadata", headers=headers,
                    json={"originalFileName": term, "size": 200, "page": page}, timeout=30,
                )
                if resp.status_code != 200:
                    break
                data = resp.json().get("assets", {})
                items = data.get("items", []) if isinstance(data, dict) else data
                asset_ids.extend(a["id"] for a in items if a.get("id") and is_generated_search_item(a) and a["id"] not in asset_ids)
                if len(items) < 200:
                    break
                page += 1

        if not asset_ids:
            logger.info(f"[{name}] No app-generated assets found")
            continue

        tagged = 0
        for i in range(0, len(asset_ids), 25):
            batch = asset_ids[i:i + 25]
            try:
                resp = requests.put(
                    f"{immich_url}/api/tags/{tag_id}/assets",
                    headers=headers, json={"ids": batch}, timeout=60,
                )
                if resp.status_code == 200:
                    tagged += len(batch)
            except Exception as e:
                logger.warning(f"[{name}] Error tagging batch: {e}")

        logger.info(f"[{name}] Tagged {tagged} assets as '{GENERATED_TAG_NAME}'")

    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Send Immich memory notifications",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python -m notify --slot 1          # Send window 1 notification (with random delay)
  python -m notify --slot 2 --test   # Test window 2 (minimal delay)
  python -m notify --slot 1 --dry-run # Preview window 1 without sending
  python -m notify --slot 1 --force   # Force send even if already sent
  python -m notify --slot 1 --no-delay # Send immediately without random delay
  python -m notify --catch-up         # Run windows missed today (scheduler calls this periodically)
        """,
    )
    parser.add_argument("--config", default="config.yaml", help="Path to config file")
    parser.add_argument("--slot", type=int, help="Notification window number (1, 2, 3, ...)")
    parser.add_argument("--check-updates", action="store_true", help="Check for new releases on GitHub")
    parser.add_argument("--test", action="store_true", help="Test mode (minimal delays, use any date)")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be sent")
    parser.add_argument("--force", action="store_true", help="Force send even if already sent today")
    parser.add_argument("--no-delay", action="store_true", help="Skip random delay, send immediately")
    parser.add_argument("--date", help="Specific date to check (YYYY-MM-DD)")
    parser.add_argument("--tag-generated", action="store_true", help="Tag existing app-generated assets in Immich (one-time backfill)")
    parser.add_argument("--catch-up", action="store_true", help="Run any window that was missed today (used by the scheduler every 10 minutes)")
    args = parser.parse_args()

    if args.check_updates:
        from .update_check import check_for_updates
        logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        logger = logging.getLogger("immich-memories-notify")
        return check_for_updates(config_path=args.config, logger=logger)

    if args.tag_generated:
        return _tag_existing_generated(args.config)

    if not args.slot and not args.catch_up:
        parser.error("--slot is required (unless using --check-updates, --tag-generated or --catch-up)")

    # Load config first to get log settings
    try:
        config = load_config(args.config)
    except Exception as e:
        print(f"Error loading config: {e}")
        return 1

    # Setup logging
    settings = config.get("settings", {})
    logger = setup_logging(
        level=settings.get("log_level", "INFO"),
        log_file=settings.get("log_file"),
    )

    # Determine target date
    if args.date:
        try:
            target_date = datetime.strptime(args.date, "%Y-%m-%d").date()
        except ValueError:
            logger.error(f"Invalid date format: {args.date} (use YYYY-MM-DD)")
            return 1
    else:
        target_date = date.today()

    state_file = settings.get("state_file", "state/state.json")
    notification_windows = settings.get("notification_windows", DEFAULT_SETTINGS["notification_windows"])

    if args.catch_up:
        return run_catch_up(args, config, notification_windows, state_file, target_date, logger)

    return run_slot(args, config, args.slot, notification_windows, state_file, target_date, logger, use_delay=not args.no_delay)


def run_catch_up(args, config: dict, notification_windows: list, state_file: str, target_date: date, logger) -> int:
    """Run any window whose scheduled run never completed today (see slots_due_for_catch_up)."""
    running = running_slots(state_file, range(1, len(notification_windows) + 1))
    due = slots_due_for_catch_up(notification_windows, load_state(state_file), datetime.now(), running=running)
    if not due:
        logger.debug("Catch-up: nothing due")
        return 0
    logger.info(f"Catch-up: window(s) {due} did not complete today — running now")
    rc = 0
    for slot in due:
        rc |= run_slot(args, config, slot, notification_windows, state_file, target_date, logger, use_delay=False)
    return rc


def run_slot(args, config: dict, slot: int, notification_windows: list, state_file: str, target_date: date, logger,
             use_delay: bool = True) -> int:
    """Process one window for all enabled users: mark started, wait, process, mark done.

    Only one real run per window at a time. Test and dry runs take no lock and never save state.
    """
    if args.test or args.dry_run:
        return _run_slot(args, config, slot, notification_windows, state_file, target_date, logger, use_delay, real_run=False)
    with slot_run_lock(state_file, slot) as acquired:
        if not acquired and not args.force:
            logger.info(f"Window {slot} already has a run waiting or sending, skipping (use --force to send anyway)")
            return 0
        return _run_slot(args, config, slot, notification_windows, state_file, target_date, logger, use_delay, real_run=True)


def _run_slot(args, config: dict, slot: int, notification_windows: list, state_file: str, target_date: date, logger,
              use_delay: bool, real_run: bool) -> int:
    logger.info("=" * 60)
    logger.info("Immich Memories Notify")
    logger.info("=" * 60)
    logger.info(f"Date:    {target_date}")
    logger.info(f"Slot:    {slot}")
    logger.info(f"Config:  {args.config}")

    if args.test:
        logger.info("Mode:    TEST")
    if args.dry_run:
        logger.info("Mode:    DRY RUN")
    if args.force:
        logger.info("Mode:    FORCE")

    # Record that this run started (before the delay) so --catch-up doesn't double-fire
    if real_run:
        with engine_lock(state_file):
            state = load_state(state_file)
            mark_run_started(state, target_date, slot)
            save_state(state_file, state)

    # Calculate and apply random delay for this window
    if use_delay and not args.dry_run:
        if slot <= len(notification_windows):
            window = notification_windows[slot - 1]
            delay_seconds = calculate_random_delay(
                window["start"],
                window["end"],
                test_mode=args.test,
            )

            if delay_seconds > 0:
                delay_minutes = delay_seconds // 60
                logger.info(f"Window:  {window['start']} - {window['end']}")
                if args.test:
                    logger.info(f"Delay:   {delay_seconds} seconds (test mode)")
                else:
                    logger.info(f"Delay:   ~{delay_minutes} minutes")
                time.sleep(delay_seconds)
        else:
            logger.warning(f"No window configured for slot {slot}, sending immediately")

    # Test and dry runs save nothing, so they need no lock
    with engine_lock(state_file) if real_run else contextlib.nullcontext():
        return _process_users(args, config, slot, state_file, target_date, logger, real_run)


def _process_users(args, config: dict, slot: int, state_file: str, target_date: date, logger, real_run: bool) -> int:
    """Send this window's notification to every enabled user. A problem with one user never stops the others."""
    # Load state (fresh — another process may have written during the delay)
    state = load_state(state_file)

    # One-time migration: tag existing app-generated assets.
    # Version 2 also catches legacy "collage.jpg" uploads, so installs that ran v1 rerun it once.
    if real_run and state.get("tag_backfill_version", 1 if state.get("tag_backfill_done") else 0) < TAG_BACKFILL_VERSION:
        logger.info("Running one-time backfill: tagging app-generated assets...")
        try:
            _tag_existing_generated(args.config)
            state["tag_backfill_done"] = True
            state["tag_backfill_version"] = TAG_BACKFILL_VERSION
            save_state(state_file, state)
        except Exception as e:
            logger.warning(f"Tagging app-generated assets failed, will try again next run: {e}")

    # Get enabled users
    users = [u for u in config.get("users", []) if u.get("enabled", True)]
    logger.info(f"Users:   {len(users)}")

    if not users:
        logger.warning("No enabled users found in config")
        if real_run:
            mark_run_done(state, target_date, slot)
            save_state(state_file, state)
        return 0

    # Process each user for this window
    success_count = 0

    for user in users:
        try:
            result = process_user_window(
                user=user,
                config=config,
                state=state,
                target_date=target_date,
                slot=slot,
                test_mode=args.test,
                dry_run=args.dry_run,
                force=args.force,
                logger=logger,
            )
            if result["success"]:
                success_count += 1
        except Exception:
            logger.exception(f"  [{user.get('name')}] Unexpected error")

        # Save state after each user
        if real_run:
            save_state(state_file, state)

    if real_run:
        if success_count == len(users):
            mark_run_done(state, target_date, slot)
            save_state(state_file, state)
        else:
            # Left open: --catch-up runs it again, and users who got theirs are skipped
            logger.warning(f"Window {slot} did not reach every user, catch-up will retry it")

    logger.info("=" * 60)
    logger.info(f"Complete: {success_count}/{len(users)} users successful")
    logger.info("=" * 60)

    return 0 if success_count == len(users) else 1


if __name__ == "__main__":
    sys.exit(main())
