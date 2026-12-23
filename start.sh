#!/bin/sh
# Runs as the unprivileged app user: scheduler + dashboard.
cd /app

# Generate crontab (+ env snapshot for cron jobs) from config.yaml
python -c "from dashboard.crontab import generate_crontab; generate_crontab()"

# Scheduler: each job's output goes straight to the container log. -quiet drops supercronic's
# own chatter and would drop the job output too without -passthrough-logs.
supercronic -quiet -passthrough-logs "${CRONTAB_PATH:-/app/crontab}" &

# Forward signals to uvicorn for graceful shutdown
trap 'kill $UVICORN_PID 2>/dev/null; wait $UVICORN_PID' TERM INT

uvicorn dashboard.main:app --host 0.0.0.0 --port "${DASHBOARD_PORT:-5000}" &
UVICORN_PID=$!

# If uvicorn dies (or /api/restart/all asks for a restart) the container exits
wait $UVICORN_PID
