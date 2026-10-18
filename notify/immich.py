"""Immich API: memories, search, people, assets, thumbnails, albums, tags."""

import logging
import random
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

import requests

GENERATED_TAG_NAME = "memnotify-generated"

# Formats a camera never produces — in practice screenshots, stickers, downloaded graphics
SCREENSHOT_MIME_TYPES = {"image/png", "image/gif", "image/bmp", "image/webp", "image/svg+xml"}
SCREENSHOT_NAME_HINTS = ("screenshot", "screen_shot", "screen shot", "screenrecord", "screen_record", "screen recording")


def is_screenshot_like(asset: dict) -> bool:
    """Heuristic: screenshots / screen recordings / non-photo graphics (works on search results and memory assets)."""
    name = f"{asset.get('originalFileName', '')} {asset.get('originalPath', '')}".lower()
    if any(hint in name for hint in SCREENSHOT_NAME_HINTS):
        return True
    return asset.get("type") == "IMAGE" and (asset.get("originalMimeType") or "").lower() in SCREENSHOT_MIME_TYPES


@dataclass
class PickPolicy:
    """How to choose among candidate assets.

    - never picks app-generated assets
    - optionally skips screenshot-like assets
    - weights never-sent photos (unseen_weight) and favourites (favorite_weight)
      so the long tail of the library surfaces and favourites show up more often
    """

    seen_ids: set = field(default_factory=set)
    skip_screenshots: bool = True
    unseen_weight: float = 4.0
    favorite_weight: float = 3.0

    def allowed(self, asset: dict) -> bool:
        if is_generated_search_item(asset):
            return False
        if self.skip_screenshots and is_screenshot_like(asset):
            return False
        return True

    def weight(self, asset: dict) -> float:
        w = 1.0
        if asset.get("id") not in self.seen_ids:
            w *= self.unseen_weight
        if asset.get("isFavorite"):
            w *= self.favorite_weight
        return w

    def choose(self, assets: list) -> Optional[dict]:
        """One weighted draw."""
        if not assets:
            return None
        return random.choices(assets, weights=[self.weight(a) for a in assets], k=1)[0]

    def ordered(self, assets: list, limit: int = 5) -> list:
        """Up to `limit` distinct assets drawn by weight without replacement (for verify-and-re-roll loops)."""
        pool = list(assets)
        out = []
        while pool and len(out) < limit:
            pick = self.choose(pool)
            out.append(pick)
            pool.remove(pick)
        return out


DEFAULT_POLICY = PickPolicy()


# =============================================================================
# Memories API
# =============================================================================

def fetch_memories(immich_url: str, api_key: str, timeout: int = 10) -> list:
    """Fetch all memories from Immich API."""
    headers = {"Accept": "application/json", "x-api-key": api_key}
    response = requests.get(f"{immich_url}/api/memories", headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.json()


def filter_todays_memories(memories: list, target_date: date = None) -> list:
    """Filter memories for a specific date."""
    if target_date is None:
        target_date = date.today()
    target_str = target_date.isoformat()
    return [m for m in memories if m.get("showAt", "").startswith(target_str)]


def parse_memories(memories: list) -> dict:
    """Parse memories into a structured format."""
    result = {
        "total_assets": 0,
        "image_count": 0,
        "video_count": 0,
        "years": [],
        "by_year": defaultdict(lambda: {"images": 0, "videos": 0, "assets": []}),
        "first_asset_id": None,
    }

    for memory in memories:
        year = memory.get("data", {}).get("year")
        if not year:
            continue

        memory_id = memory.get("id")

        for asset in memory.get("assets", []):
            asset_id = asset.get("id")
            asset_type = asset.get("type", "IMAGE")

            if asset_id:
                result["by_year"][year]["assets"].append(asset)
                if memory_id:
                    result["by_year"][year]["memory_id"] = memory_id
                if result["first_asset_id"] is None:
                    result["first_asset_id"] = asset_id

                result["total_assets"] += 1
                if asset_type == "VIDEO":
                    result["video_count"] += 1
                    result["by_year"][year]["videos"] += 1
                else:
                    result["image_count"] += 1
                    result["by_year"][year]["images"] += 1

    result["years"] = sorted(result["by_year"].keys(), reverse=True)
    result["by_year"] = dict(result["by_year"])
    return result


# =============================================================================
# Context search and custom memories ("lanes")
# =============================================================================

def search_smart(immich_url: str, api_key: str, query: str, size: int = 100, timeout: int = 60) -> list:
    """Context (CLIP) search: photos matching a free-text query, best matches first."""
    headers = {"Accept": "application/json", "x-api-key": api_key}
    body = {"query": query, "size": size, "type": "IMAGE"}
    response = requests.post(f"{immich_url}/api/search/smart", headers=headers, json=body, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    assets = data.get("assets") if isinstance(data, dict) else None
    items = assets.get("items") if isinstance(assets, dict) else None
    return items if isinstance(items, list) else []


def _iso_utc(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def create_memory(
    immich_url: str,
    api_key: str,
    asset_ids: list,
    year: int,
    memory_at: datetime,
    show_at: datetime,
    hide_at: datetime,
    timeout: int = 30,
) -> str:
    """Create an Immich memory (the swipeable lane in the app) from the given assets.

    Immich only has `on_this_day` and `birthday` memory types, so the lane is titled
    "N years ago" in the app, based on `year`. Needs the memory.create permission.
    All datetimes are naive UTC. Returns the new memory's id.
    """
    headers = {"Accept": "application/json", "x-api-key": api_key}
    body = {
        "type": "on_this_day",
        "data": {"year": year},
        "memoryAt": _iso_utc(memory_at),
        "showAt": _iso_utc(show_at),
        "hideAt": _iso_utc(hide_at),
        "isSaved": False,
        "assetIds": list(asset_ids),
    }
    response = requests.post(f"{immich_url}/api/memories", headers=headers, json=body, timeout=timeout)
    response.raise_for_status()
    return response.json()["id"]


def fetch_memory(immich_url: str, api_key: str, memory_id: str, timeout: int = 10) -> Optional[dict]:
    """One memory, or None if it no longer exists (Immich answers 400 or 404 for a deleted id)."""
    headers = {"Accept": "application/json", "x-api-key": api_key}
    response = requests.get(f"{immich_url}/api/memories/{memory_id}", headers=headers, timeout=timeout)
    if response.status_code in (400, 404):
        return None
    response.raise_for_status()
    return response.json()


def delete_memory(immich_url: str, api_key: str, memory_id: str, timeout: int = 10) -> None:
    """Delete a memory. Needs the memory.delete permission."""
    headers = {"Accept": "application/json", "x-api-key": api_key}
    response = requests.delete(f"{immich_url}/api/memories/{memory_id}", headers=headers, timeout=timeout)
    response.raise_for_status()


MAX_THUMBNAIL_BYTES = 20 * 1024 * 1024  # 20 MB


def fetch_thumbnail(immich_url: str, api_key: str, asset_id: str, timeout: int = 30, size: str = "thumbnail") -> bytes:
    """Fetch thumbnail/preview image from Immich.

    Args:
        size: "thumbnail" (small), "preview" (medium), or "original" (full size)
    """
    headers = {"x-api-key": api_key}
    url = f"{immich_url}/api/assets/{asset_id}/thumbnail"
    response = requests.get(url, headers=headers, params={"size": size}, timeout=timeout, stream=True)
    response.raise_for_status()
    content_length = int(response.headers.get("content-length", 0))
    if content_length > MAX_THUMBNAIL_BYTES:
        response.close()
        raise ValueError(f"Thumbnail too large: {content_length} bytes")
    data = response.content
    if len(data) > MAX_THUMBNAIL_BYTES:
        raise ValueError(f"Thumbnail too large: {len(data)} bytes")
    return data


# =============================================================================
# People/Face Recognition API
# =============================================================================

def fetch_people(immich_url: str, api_key: str, timeout: int = 10) -> list:
    """Fetch all recognized people from Immich API (follows hasNextPage)."""
    headers = {"Accept": "application/json", "x-api-key": api_key}
    people = []
    page = 1
    while page <= MAX_SEARCH_PAGES:
        response = requests.get(
            f"{immich_url}/api/people", headers=headers, params={"page": page, "size": 500}, timeout=timeout
        )
        response.raise_for_status()
        data = response.json()
        # API returns {"people": [...], "total": N, "hasNextPage": bool} or just a list
        if not isinstance(data, dict) or "people" not in data:
            return data if isinstance(data, list) else []
        people.extend(data["people"])
        if not data.get("hasNextPage"):
            break
        page += 1
    return people


MAX_SEARCH_PAGES = 20  # 20 x 1000 assets per person is plenty; guards against runaway paging


def search_metadata_all(
    immich_url: str,
    api_key: str,
    payload: dict,
    timeout: int = 30,
    page_size: int = 1000,
    max_pages: int = MAX_SEARCH_PAGES,
) -> list:
    """Run a search/metadata query and follow nextPage until all items are collected.

    Immich caps a single page at 1000 items and sorts newest first, so without
    paging only the most recent photos are ever seen.
    """
    headers = {"Accept": "application/json", "x-api-key": api_key}
    all_items = []
    page = 1
    for _ in range(max_pages):
        body = {**payload, "size": page_size, "page": page}
        response = requests.post(f"{immich_url}/api/search/metadata", headers=headers, json=body, timeout=timeout)
        response.raise_for_status()
        data = response.json()
        assets = data.get("assets", [])
        if not isinstance(assets, dict):
            # Legacy flat list response — no paging available
            all_items.extend(assets)
            break
        items = assets.get("items", [])
        all_items.extend(items)
        next_page = assets.get("nextPage")
        if not next_page or not items:
            break
        try:
            page = int(next_page)
        except (TypeError, ValueError):
            break
    return all_items


def fetch_person_assets(
    immich_url: str,
    api_key: str,
    person_id: str,
    timeout: int = 30,
    size: int = 1000,
    taken_after: str = None,
    taken_before: str = None,
) -> list:
    """Fetch assets for a specific person (follows pagination).

    taken_after / taken_before (ISO 8601) narrow the search to a date window.
    """
    payload = {"personIds": [person_id]}
    if taken_after:
        payload["takenAfter"] = taken_after
    if taken_before:
        payload["takenBefore"] = taken_before
    return search_metadata_all(immich_url, api_key, payload, timeout=timeout, page_size=size)


def count_person_assets(immich_url: str, api_key: str, person_id: str, timeout: int = 10) -> int:
    """Count a person's assets.

    Uses POST /api/search/statistics (cheap, exact). Older Immich versions
    without that endpoint fall back to the search 'total' field, which on
    those versions still holds the full count.
    """
    headers = {"Accept": "application/json", "x-api-key": api_key}
    response = requests.post(
        f"{immich_url}/api/search/statistics",
        headers=headers,
        json={"personIds": [person_id]},
        timeout=timeout,
    )
    if response.status_code == 200:
        total = response.json().get("total")
        if isinstance(total, int):
            return total
    if response.status_code not in (404, 405):
        response.raise_for_status()

    response = requests.post(
        f"{immich_url}/api/search/metadata",
        headers=headers,
        json={"personIds": [person_id], "size": 1},
        timeout=timeout,
    )
    response.raise_for_status()
    assets_data = response.json().get("assets", {})
    if isinstance(assets_data, dict):
        return int(assets_data.get("total") or len(assets_data.get("items", [])))
    return len(assets_data)


def get_top_persons(immich_url: str, api_key: str, limit: int = 5, logger=None, people: list = None) -> list:
    """
    Get top N persons by photo count, filtered to named, non-hidden people.
    Returns list of dicts with 'id', 'name', and 'asset_count'.
    """
    if people is None:
        people = fetch_people(immich_url, api_key)

    named_people = [p for p in people if p.get("name") and not p.get("isHidden")]

    if logger:
        logger.debug(f"Found {len(named_people)} named people, counting assets...")

    person_counts = []
    for person in named_people:
        person_id = person["id"]
        person_name = person["name"]
        try:
            count = count_person_assets(immich_url, api_key, person_id)
        except Exception as e:
            if logger:
                logger.warning(f"Could not count assets for {person_name}: {e}")
            count = 0
        person_counts.append({"id": person_id, "name": person_name, "asset_count": count})

    # Sort by asset count descending
    person_counts.sort(key=lambda x: x["asset_count"], reverse=True)

    top = person_counts[:limit]

    if logger:
        logger.debug(f"Top {limit} named persons: {[(p['name'], p['asset_count']) for p in top]}")

    return top


def get_random_person_photo(
    immich_url: str,
    api_key: str,
    top_persons: list,
    exclude_days: int = 30,
    exclude_asset_ids: set = None,
    logger=None,
    policy: PickPolicy = None,
) -> Optional[dict]:
    """
    Get a random photo from one of the top persons, excluding recent photos.
    Returns dict with 'asset', 'person_name', 'person_id' or None if no valid photos.
    """
    if not top_persons:
        return None

    if exclude_asset_ids is None:
        exclude_asset_ids = set()
    policy = policy or DEFAULT_POLICY

    cutoff_date = datetime.now() - timedelta(days=exclude_days)

    # Shuffle persons to add randomness in which person we try first
    shuffled_persons = random.sample(top_persons, len(top_persons))

    for person in shuffled_persons:
        person_id = person["id"]
        person_name = person["name"]

        try:
            assets = fetch_person_assets(immich_url, api_key, person_id)

            # Filter out recent photos, already-used, and app-generated assets.
            # The generated check here uses the filename prefix present in the
            # search result, so it costs no extra API calls.
            valid_assets = []
            for asset in assets:
                asset_id = asset.get("id")
                if asset_id in exclude_asset_ids:
                    continue

                # Check date
                created_at = asset.get("fileCreatedAt") or asset.get("createdAt")
                if created_at:
                    try:
                        asset_date = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                        if asset_date.replace(tzinfo=None) > cutoff_date:
                            continue  # Too recent
                    except (ValueError, TypeError):
                        pass

                if not policy.allowed(asset):
                    continue

                valid_assets.append(asset)

            # Weighted pick (unseen / favourites first); confirm the tag on the
            # chosen asset only (one call), re-rolling if it is app-generated.
            for chosen in policy.ordered(valid_assets, 5):
                try:
                    if is_generated_asset(fetch_asset_details(immich_url, api_key, chosen.get("id"))):
                        continue
                except Exception:
                    pass  # Details unavailable — trust the filename check
                if logger:
                    logger.debug(f"Selected random photo of {person_name}")
                return {
                    "asset": chosen,
                    "person_name": person_name,
                    "person_id": person_id,
                }
        except Exception as e:
            if logger:
                logger.warning(f"Could not fetch assets for {person_name}: {e}")
            continue

    return None


def get_asset_people(immich_url: str, api_key: str, asset_id: str, timeout: int = 10) -> list:
    """Get people recognized in a specific asset.

    Returns list of face dicts with normalized (0-1) bounding box coordinates.
    Uses the cached asset-details fetch (same endpoint) to avoid repeated calls.
    """
    asset_data = fetch_asset_details(immich_url, api_key, asset_id, timeout=timeout)
    people = asset_data.get("people", [])

    # Extract face bounding boxes and normalize to 0-1 range
    faces = []
    for person in people:
        for face in person.get("faces", []):
            img_w = face.get("imageWidth", 1)
            img_h = face.get("imageHeight", 1)
            if img_w and img_h:
                faces.append({
                    "id": person.get("id", ""),
                    "name": person.get("name", ""),
                    "boundingBoxX1": face.get("boundingBoxX1", 0) / img_w,
                    "boundingBoxY1": face.get("boundingBoxY1", 0) / img_h,
                    "boundingBoxX2": face.get("boundingBoxX2", 0) / img_w,
                    "boundingBoxY2": face.get("boundingBoxY2", 0) / img_h,
                })
    return faces


# Asset details cache (per-session, capped at 500 entries)
_CACHE_MAX = 500
_asset_details_cache = {}


def fetch_asset_details(immich_url: str, api_key: str, asset_id: str, timeout: int = 10) -> dict:
    """
    Fetch full asset details including exifInfo, albums, and people.
    Results are cached for the session to avoid repeated API calls.
    """
    cache_key = f"{immich_url}:{api_key[:8]}:{asset_id}"
    if cache_key in _asset_details_cache:
        return _asset_details_cache[cache_key]

    headers = {"Accept": "application/json", "x-api-key": api_key}
    response = requests.get(f"{immich_url}/api/assets/{asset_id}", headers=headers, timeout=timeout)
    response.raise_for_status()
    asset_data = response.json()

    if len(_asset_details_cache) >= _CACHE_MAX:
        _asset_details_cache.clear()
    _asset_details_cache[cache_key] = asset_data
    return asset_data


def select_asset_with_face_preference(
    assets: list,
    top_person_ids: set,
    immich_url: str,
    api_key: str,
    exclude_asset_ids: set = None,
    logger=None,
    prefer_groups: bool = False,
    min_group_size: int = 2,
    policy: PickPolicy = None,
) -> Optional[dict]:
    """
    Select an asset preferring those with recognized faces from top persons.

    When prefer_groups is False (default):
    Priority: 1) Has top person face, 2) Has any named face, 3) Random

    When prefer_groups is True:
    Priority:
      1) Group photos with multiple top persons (>= min_group_size)
      2) Group photos with multiple named faces (>= min_group_size)
      3) Single top person
      4) Single named face
      5) Random

    Returns the selected asset or None.
    """
    if not assets:
        return None

    if exclude_asset_ids is None:
        exclude_asset_ids = set()
    policy = policy or DEFAULT_POLICY

    # Filter out already-used, generated and (optionally) screenshot-like assets
    available = [a for a in assets if a.get("id") not in exclude_asset_ids and policy.allowed(a)]
    if not available:
        return None

    # Categorize assets with face counts
    group_top_persons = []      # Multiple top persons
    group_named = []            # Multiple named faces
    single_top_person = []      # One top person
    single_named = []           # One named face
    without_face = []           # No faces

    for asset in available:
        asset_id = asset.get("id")
        if not asset_id:
            continue

        try:
            asset_details = fetch_asset_details(immich_url, api_key, asset_id)
            if is_generated_asset(asset_details):
                continue
            people = get_asset_people(immich_url, api_key, asset_id)
            # Deduplicate by person ID (a person may have multiple faces detected)
            seen_ids = set()
            named_people = []
            for p in people:
                pid = p.get("id")
                if p.get("name") and pid not in seen_ids:
                    seen_ids.add(pid)
                    named_people.append(p)
            top_people = [p for p in named_people if p.get("id") in top_person_ids]

            top_count = len(top_people)
            named_count = len(named_people)

            if top_count >= min_group_size:
                group_top_persons.append(asset)
            elif named_count >= min_group_size:
                group_named.append(asset)
            elif top_count > 0:
                single_top_person.append(asset)
            elif named_count > 0:
                single_named.append(asset)
            else:
                without_face.append(asset)
        except Exception as e:
            if logger:
                logger.debug(f"Could not check faces for asset {asset_id}: {e}")
            without_face.append(asset)

    # Weighted choice across buckets: better buckets are favoured but never
    # monopolise. Strict priority meant the same 2-3 group shots were sent on
    # every occurrence while face-less photos were never shown at all.
    if prefer_groups:
        buckets = [
            ("group photo with multiple top persons", group_top_persons, 8),
            ("group photo with multiple named faces", group_named, 5),
            ("single top person", single_top_person, 4),
            ("single named face", single_named, 2),
            ("no recognised face", without_face, 1),
        ]
    else:
        buckets = [
            ("top person face", group_top_persons + single_top_person, 6),
            ("named face", group_named + single_named, 3),
            ("no recognised face", without_face, 1),
        ]
    chosen, label = _weighted_bucket_choice(buckets, policy.choose)
    if chosen is None:
        chosen, label = policy.choose(available), "random asset"
    if logger:
        logger.debug(f"Selected asset ({label})")
    return chosen


def _weighted_bucket_choice(buckets: list, chooser=random.choice) -> tuple:
    """buckets: [(label, assets, weight)] → (asset, label): pick a non-empty bucket by weight, then an asset via chooser."""
    non_empty = [(label, assets, weight) for label, assets, weight in buckets if assets]
    if not non_empty:
        return None, None
    label, assets, _ = random.choices(non_empty, weights=[w for _, _, w in non_empty], k=1)[0]
    return chooser(assets), label


# =============================================================================
# Album Management
# =============================================================================

def get_or_create_album(immich_url: str, api_key: str, album_name: str, logger: logging.Logger) -> Optional[str]:
    """Get or create an album with the given name."""
    try:
        headers = {"Accept": "application/json", "x-api-key": api_key}

        # List existing albums
        response = requests.get(f"{immich_url}/api/albums", headers=headers, timeout=30)
        if response.status_code == 200:
            albums = response.json()
            for album in albums:
                if album.get("albumName") == album_name:
                    return album.get("id")

        # Create new album
        response = requests.post(
            f"{immich_url}/api/albums",
            headers=headers,
            json={"albumName": album_name, "description": "Weekly highlights collage"},
            timeout=30,
        )
        if response.status_code in (200, 201):
            return response.json().get("id")
        else:
            logger.warning(f"Failed to create album '{album_name}': {response.status_code}")
            return None

    except Exception as e:
        logger.warning(f"Error with album handling: {e}")
        return None


def get_album_assets(
    immich_url: str, api_key: str, album_name: str, logger: logging.Logger = None
) -> Optional[dict]:
    """Fetch all assets from a named album. Returns dict with album_id, album_name, assets or None."""
    headers = {"Accept": "application/json", "x-api-key": api_key}
    try:
        response = requests.get(f"{immich_url}/api/albums", headers=headers, timeout=30)
        response.raise_for_status()
        albums = response.json()
        album_id = None
        for album in albums:
            if album.get("albumName") == album_name:
                album_id = album.get("id")
                break
        if not album_id:
            if logger:
                logger.debug(f"Album '{album_name}' not found")
            return None

        assets = _fetch_album_assets_by_search(immich_url, api_key, album_id)
        return {
            "album_id": album_id,
            "album_name": album_name,
            "assets": assets,
        }
    except Exception as e:
        if logger:
            logger.warning(f"Failed to fetch album '{album_name}': {e}")
        return None


def _fetch_album_assets_by_search(
    immich_url: str, api_key: str, album_id: str, timeout: int = 30
) -> list:
    """Fetch album assets via search/metadata (works with Immich v2 and v3)."""
    return search_metadata_all(immich_url, api_key, {"albumIds": [album_id]}, timeout=timeout)


def fetch_asset_albums(immich_url: str, api_key: str, asset_id: str, timeout: int = 10) -> list:
    """Fetch the albums containing an asset.

    Immich v3 dropped the 'albums' field from asset details, so album membership
    must be queried separately via GET /api/albums?assetId=...
    """
    headers = {"Accept": "application/json", "x-api-key": api_key}
    response = requests.get(
        f"{immich_url}/api/albums",
        headers=headers,
        params={"assetId": asset_id},
        timeout=timeout,
    )
    response.raise_for_status()
    data = response.json()
    return data if isinstance(data, list) else []


def upload_collage_to_album(
    immich_url: str,
    api_key: str,
    collage_data: bytes,
    album_id: str,
    logger: logging.Logger,
) -> Optional[str]:
    """Upload collage image to Immich and add to album."""
    try:
        headers = {"x-api-key": api_key}
        # The collage has no EXIF timezone, so Immich files it on the timeline by the
        # UTC calendar date. Stamp it with the local wall-clock time (labelled "Z") so
        # an evening upload doesn't land on tomorrow's date.
        now_iso = datetime.now().strftime("%Y-%m-%dT%H:%M:%S.000Z")

        collage_filename = f"memnotify-collage-{int(time.time())}.jpg"
        files = {"assetData": (collage_filename, collage_data, "image/jpeg")}
        data = {
            "fileCreatedAt": now_iso,
            "fileModifiedAt": now_iso,
        }

        response = requests.post(
            f"{immich_url}/api/assets",
            headers=headers,
            files=files,
            data=data,
            timeout=60,
        )

        if response.status_code not in (200, 201):
            logger.warning(f"Failed to upload collage: {response.status_code}")
            return None

        asset_id = response.json().get("id")
        if not asset_id:
            return None

        # Add to album (POST for v3, fallback to PUT for v2)
        add_headers = {"Accept": "application/json", "x-api-key": api_key, "Content-Type": "application/json"}
        add_url = f"{immich_url}/api/albums/{album_id}/assets"
        add_body = {"ids": [asset_id]}
        response = requests.post(add_url, headers=add_headers, json=add_body, timeout=30)
        if response.status_code in (404, 405):
            response = requests.put(add_url, headers=add_headers, json=add_body, timeout=30)

        if response.status_code == 200:
            logger.info(f"Collage added to album, asset ID: {asset_id}")
        else:
            logger.warning(f"Failed to add collage to album: {response.status_code} (asset still uploaded)")

        tag_asset_as_generated(immich_url, api_key, asset_id, logger)
        return asset_id

    except Exception as e:
        logger.error(f"Error uploading collage: {e}")
        return None


def _get_or_create_tag(immich_url: str, api_key: str) -> Optional[str]:
    """Get or create the memnotify-generated tag. Returns tag ID."""
    headers = {"Accept": "application/json", "x-api-key": api_key, "Content-Type": "application/json"}
    resp = requests.get(f"{immich_url}/api/tags", headers=headers, timeout=10)
    if resp.status_code == 200:
        for tag in resp.json():
            if tag.get("name") == GENERATED_TAG_NAME:
                return tag["id"]
    resp = requests.post(f"{immich_url}/api/tags", headers=headers, json={"name": GENERATED_TAG_NAME}, timeout=10)
    if resp.status_code in (200, 201):
        return resp.json().get("id")
    return None


def tag_asset_as_generated(immich_url: str, api_key: str, asset_id: str, logger: logging.Logger):
    """Tag an asset as generated by the app."""
    try:
        tag_id = _get_or_create_tag(immich_url, api_key)
        if not tag_id:
            return
        headers = {"Accept": "application/json", "x-api-key": api_key, "Content-Type": "application/json"}
        requests.put(f"{immich_url}/api/tags/{tag_id}/assets", headers=headers, json={"ids": [asset_id]}, timeout=10)
    except Exception as e:
        logger.debug(f"Could not tag asset {asset_id}: {e}")


GENERATED_FILENAME_PREFIX = "memnotify-collage"



def is_generated_search_item(asset: dict) -> bool:
    """Cheap check usable on search results (no tags there): filename prefix or legacy device id."""
    return (
        str(asset.get("originalFileName", "")).startswith(GENERATED_FILENAME_PREFIX)
        or asset.get("deviceId") == "memnotify"
        or str(asset.get("deviceAssetId", "")).startswith(GENERATED_FILENAME_PREFIX)
    )


def is_generated_asset(asset: dict) -> bool:
    """Check if an asset was generated by the app (tag, or filename prefix as fallback)."""
    for tag in asset.get("tags", []):
        if tag.get("name") == GENERATED_TAG_NAME:
            return True
    return is_generated_search_item(asset)
