"""Memory, person, album and birthday notifications against a fake Immich, and the Apprise backend."""

from datetime import date

import pytest

import notify.apprise_backend as apprise_backend
from notify.features.albums import prepare_album_notification
from notify.features.birthday import find_birthday_people, prepare_birthday_notification
from notify.features.memories import prepare_memory_notification
from notify.features.persons import prepare_person_notification
from notify.immich import GENERATED_TAG_NAME, _asset_details_cache, select_asset_with_face_preference

from .conftest import FakeResponse

URL, KEY = "http://immich", "key"
TODAY = date(2026, 5, 5)
SETTINGS = {"include_location": True, "include_album": True, "video_emoji": True}


def _asset(asset_id, **kw):
    return {"id": asset_id, "type": "IMAGE", "originalFileName": f"{asset_id}.jpg",
            "localDateTime": "2020-05-05T10:00:00.000Z", "fileCreatedAt": "2020-05-05T10:00:00.000Z", **kw}


@pytest.fixture
def immich(fake_requests, monkeypatch):
    """immich(assets, generated=ids): serves them from search and details, in the album 'Family'."""
    monkeypatch.setattr("random.random", lambda: 0.0)  # always append location / album

    def _serve(assets, generated=()):
        _asset_details_cache.clear()
        fake_requests.route("POST", "/api/search/metadata", lambda body: FakeResponse({"assets": {"items": assets}}))
        fake_requests.route("GET", "/api/albums", lambda body, params: FakeResponse([{"id": "al", "albumName": "Family"}]))
        for a in assets:
            tags = [{"name": GENERATED_TAG_NAME}] if a["id"] in generated else []
            details = {**a, "tags": tags, "people": [], "exifInfo": {"city": "Cairo", "country": "Egypt"}}
            fake_requests.route("GET", f"/api/assets/{a['id']}", lambda body, params, details=details: FakeResponse(details))
        return fake_requests

    return _serve


def _parsed(assets, year=2020):
    return {"years": [year], "by_year": {year: {"assets": assets, "memory_id": "mem"}}}


def _memory(assets, logger, messages=("Back to {year}",), **kw):
    return prepare_memory_notification(_parsed(assets), 1, kw.pop("sent", set()), set(), URL, KEY, list(messages), False, logger,
                                       SETTINGS, target_date=TODAY, title_templates=["{years_ago} years ago"], **kw)


def test_memory_notification_text_and_link(immich, logger):
    immich([_asset("a")])
    n = _memory([_asset("a")], logger)
    assert n["title"] == "6 years ago"
    assert n["message"] == "Back to 2020 📍 Cairo, Egypt\n📁 Family"
    assert (n["asset_id"], n["app_click_url"]) == ("a", "immich://memory?id=mem")


def test_memory_never_sends_a_photo_tagged_as_generated(immich, logger):
    assets = [_asset("collage"), _asset("photo")]
    immich(assets, generated={"collage"})
    assert {_memory(assets, logger)["asset_id"] for _ in range(20)} == {"photo"}
    assert _memory(assets[:1], logger) is None
    assert select_asset_with_face_preference(assets[:1], set(), URL, KEY) is None


def test_memory_skips_photos_already_sent(immich, logger):
    immich([_asset("a")])
    assert _memory([_asset("a")], logger, sent={"a"}) is None


def _person(logger, messages=("With {person_name}",), sent=()):
    return prepare_person_notification([{"id": "p", "name": "Mona"}], set(sent), URL, KEY, 30, list(messages), False, logger,
                                       SETTINGS, video_person_messages=["Clip of {person_name}"], title_templates=["{person_name}!"])


def test_person_notification(immich, logger):
    immich([_asset("a")])
    n = _person(logger)
    assert (n["title"], n["asset_id"], n["is_person_photo"]) == ("Mona!", "a", True)
    assert n["message"].startswith("With Mona")
    assert _person(logger, sent={"a"}) is None
    immich([_asset("v", type="VIDEO")])
    n = _person(logger)
    assert n["title"] == "\U0001F3AC Mona!" and n["message"].startswith("Clip of Mona") and n["is_video"]


def test_person_notification_without_usable_photos(immich, logger):
    immich([_asset("a")], generated={"a"})
    assert _person(logger) is None
    immich([_asset("new", fileCreatedAt="2999-01-01T00:00:00.000Z")])  # inside exclude_recent_days
    assert _person(logger) is None


def _album(logger, messages=("From {album_name}",), names=("Family",)):
    return prepare_album_notification(list(names), set(), URL, KEY, list(messages), False, logger, SETTINGS,
                                      title_templates=["{album_name}"], target_date=TODAY)


def test_album_prefers_on_this_day_and_searches_by_album_ids(immich, logger):
    router = immich([_asset("other", localDateTime="2020-01-01T10:00:00.000Z"), _asset("today")])
    assert {_album(logger)["asset_id"] for _ in range(20)} == {"today"}
    bodies = [body for method, url, body, _ in router.calls if url.endswith("/search/metadata")]
    assert all(body["albumIds"] == ["al"] for body in bodies)  # `albumId` is ignored by Immich v3+


def test_album_falls_back_to_any_day_and_skips_generated(immich, logger):
    immich([_asset("x", localDateTime="2020-01-01T10:00:00.000Z"), _asset("c", localDateTime="2020-01-01T10:00:00.000Z")],
           generated={"c"})
    n = _album(logger)
    assert (n["asset_id"], n["title"], n["is_album_photo"]) == ("x", "Family", True)
    assert _album(logger, names=["Missing"]) is None


def test_birthday(immich, logger):
    immich([_asset("a")])
    people = [{"id": "p", "name": "Mona", "birthDate": "1990-05-05"}, {"id": "q", "name": "Omar", "birthDate": "1990-05-06"},
              {"id": "r", "name": "", "birthDate": "1990-05-05"}, {"id": "s", "name": "Bad", "birthDate": "soon"}]
    found = find_birthday_people(URL, KEY, TODAY, logger, people=people)
    assert [p["name"] for p in found] == ["Mona"]
    n = prepare_birthday_notification(found[0], URL, KEY, ["Happy day {person_name}"], False, logger)
    assert (n["message"], n["asset_id"], n["is_birthday"]) == ("Happy day Mona", "a", True)


@pytest.mark.parametrize("bad", ["Hi {nobody}", "Hi {", "Hi {0}", "Hi {year.x} {person_name.x} {album_name.x}"])
def test_a_broken_template_falls_back_instead_of_crashing(immich, logger, bad):
    immich([_asset("a")])
    assert _memory([_asset("a")], logger, [bad])["message"].startswith("You have memories from 2020!")
    assert _person(logger, [bad])["message"].startswith("A lovely moment with Mona...")
    assert _album(logger, [bad])["message"].startswith("A random moment from Family")
    person = {"id": "p", "name": "Mona"}
    assert prepare_birthday_notification(person, URL, KEY, [bad], False, logger)["message"].startswith("Happy Birthday, Mona!")


@pytest.fixture
def apprise_targets(monkeypatch):
    """Fake Apprise: apprise_targets[url] is the list of notify() results, calls are counted per URL."""
    results, calls = {}, []

    class Fake:
        def add(self, url):
            self.url = url
            return url in results

        def notify(self, **kw):
            calls.append((self.url, kw["body"]))
            return results[self.url].pop(0)

    monkeypatch.setattr(apprise_backend.apprise, "Apprise", Fake)
    monkeypatch.setattr("time.sleep", lambda s: None)
    return results, calls


def _apprise(logger, urls):
    config = {"immich": {"url": URL, "external_url": "photos.example.com"},
              "settings": {"retry": {"max_attempts": 3, "delay_seconds": 0}}}
    return apprise_backend.send_single_notification(
        {"name": "A", "apprise_url": urls, "immich_api_key": KEY}, {"title": "T", "message": "M", "asset_id": None}, config, logger)


def test_apprise_retries_a_failed_delivery(apprise_targets, logger):
    results, calls = apprise_targets
    results["one://"] = [False, True]
    assert _apprise(logger, "one://") is True
    assert calls == [("one://", "M\n\nhttps://photos.example.com/")] * 2
    results["one://"] = [False, False, False]
    assert _apprise(logger, "one://") is False


def test_apprise_retries_only_the_target_that_failed(apprise_targets, logger):
    results, calls = apprise_targets
    results.update({"ok://": [True], "bad://": [False, False, False]})
    assert _apprise(logger, "ok:// bad://") is True
    assert [url for url, _ in calls] == ["ok://", "bad://", "bad://", "bad://"]


def test_apprise_without_a_valid_url(apprise_targets, logger):
    assert _apprise(logger, "") is False
    assert _apprise(logger, "nonsense") is False
