"""Dashboard routes through FastAPI's test client, on temporary config, state and .env files."""

import json
import subprocess

import pytest
import yaml
from fastapi.testclient import TestClient

import dashboard.main as main
from dashboard import crontab
from dashboard.routers import secrets, settings
from dashboard.utils.envfile import env_suffix, is_valid_env_name

AUTH = ("admin", "secret")


@pytest.fixture
def api(tmp_path, monkeypatch):
    files = {name: tmp_path / name for name in ("config.yaml", "state.json", ".env")}
    files["config.yaml"].write_text(yaml.safe_dump({"users": [], "settings": {"context_themes": []}}))
    files[".env"].write_text("")
    monkeypatch.setattr(main, "CONFIG_PATH", str(files["config.yaml"]))
    monkeypatch.setattr(main, "STATE_PATH", str(files["state.json"]))
    monkeypatch.setattr(main, "DASHBOARD_TOKEN", AUTH[1])
    monkeypatch.setattr(secrets, "CONFIG_PATH", str(files["config.yaml"]))
    monkeypatch.setattr(secrets, "ENV_PATH", str(files[".env"]))
    monkeypatch.setattr(secrets, "dump_env", lambda: None)
    monkeypatch.setattr(settings, "reload_scheduler", lambda path: None)
    with TestClient(main.app) as client:
        client.auth = AUTH
        client.files = files
        yield client


def test_every_api_route_needs_the_password(api):
    assert api.get("/api/settings/").status_code == 200
    assert api.get("/api/settings/", auth=("admin", "wrong")).status_code == 401
    api.auth = None
    for path in ("/", "/api/settings/", "/api/state/", "/api/secrets/", "/api/ntfy/status", "/api/test/slots"):
        assert api.get(path).status_code == 401, path


@pytest.mark.parametrize("window, ok", [
    ({"start": "08:00", "end": "23:59", "events": ["memory"]}, True),
    ({"start": "99:99", "end": "10:00", "events": ["memory"]}, False),
    ({"start": "08:00", "end": "24:00", "events": ["memory"]}, False),
    ({"start": "08:00", "end": "10:00", "events": ["memmory"]}, False),
])
def test_windows_are_validated(api, window, ok):
    response = api.put("/api/settings/windows", json={"notification_windows": [window]})
    assert response.status_code == (200 if ok else 422)
    saved = yaml.safe_load(api.files["config.yaml"].read_text())["settings"].get("notification_windows")
    assert saved == ([window] if ok else None)


def test_clear_all_keeps_run_markers_and_lanes(api):
    state = {"runs": {"2026-05-05": {"1": {"done": True}}}, "tag_backfill_version": 2,
             "users": {"A": {"slots_sent": [1], "history": [{}], "lanes": [{"id": "l"}]}, "B": {"slots_sent": [1]}}}
    api.files["state.json"].write_text(json.dumps(state))
    assert api.delete("/api/state/").status_code == 200
    assert json.loads(api.files["state.json"].read_text()) == {**state, "users": {"A": {"lanes": [{"id": "l"}]}}}


@pytest.mark.parametrize("name", ["Anne-Marie", "رانيا", "Mary Ann"])
def test_new_user_gets_variables_a_shell_accepts(api, name):
    names = api.post("/api/settings/users", json={"name": name, "ntfy_topic": "t"}).json()["env_vars_needed"]
    assert all(is_valid_env_name(n) for n in names)
    api.put(f"/api/secrets/user/{name}", json={"api_key": "k1"})
    assert f"{names[0]}=k1" in api.files[".env"].read_text()
    user = yaml.safe_load(api.files["config.yaml"].read_text())["users"][0]
    assert settings._resolve_user_api_key(user) == "k1"


def test_env_suffix_keeps_old_names_and_never_collides():
    assert env_suffix("Mary Ann") == "MARY_ANN"
    assert len({env_suffix(n) for n in ("Anne-Marie", "Anne Marie", "رانيا", "أحمد")}) == 4


def test_old_invalid_secret_names_are_repaired_and_the_env_file_loads(tmp_path, monkeypatch):
    config, env, cron_env = tmp_path / "config.yaml", tmp_path / ".env", tmp_path / "cron.env"
    config.write_text(yaml.safe_dump({"users": [
        {"name": "رانيا", "immich_api_key": "${IMMICH_API_KEY_رانيا}"},
        {"name": "Ismail", "immich_api_key": "${IMMICH_API_KEY_USER1}"}]}, allow_unicode=True))
    env.write_text("# keys\nIMMICH_API_KEY_رانيا=abc\nIMMICH_API_KEY_USER1=def\nBAD-NAME=x\n")
    monkeypatch.setattr(crontab, "ENV_FILE", str(cron_env))
    monkeypatch.setenv("ENV_PATH", str(env))
    for _ in range(2):  # running it again changes nothing
        crontab.generate_crontab(str(config), crontab_path=str(tmp_path / "crontab"))
    var = "IMMICH_API_KEY_" + env_suffix("رانيا")
    assert env.read_text() == f"# keys\n{var}=abc\nIMMICH_API_KEY_USER1=def\nBAD-NAME=x\n"
    users = yaml.safe_load(config.read_text())["users"]
    assert [u["immich_api_key"] for u in users] == ["${" + var + "}", "${IMMICH_API_KEY_USER1}"]
    out = subprocess.run(["sh", "-c", f'. {cron_env} && echo "${var} $IMMICH_API_KEY_USER1"'], capture_output=True, text=True)
    assert out.stdout.strip() == "abc def"


def test_an_invalid_window_is_not_scheduled_but_the_others_are(tmp_path, monkeypatch):
    monkeypatch.setattr(crontab, "ENV_FILE", str(tmp_path / "cron.env"))
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"settings": {"notification_windows": [
        {"start": "99:99", "end": "10:00"}, {"start": 780, "end": "14:00"}, {"start": "17:00", "end": "19:00"}]}}))
    lines = open(crontab.generate_crontab(str(config), crontab_path=str(tmp_path / "crontab"))).read().splitlines()
    assert [line.split(" && ")[-1] for line in lines if "--slot" in line] == ["python -m notify --slot 3"]
    assert lines[0].startswith("0 17 ")


def test_job_output_reaches_the_container_log():
    # -quiet alone hides everything the jobs print
    assert crontab.SCHEDULER_ARGS == ["-quiet", "-passthrough-logs"]
    start = (crontab.Path(crontab.__file__).parent.parent / "start.sh").read_text()
    assert "supercronic -quiet -passthrough-logs " in start
