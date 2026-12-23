"""Crontab generation and scheduler reload for embedded supercronic."""

import logging
import os
import re
import subprocess
from pathlib import Path

import yaml

from notify.defaults import build_default_config, upgrade_to_context_event

from .utils.envfile import env_suffix, is_valid_env_name, parse_env_line
from .utils.filelock import exclusive_lock

ENV_FILE = os.environ.get("CRON_ENV_PATH", "/app/.cron.env")
CRONTAB_PATH = os.environ.get("CRONTAB_PATH", "/app/crontab")
SCHEDULER_BIN = "supercronic"
# -quiet drops supercronic's own chatter; -passthrough-logs keeps the jobs' output, which -quiet
# alone would hide as well. Same flags as in start.sh.
SCHEDULER_ARGS = ["-quiet", "-passthrough-logs"]

# User fields that hold a ${VAR} reference, and how that variable is named
_SECRET_FIELDS = {
    "immich_api_key": "IMMICH_API_KEY_",
    "ntfy_password": "NTFY_PASSWORD_",
    "apprise_url": "APPRISE_URL_",
}

# Written on first start when config.yaml is missing/empty. Defaults live in notify/defaults.py.
DEFAULT_CONFIG = build_default_config()


def ensure_config(config_path: str = "/app/config.yaml"):
    """Create default config.yaml if it doesn't exist or is empty, so the dashboard can start.

    An existing config from before themed memories is upgraded once (see upgrade_to_context_event).
    """
    path = Path(config_path)
    log = logging.getLogger("dashboard")

    if path.is_file():
        # An empty file (e.g. created with `touch config.yaml` for the Docker
        # bind mount) still needs the default config, otherwise there are no
        # notification windows and the scheduler never fires.
        try:
            with exclusive_lock(config_path):
                with open(path) as f:
                    existing = yaml.safe_load(f)
                if existing is not None:
                    if upgrade_to_context_event(existing):
                        log.info("Themed memories are new: turning them on with the default themes")
                        with open(path, "w") as f:
                            yaml.dump(existing, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
                    return
        except yaml.YAMLError:
            log.warning(f"{config_path} contains invalid YAML — leaving it untouched")
            return
        log.info("config.yaml is empty — writing default configuration")
    else:
        # Docker bind-mount creates an empty directory when the source file is missing on the host.
        # That directory is a mount point and can't be removed from inside the container.
        if path.is_dir():
            log.error(
                f"{config_path} is a directory (Docker bind-mount without source file). "
                "Create the file on the host first: touch config.yaml"
            )
            return
        log.info("config.yaml not found — creating default configuration for first-run wizard")

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        yaml.dump(DEFAULT_CONFIG, f, default_flow_style=False, allow_unicode=True, sort_keys=False)


def repair_env_names(config_path: str):
    """Rename secrets whose variable name no shell accepts, in both .env and config.yaml.

    Up to 3.5.1 a user called "Anne-Marie" or "رانيا" got such a name, which stopped every
    scheduled job for every user.
    """
    if not Path(config_path).is_file():
        return
    env_path = Path(os.environ.get("ENV_PATH", "/app/.env"))
    with exclusive_lock(config_path):
        with open(config_path) as f:
            config = yaml.safe_load(f)
        renamed = {}
        for user in (config.get("users") or []) if isinstance(config, dict) else []:
            for field, prefix in _SECRET_FIELDS.items():
                match = re.fullmatch(r"\$\{([^}:]+)\}", str(user.get(field) or ""))
                if match and not is_valid_env_name(match.group(1)):
                    renamed[match.group(1)] = prefix + env_suffix(str(user.get("name", "")))
                    user[field] = "${" + renamed[match.group(1)] + "}"
        if not renamed:
            return
        if env_path.is_file():
            with exclusive_lock(str(env_path)):
                lines = env_path.read_text().splitlines(keepends=True)
                for i, line in enumerate(lines):
                    key, sep, value = line.partition("=")
                    if sep and key.strip() in renamed:
                        lines[i] = f"{renamed[key.strip()]}={value}"
                env_path.write_text("".join(lines))
        with open(config_path, "w") as f:
            yaml.dump(config, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
    logging.getLogger("dashboard").warning(f"Renamed secrets with invalid names: {renamed}")


def dump_env():
    """Save current environment to a file that cron jobs can source.

    Merges os.environ with the .env file so that secrets added through the
    dashboard after container startup are available to cron jobs.
    """
    env = dict(os.environ)

    env_path = os.environ.get("ENV_PATH", "/app/.env")
    try:
        with open(env_path) as f:
            for line in f:
                parsed = parse_env_line(line)
                if parsed and parsed[0]:
                    env[parsed[0]] = parsed[1]
    except FileNotFoundError:
        pass

    with open(ENV_FILE, "w") as f:
        for key, value in env.items():
            if key in ("PWD", "SHLVL", "_", "HOSTNAME"):
                continue
            if not is_valid_env_name(key):
                # Sourcing the file would fail on this line and no job would run at all
                logging.getLogger("dashboard").warning(f"Ignoring variable with an invalid name: {key}")
                continue
            value = value.replace("'", "'\\''")
            f.write(f"export {key}='{value}'\n")


def generate_crontab(config_path: str = "/app/config.yaml", crontab_path: str = None):
    """Generate the supercronic crontab from config.yaml notification windows."""
    crontab_path = crontab_path or CRONTAB_PATH
    ensure_config(config_path)
    repair_env_names(config_path)
    dump_env()
    path = Path(config_path)
    if path.is_file():
        with open(config_path) as f:
            config = yaml.safe_load(f) or {}
    else:
        config = {}
    windows = config.get("settings", {}).get("notification_windows", [])
    # supercronic runs each line with `sh -c` and streams its output to the container log
    prefix = f". {ENV_FILE} && cd /app"
    lines = []
    for i, w in enumerate(windows, 1):
        try:
            h, m = map(int, w.get("start", "08:00").split(":"))
            if not (0 <= h <= 23 and 0 <= m <= 59):
                raise ValueError("out of range")
        except (ValueError, AttributeError) as e:
            # supercronic exits on a bad line, which would stop every window
            logging.getLogger("dashboard").error(f"Window {i} has an invalid start time, not scheduled: {w} ({e})")
            continue
        lines.append(f"{m} {h} * * * {prefix} && python -m notify --slot {i}")
    lines.append(f"0 6 * * * {prefix} && python -m notify --check-updates")
    # Missed-run recovery: picks up windows whose run never completed (container restart)
    lines.append(f"*/10 * * * * {prefix} && python -m notify --catch-up")
    Path(crontab_path).parent.mkdir(parents=True, exist_ok=True)
    with open(crontab_path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return crontab_path


def scheduler_running() -> bool:
    """True if a supercronic process is alive."""
    result = subprocess.run(["pidof", SCHEDULER_BIN], capture_output=True, text=True)
    return result.returncode == 0 and bool(result.stdout.strip())


def reload_scheduler(config_path: str = "/app/config.yaml"):
    """Regenerate crontab and restart supercronic (it does not watch the file)."""
    crontab_path = generate_crontab(config_path)
    subprocess.run(["pkill", "-x", SCHEDULER_BIN], check=False)
    # Detached so it survives request handling; output inherits the container log
    subprocess.Popen([SCHEDULER_BIN, *SCHEDULER_ARGS, crontab_path], start_new_session=True)
