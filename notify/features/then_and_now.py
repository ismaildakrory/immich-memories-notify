"""Then & Now feature: find candidates, compose images, prepare notifications."""

import calendar
import logging
import random
from collections import defaultdict
from datetime import datetime
from io import BytesIO
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from ..immich import (
    fetch_asset_details,
    fetch_person_assets,
    fetch_thumbnail,
    get_asset_people,
    get_or_create_album,
    upload_collage_to_album,
)
from ..utils import fix_plurals
from .collage import cover_crop_image


def find_then_and_now_candidate(
    immich_url: str,
    api_key: str,
    top_persons: list,
    target_date,
    min_gap: int = 3,
    year_range: int = 5,
    logger=None,
    used_person_ids: list = None,
    used_pairs: list = None,
    policy=None,
) -> Optional[dict]:
    """
    Search top persons for the same person appearing in the same calendar month
    across multiple years with at least min_gap years between them.
    Only considers years within year_range of current year.
    Prefers persons not recently used (freshness), then largest year gap.
    Returns the best candidate or None.
    """
    target_month = target_date.month
    target_year = target_date.year
    min_year = target_year - year_range
    # "Recently used" = the last few people, not the whole history: with the full
    # history every top person is soon "used" and the largest-gap person wins forever.
    recent_window = max(1, len(top_persons) // 2)
    used = set((used_person_ids or [])[-recent_window:])
    used_pair_set = set(used_pairs or [])

    candidates = []

    for person in top_persons:
        person_id = person.get("id")
        pname = person.get("name", "").strip()
        if not person_id or not pname:
            continue

        # Query each past year's target month separately. A single unfiltered
        # request only returns the newest ~1000 assets, which for a top person
        # rarely spans enough years to satisfy min_gap.
        assets = []
        fetch_failed = False
        for year in range(min_year, target_year):
            last_day = calendar.monthrange(year, target_month)[1]
            try:
                assets.extend(fetch_person_assets(
                    immich_url, api_key, person_id,
                    taken_after=f"{year}-{target_month:02d}-01T00:00:00.000Z",
                    taken_before=f"{year}-{target_month:02d}-{last_day:02d}T23:59:59.999Z",
                ))
            except Exception as e:
                fetch_failed = True
                if logger:
                    logger.debug(f"  Then & Now: could not fetch {year} assets for {pname}: {e}")
        if fetch_failed and not assets:
            continue

        # Group IMAGE assets by year
        year_assets: dict[int, list] = defaultdict(list)
        for asset in assets:
            if asset.get("type") == "VIDEO":
                continue
            asset_id = asset.get("id")
            if not asset_id or (policy and not policy.allowed(asset)):
                continue
            raw_date = asset.get("localDateTime") or asset.get("fileCreatedAt") or asset.get("createdAt")
            if not raw_date:
                continue
            try:
                dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                if dt.month != target_month:
                    continue
                year = dt.year
                if year >= target_year or year < min_year:
                    continue
                year_assets[year].append(asset_id)
            except (ValueError, TypeError):
                continue

        if len(year_assets) < 2:
            continue

        years = sorted(year_assets.keys())
        now_year = max(years)
        # Any earlier year at least min_gap back qualifies as "then"; pick one at
        # random so the same person doesn't always get the same two years.
        then_choices = [y for y in years if now_year - y >= min_gap]
        if not then_choices:
            continue
        then_year = random.choice(then_choices)
        gap = now_year - then_year

        # Try random combos, skip already-used pairs
        then_options = year_assets[then_year][:]
        now_options = year_assets[now_year][:]
        random.shuffle(then_options)
        random.shuffle(now_options)

        picked = False
        for t_id in then_options:
            for n_id in now_options:
                pair_key = f"{t_id}:{n_id}"
                if pair_key in used_pair_set:
                    continue
                then_asset_id = t_id
                now_asset_id = n_id
                picked = True
                break
            if picked:
                break

        if not picked:
            # All combos used — pick random anyway (better than skipping)
            then_asset_id = random.choice(then_options)
            now_asset_id = random.choice(now_options)
            pair_key = f"{then_asset_id}:{now_asset_id}"

        try:
            # Probe both assets (also warms the details cache used by get_asset_people)
            fetch_asset_details(immich_url, api_key, then_asset_id)
            fetch_asset_details(immich_url, api_key, now_asset_id)
        except Exception as e:
            if logger:
                logger.debug(f"  Then & Now: could not fetch details for {pname}: {e}")
            continue

        then_faces = [f for f in get_asset_people(immich_url, api_key, then_asset_id) if f.get("name") == pname]
        now_faces = [f for f in get_asset_people(immich_url, api_key, now_asset_id) if f.get("name") == pname]

        candidates.append({
            "person_name": pname,
            "person_id": person_id,
            "then_year": then_year,
            "now_year": now_year,
            "gap": gap,
            "then_asset_id": then_asset_id,
            "now_asset_id": now_asset_id,
            "then_faces": then_faces,
            "now_faces": now_faces,
            "pair_key": pair_key,
        })

    if not candidates:
        if logger:
            logger.info(
                f"  No Then & Now candidate found (need same person in month {target_month} "
                f"across {min_gap}+ years, within {year_range} years)"
            )
        return None

    # Prefer people not used in the last few rounds; among those, weight by gap
    # so big time jumps are favoured without always winning.
    fresh = [c for c in candidates if c["person_id"] not in used] or candidates
    best = random.choices(fresh, weights=[max(1, c["gap"]) for c in fresh], k=1)[0]

    if logger:
        logger.info(f"  Then & Now candidate: {best['person_name']} ({best['then_year']} → {best['now_year']}, {best['gap']} years)")

    return best


def _load_font(size: int = 36):
    """Load a TrueType font at the given size, falling back to Pillow's default."""
    font_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for path in font_paths:
        try:
            return ImageFont.truetype(path, size)
        except (OSError, IOError):
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def create_then_and_now_image(
    then_bytes: bytes,
    now_bytes: bytes,
    then_faces: list,
    now_faces: list,
    then_year: int,
    now_year: int,
    width: int = 1080,
    height: int = 540,
    logger=None,
) -> Optional[bytes]:
    """
    Compose a side-by-side Then & Now image from two photo thumbnails.
    Left panel = then (oldest year), right panel = now (most recent year).
    Face bounding boxes are used to center the crop on the person.
    """
    try:
        panel_w = width // 2

        then_img = Image.open(BytesIO(then_bytes)).convert("RGB")
        now_img = Image.open(BytesIO(now_bytes)).convert("RGB")

        then_panel = cover_crop_image(then_img, panel_w, height, faces=then_faces)
        now_panel = cover_crop_image(now_img, panel_w, height, faces=now_faces)

        canvas = Image.new("RGB", (width, height), (0, 0, 0))
        canvas.paste(then_panel, (0, 0))
        canvas.paste(now_panel, (panel_w, 0))

        draw = ImageDraw.Draw(canvas, "RGBA")

        # White divider line at center
        draw.line([(panel_w - 2, 0), (panel_w - 2, height)], fill=(255, 255, 255, 220), width=4)

        # Year labels — semi-transparent pill at bottom of each panel
        font = _load_font(40)
        padding = 10

        for label, x_origin in [(str(then_year), 0), (str(now_year), panel_w)]:
            bbox = draw.textbbox((0, 0), label, font=font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            lx = x_origin + 20
            ly = height - th - 20 - padding * 2
            draw.rectangle(
                [lx - padding, ly - padding, lx + tw + padding, ly + th + padding],
                fill=(0, 0, 0, 160),
            )
            draw.text((lx, ly), label, font=font, fill=(255, 255, 255, 255))

        buf = BytesIO()
        canvas.save(buf, format="JPEG", quality=90)
        buf.seek(0)
        return buf.getvalue()

    except Exception as e:
        if logger:
            logger.error(f"Error creating Then & Now image: {e}")
        return None


def prepare_then_and_now_notification(
    candidate: dict,
    immich_url: str,
    api_key: str,
    messages: list,
    test_mode: bool,
    logger=None,
    title_templates: list = None,
    upload: bool = True,
) -> Optional[dict]:
    """
    Fetch preview thumbnails, compose a high-res split image, upload it to the
    'Then & Now' album in Immich, and return a notification dict that deep-links
    directly to the uploaded composite.
    """
    try:
        then_bytes = fetch_thumbnail(immich_url, api_key, candidate["then_asset_id"], size="preview")
        now_bytes = fetch_thumbnail(immich_url, api_key, candidate["now_asset_id"], size="preview")
    except Exception as e:
        if logger:
            logger.warning(f"  Could not fetch Then & Now thumbnails: {e}")
        return None

    composite = create_then_and_now_image(
        then_bytes=then_bytes,
        now_bytes=now_bytes,
        then_faces=candidate["then_faces"],
        now_faces=candidate["now_faces"],
        then_year=candidate["then_year"],
        now_year=candidate["now_year"],
        width=1920,
        height=960,
        logger=logger,
    )
    if not composite:
        return None

    person_name = candidate["person_name"]
    gap = candidate["gap"]
    then_year = candidate["then_year"]
    now_year = candidate["now_year"]

    if messages:
        template = random.choice(messages)
        try:
            message = template.format(person_name=person_name, then_year=then_year, now_year=now_year, gap=gap)
        except (KeyError, ValueError, IndexError):
            message = f"{gap} years between these moments with {person_name}"
    else:
        message = f"{gap} years between these moments with {person_name}"

    if title_templates:
        title_template = random.choice(title_templates)
        try:
            title = title_template.format(person_name=person_name, then_year=then_year, now_year=now_year, gap=gap)
        except (KeyError, ValueError, IndexError):
            title = f"Then & Now — {person_name}"
    else:
        title = f"Then & Now — {person_name}"
    title, message = fix_plurals(title), fix_plurals(message)
    if test_mode:
        title = "[TEST] " + title

    # Upload composite to "Then & Now" album; click_url left unset so
    # send_single_notification builds the deep link automatically.
    # Skipped in test/dry-run so test clicks don't fill the library.
    uploaded_asset_id = None
    if upload:
        if logger:
            logger.info("  Uploading Then & Now composite to Immich…")
        try:
            album_id = get_or_create_album(immich_url, api_key, "Then & Now", logger or logging.getLogger())
            if album_id:
                uploaded_asset_id = upload_collage_to_album(immich_url, api_key, composite, album_id, logger or logging.getLogger())
        except Exception as e:
            if logger:
                logger.warning(f"  Could not upload Then & Now composite: {e}")
    elif logger:
        logger.info("  Test/dry-run: Then & Now composite not uploaded to Immich")

    return {
        "title": title,
        "message": message,
        "has_content": True,
        "asset_id": uploaded_asset_id,
        "is_then_and_now": True,
        "is_video": False,
        "person_id": candidate.get("person_id", ""),
        "tan_pair_key": candidate.get("pair_key", ""),
        "composite_image": composite,  # fallback thumbnail while Immich processes the upload
    }
