"""Test notification trigger API endpoints."""

import os
import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request

from ..models import TestTriggerResponse
from ..utils.envfile import parse_env_line

ENV_PATH = os.environ.get("ENV_PATH", "/app/.env")


def load_env_for_subprocess() -> dict:
    """Load .env file and merge with current environment.

    The dashboard container's os.environ is frozen at startup, so secrets
    added after startup (e.g. via the wizard) won't be present. This reads
    the .env file fresh every time so the notify module gets up-to-date values.
    """
    env = os.environ.copy()
    env_file = Path(ENV_PATH)
    if env_file.exists():
        with open(env_file) as f:
            for line in f:
                parsed = parse_env_line(line)
                if parsed:
                    env[parsed[0]] = parsed[1]
    return env

router = APIRouter()


def get_config_path(request: Request) -> str:
    """Get config path from app state."""
    return request.app.state.config_path


@router.post("/trigger/{slot}", response_model=TestTriggerResponse)
def trigger_test_notification(
    request: Request,
    slot: int,
    dry_run: bool = Query(False, description="Preview without sending"),
):
    """
    Trigger a test notification for a specific slot.

    A plain `def` so FastAPI runs it in a thread: the run can take minutes and
    would otherwise block every other request, /health included.

    Args:
        slot: The notification slot number (1-5)
        dry_run: If true, preview what would be sent without actually sending
    """
    if slot < 1 or slot > 10:
        raise HTTPException(status_code=400, detail="Slot must be between 1 and 10")

    config_path = get_config_path(request)

    # Build command
    cmd = [
        sys.executable,
        "-m", "notify",
        "--config", config_path,
        "--slot", str(slot),
        "--test",
        "--no-delay",
    ]

    if dry_run:
        cmd.append("--dry-run")

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,  # 2 minute timeout
            cwd="/app",
            env=load_env_for_subprocess(),
        )

        success = result.returncode == 0
        output = result.stdout + result.stderr

        if success:
            message = f"Test notification for slot {slot} {'simulated' if dry_run else 'sent'} successfully"
        else:
            message = f"Test notification failed with return code {result.returncode}"

        return TestTriggerResponse(
            success=success,
            message=message,
            output=output[-2000:] if output else None,  # Limit output size
        )

    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Notification script timed out")
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="Notification script not found")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error running notification: {str(e)}")


@router.get("/slots")
async def get_available_slots(request: Request):
    """Get information about available notification slots from config."""
    import yaml
    config_path = get_config_path(request)
    try:
        with open(config_path) as f:
            config = yaml.safe_load(f)
    except Exception:
        config = {}

    settings = config.get("settings", {})
    windows = settings.get("notification_windows", [])

    slots = []
    for i, w in enumerate(windows, 1):
        events = w.get("events", ["memory", "person", "album", "then_and_now", "trip_highlights", "collage"])
        slots.append({
            "number": i,
            "window": f"{w.get('start', '?')} – {w.get('end', '?')}",
            "events": events,
        })

    return {
        "slots": slots,
        "window_count": len(windows),
    }
