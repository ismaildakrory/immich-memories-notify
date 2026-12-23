from datetime import date, datetime

from notify import config as cfg

W = [{"start": "08:00", "end": "10:00"}, {"start": "12:00", "end": "14:00"}, {"start": "22:00", "end": "01:00"}]


def test_recent_assets_window_and_ever_sent():
    state = {}
    cfg.mark_asset_sent_recent(state, "A", date(2026, 1, 1), "old")
    cfg.mark_asset_sent_recent(state, "A", date(2026, 1, 20), "mid")
    today = date(2026, 2, 5)
    assert cfg.get_recent_assets(state, "A", today, 30) == {"mid"}  # 'old' outside the repeat window
    assert cfg.get_ever_sent_assets(state, "A") == {"old", "mid"}  # but still remembered as seen
    assert cfg.get_recent_assets(state, "A", today, 0) == set()  # disabled
    cfg.mark_asset_sent_recent(state, "A", today, None)  # no-op
    assert cfg.get_ever_sent_assets(state, "B") == set()


def test_sent_history_is_bounded(monkeypatch):
    monkeypatch.setattr(cfg, "MAX_SENT_HISTORY", 3)
    state = {}
    for i, day in enumerate([1, 2, 3, 4, 5]):
        cfg.mark_asset_sent_recent(state, "A", date(2026, 1, day), f"a{i}")
    assert cfg.get_ever_sent_assets(state, "A") == {"a2", "a3", "a4"}  # oldest pruned


def test_append_history_bounded(monkeypatch):
    monkeypatch.setattr(cfg, "MAX_HISTORY_RECORDS", 2)
    state = {}
    for i in range(4):
        cfg.append_history(state, "A", {"n": i})
    assert [r["n"] for r in state["users"]["A"]["history"]] == [2, 3]


def test_run_markers_lifecycle_and_pruning():
    state = {}
    d = date(2026, 3, 10)
    cfg.mark_run_started(state, date(2026, 3, 1), 1)
    cfg.mark_run_started(state, d, 2, now=datetime(2026, 3, 10, 12, 0))
    assert cfg.get_run_marker(state, d, 2) == {"started": "2026-03-10T12:00:00", "done": False, "attempts": 1}
    assert cfg.get_run_marker(state, date(2026, 3, 1), 1) is None  # pruned (> 3 days old)
    cfg.mark_run_done(state, d, 2)
    assert cfg.get_run_marker(state, d, 2)["done"] is True
    assert cfg.get_run_marker(state, d, 9) is None


def _state_with(markers):
    state = {}
    for slot, (started, done) in markers.items():
        cfg.mark_run_started(state, date(2026, 5, 5), slot, now=started)
        if done:
            cfg.mark_run_done(state, date(2026, 5, 5), slot)
    return state


def test_catch_up_nothing_before_windows_start():
    assert cfg.slots_due_for_catch_up(W, {}, datetime(2026, 5, 5, 7, 59)) == []


def test_catch_up_runs_window_that_never_started():
    # 9:00 — window 1 started at 8, cron never fired
    assert cfg.slots_due_for_catch_up(W, {}, datetime(2026, 5, 5, 9, 0)) == [1]


def test_catch_up_skips_run_still_sleeping_in_window():
    state = _state_with({1: (datetime(2026, 5, 5, 8, 0), False)})
    assert cfg.slots_due_for_catch_up(W, state, datetime(2026, 5, 5, 9, 0), running={1}) == []
    # a late random delay may still be sending just past the window end: not a second run either
    assert cfg.slots_due_for_catch_up(W, state, datetime(2026, 5, 5, 10, 0, 1), running={1}) == []


def test_catch_up_reruns_run_that_died_mid_delay():
    state = _state_with({1: (datetime(2026, 5, 5, 8, 0), False)})
    assert cfg.slots_due_for_catch_up(W, state, datetime(2026, 5, 5, 9, 0)) == [1]
    assert cfg.slots_due_for_catch_up(W, state, datetime(2026, 5, 5, 10, 30)) == [1]


def test_catch_up_leaves_a_starting_window_to_its_own_cron_job():
    # both cron lines fire at 08:00:00; catch-up used to win and send without the random delay
    assert cfg.slots_due_for_catch_up(W, {}, datetime(2026, 5, 5, 8, 0, 0, 200000)) == []
    assert cfg.slots_due_for_catch_up(W, {}, datetime(2026, 5, 5, 8, 10)) == [1]


def test_catch_up_gives_up_after_max_attempts():
    state = {}
    for attempt in range(cfg.MAX_RUN_ATTEMPTS):
        assert cfg.slots_due_for_catch_up(W, state, datetime(2026, 5, 5, 9, 0)) == [1], attempt
        cfg.mark_run_started(state, date(2026, 5, 5), 1)
    assert cfg.slots_due_for_catch_up(W, state, datetime(2026, 5, 5, 9, 0)) == []


def test_slot_lock_shows_a_live_run_and_frees_itself(tmp_path):
    state_file = str(tmp_path / "state" / "state.json")
    with cfg.slot_run_lock(state_file, 2) as first:
        assert first is True
        assert cfg.running_slots(state_file, [1, 2, 3]) == {2}
        with cfg.slot_run_lock(state_file, 2) as second:
            assert second is False
    assert cfg.running_slots(state_file, [1, 2, 3]) == set()


def test_catch_up_skips_done_and_too_late():
    state = _state_with({1: (datetime(2026, 5, 5, 8, 0), True)})
    # 13:30: slot 1 done, slot 2 (12-14) never started -> due
    assert cfg.slots_due_for_catch_up(W, state, datetime(2026, 5, 5, 13, 30)) == [2]
    # 17:30: slot 2 ended 3.5h ago -> too late, nothing due
    assert cfg.slots_due_for_catch_up(W, state, datetime(2026, 5, 5, 17, 30)) == []


def test_catch_up_overnight_window_and_bad_window():
    assert cfg.slots_due_for_catch_up(W, {}, datetime(2026, 5, 5, 23, 0)) == [3]
    assert cfg.slots_due_for_catch_up([{"start": "bad"}], {}, datetime(2026, 5, 5, 23, 0)) == []
