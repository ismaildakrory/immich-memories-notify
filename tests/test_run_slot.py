"""run_slot / run_catch_up: retries, isolation between users, locking and what gets saved."""

from argparse import Namespace
from datetime import date, datetime

import pytest

import notify.__main__ as engine
from notify import config as cfg

TODAY = date(2026, 5, 5)
WINDOWS = [{"start": "08:00", "end": "10:00", "events": ["memory"]}]
CONFIG = {"users": [{"name": "A"}, {"name": "B"}]}


def _args(**kw):
    return Namespace(**{"test": False, "dry_run": False, "force": False, "config": "c.yaml", **kw})


@pytest.fixture
def run(tmp_path, monkeypatch, logger):
    """run(outcomes, **args) → (exit code, users processed); outcomes maps a user to True, False or an exception."""
    state_file = str(tmp_path / "state.json")
    cfg.save_state(state_file, {"tag_backfill_version": engine.TAG_BACKFILL_VERSION})

    def _run(outcomes, **kw):
        seen = []

        def fake(user, state, target_date, slot, **_):
            seen.append(user["name"])
            outcome = outcomes[user["name"]]
            if isinstance(outcome, Exception):
                raise outcome
            if outcome:
                cfg.mark_slot_sent(state, user["name"], target_date, slot, "asset")
            return {"success": outcome}

        monkeypatch.setattr(engine, "process_user_window", fake)
        code = engine.run_slot(_args(**kw), CONFIG, 1, WINDOWS, state_file, TODAY, logger, use_delay=False)
        return code, seen

    _run.state_file = state_file
    _run.marker = lambda: cfg.get_run_marker(cfg.load_state(state_file), TODAY, 1)
    return _run


def test_all_sent_marks_the_run_done(run):
    assert run({"A": True, "B": True}) == (0, ["A", "B"])
    assert run.marker()["done"] is True


def test_failed_send_stays_open_for_catch_up_until_attempts_run_out(run):
    now = datetime(2026, 5, 5, 9, 0)
    for _ in range(cfg.MAX_RUN_ATTEMPTS):
        assert cfg.slots_due_for_catch_up(WINDOWS, cfg.load_state(run.state_file), now) == [1]
        assert run({"A": True, "B": False})[0] == 1
        assert run.marker()["done"] is False
    assert cfg.slots_due_for_catch_up(WINDOWS, cfg.load_state(run.state_file), now) == []


def test_an_exception_for_one_user_does_not_stop_the_next(run):
    assert run({"A": KeyError("boom"), "B": True}) == (1, ["A", "B"])
    state = cfg.load_state(run.state_file)
    assert cfg.get_slots_sent_today(state, "B", TODAY) == [1]
    assert run.marker()["done"] is False


def test_second_run_of_the_same_window_is_refused_unless_forced(run):
    with cfg.slot_run_lock(run.state_file, 1):
        assert run({"A": True, "B": True}) == (0, [])
        assert run({"A": True, "B": True}, force=True) == (0, ["A", "B"])


@pytest.mark.parametrize("mode", ["test", "dry_run"])
def test_test_and_dry_runs_write_nothing(run, monkeypatch, mode):
    cfg.save_state(run.state_file, {})  # tag backfill still pending
    monkeypatch.setattr(engine, "_tag_existing_generated", lambda *_: pytest.fail("tagged assets in a test run"))
    with cfg.slot_run_lock(run.state_file, 1):  # and they work while a real run is waiting
        assert run({"A": True, "B": True}, **{mode: True}) == (0, ["A", "B"])
    assert cfg.load_state(run.state_file) == {}


def test_a_failing_tag_backfill_does_not_stop_the_run(run, monkeypatch):
    cfg.save_state(run.state_file, {})

    def offline(_):
        raise ConnectionError("Immich is down")

    monkeypatch.setattr(engine, "_tag_existing_generated", offline)
    assert run({"A": True, "B": True}) == (0, ["A", "B"])
    assert "tag_backfill_version" not in cfg.load_state(run.state_file)  # tried again next time


def test_catch_up_skips_a_window_whose_run_is_alive(tmp_path, monkeypatch, logger):
    state_file = str(tmp_path / "state.json")
    now = datetime.now()
    windows = [{"start": "00:00", "end": "23:59", "events": ["memory"]}]
    state = {}
    cfg.mark_run_started(state, now.date(), 1)
    cfg.save_state(state_file, state)
    ran = []
    monkeypatch.setattr(engine, "run_slot", lambda args, config, slot, *a, **k: ran.append(slot) or 0)
    with cfg.slot_run_lock(state_file, 1):
        engine.run_catch_up(_args(), {}, windows, state_file, now.date(), logger)
    assert ran == []
    engine.run_catch_up(_args(), {}, windows, state_file, now.date(), logger)  # the process died
    assert ran == [1]
