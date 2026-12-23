# Immich Memories Notify

Daily "On This Day" push notifications from your [Immich](https://immich.app/) server — like Google Photos memories, but self-hosted.

## Contents

- [Features](#features)
- [Quick Start](#quick-start)
- [Docker Image](#docker-image)
- [Screenshots](#screenshots)
- [Common Commands](#common-commands)
- [Configuration](#configuration)
- [Self-Hosting ntfy](#self-hosting-ntfy)
- [Dashboard](#dashboard)
- [Immich API Key Permissions](#immich-api-key-permissions)
- [Troubleshooting](#troubleshooting)
- [Requirements](#requirements)
- [Contributing](#contributing)

## Features

- **Daily Memories** — Photos from this day in previous years, with face preference and location context
- **Then & Now** — Side-by-side comparison of the same person across years
- **Trip Highlights** — Collage from a past trip (same city, same month), with smart date clustering
- **Collages** — 12 template combinations (Grid, Mosaic, Polaroid, Strip) with face-based smart cropping
- **Themed Memories** — Opens a real Immich memory lane built from a theme you choose (sunsets, snow, beach…), found with Immich's context search and spread across the years
- **Birthdays & Albums** — Birthday greetings for people with a birth date in Immich, plus surprise photos from albums you pick
- **Apprise Support** — Send via Telegram, Discord, Slack, email, and [100+ other services](https://github.com/caronc/apprise/wiki) per-user choice alongside ntfy
- **Smart Scheduling** — Layered priority engine with per-window event control — choose which notification types each time window can send
- **Web Dashboard** — Modern UI with sidebar navigation, light/dark theme, settings management, test notifications, and a sent-history view with thumbnails
- **Smart Picking** — Never-sent photos and favourites are preferred, screenshots are skipped, the same photo is not repeated for weeks, and memory years rotate fairly
- **Multi-User** — Each user gets personalized notifications from their own library
- **Guided Setup** — `setup.sh` + first-run wizard, with an optional bundled ntfy server
- **Privacy First** — Everything runs on your network

## Quick Start

```bash
git clone https://github.com/ismaildakrory/immich-memories-notify.git
cd immich-memories-notify
bash setup.sh
```

The setup script generates your config, optionally starts a bundled ntfy server, and launches the dashboard. A wizard walks you through connecting Immich, ntfy, and adding your first user. The scheduler runs automatically inside the dashboard container.

## Docker Image

Pre-built images are available on GHCR for `linux/amd64` and `linux/arm64`:

```bash
docker pull ghcr.io/ismaildakrory/immich-memories-notify:latest
```

During [Quick Start](#quick-start) setup, choose option 2 (pre-built image) to pull from GHCR instead of building locally.

<details>
<summary><strong>Standalone setup (Unraid, Portainer, etc.)</strong></summary>

```bash
mkdir -p immich-memories-notify && cd immich-memories-notify
mkdir -p state
touch .env config.yaml

docker run -d \
  --name immich-memories-dashboard \
  --network host \
  --restart unless-stopped \
  -v $(pwd)/config.yaml:/app/config.yaml \
  -v $(pwd)/state:/app/state \
  -v $(pwd)/.env:/app/.env \
  -v /etc/localtime:/etc/localtime:ro \
  -e TZ=$(cat /etc/timezone 2>/dev/null || echo UTC) \
  -e PUID=$(id -u) -e PGID=$(id -g) \
  ghcr.io/ismaildakrory/immich-memories-notify:latest
```

The container runs as an unprivileged user; `PUID`/`PGID` should match the owner of `config.yaml`, `.env` and `state/` on the host. Docker access is only needed if you use the bundled ntfy server and want the dashboard to create ntfy users for you — in that case either run the [socket proxy](docker-compose.yml) and add `-e DOCKER_HOST=tcp://127.0.0.1:2375`, or (less secure) add `-v /var/run/docker.sock:/var/run/docker.sock`.

Then open `http://your-server-ip:5000` — the setup wizard will guide you through the rest.

</details>

<details>
<summary><strong>Compose stack managers (Dockge, Portainer stacks, etc.)</strong></summary>

Paste [`docker-compose.ghcr.yml`](docker-compose.ghcr.yml) as your stack, then create the mounted files inside the stack folder (for Dockge: `/opt/stacks/<stack-name>/`) **before first start** — otherwise Docker auto-creates `config.yaml` as a *directory* and the container fails with `"Are you trying to mount a directory onto a file?"`:

```bash
cd /opt/stacks/<stack-name>
touch config.yaml .env && mkdir -p state
```

An empty `config.yaml` is fine — defaults are filled in on first start and the wizard guides you through the rest. Already hit the error? `rm -rf config.yaml && touch config.yaml`, then start again.

</details>

## Screenshots

<img width="1080" height="1505" alt="0" src="https://github.com/user-attachments/assets/4da4ca71-e669-40fb-9e9a-55908ef0eb55" />
<img width="1026" height="642" alt="1" src="https://github.com/user-attachments/assets/d4b9ffa1-40c0-46a7-8a52-b38eda49d0cc" />
<img width="1402" height="545" alt="1 5" src="https://github.com/user-attachments/assets/2e913c01-cc92-410d-b00b-fa2a737a5f2d" />
<img width="1027" height="758" alt="2" src="https://github.com/user-attachments/assets/743262c2-6b83-44b3-b7df-9046101a5f44" />
<img width="1407" height="1200" alt="3" src="https://github.com/user-attachments/assets/a182555f-948d-4892-8225-2e3fdf6fbff0" />

## Common Commands

```bash
# Test a specific slot
docker compose run --rm notify --slot 1 --test --no-delay
# (pre-built GHCR image — no notify service, run inside the dashboard container)
docker compose exec dashboard python -m notify --slot 1 --test --no-delay

# Dry run (preview without sending)
docker compose run --rm notify --slot 1 --dry-run --no-delay

# Force resend
docker compose run --rm notify --slot 1 --force --no-delay

# Logs
docker compose logs -f dashboard

# Rebuild after code changes
docker compose down dashboard && docker compose up -d --build dashboard
```

## Configuration

All settings are manageable from the **web dashboard**. For manual editing:

| File | Purpose |
|------|---------|
| `.env` | Secrets — API keys, passwords, server URLs, dashboard port |
| `config.yaml` | Everything else — users, settings, messages |
| `state/state.json` | Notification tracking (auto-generated) |

<details>
<summary><strong>Settings reference (config.yaml)</strong></summary>

```yaml
settings:
  top_persons_limit: 5          # Top N named people to feature
  exclude_recent_days: 30       # Skip recent photos for person notifications
  asset_repeat_days: 60         # Don't send the same photo again for N days (0 = same day only)
  skip_screenshots: true        # Ignore screenshots, screen recordings, PNG/GIF graphics
  click_links: app              # app = immich:// deep links (open the mobile app); web = IMMICH_EXTERNAL_URL links
  year_range: 20                # How far back to look (trip, Then & Now). Installs older than 3.4 may have 5 saved — raise it
  include_location: true        # Add city/country context
  include_album: true           # Show album name
  video_emoji: true             # Add film emoji for videos
  prefer_group_photos: true     # Prioritize multi-person photos
  min_group_size: 2             # Min faces for "group photo"
  birthday_enabled: true        # Birthday greetings (pre-empts window 1)

  # Themed memories (event type `context`): the best matches of a context search, spread over the
  # years, become an Immich memory lane and the notification opens it. On by default; `[]` turns it off;
  # at most one a day. Needs Immich's machine learning (context search) and the memory.create and
  # memory.delete API key permissions. The lane also shows in the app's memory bar for about three
  # days, titled "N years ago" (Immich has no other memory type), so photos from this year are left out.
  # Web links (Apprise, or Tap opens: Web) open the lane at /memories/<id>, which needs Immich 3.3+.
  context_themes: [sunset, beach, snow, mountains, flowers, food]  # any search Immich understands; [] = off
  lane_photos: 8                # Photos per lane (3-20)
  lane_keep_days: 7             # Delete lanes this app created after N days (lanes you saved are kept)

  # Then & Now
  then_and_now_enabled: true
  then_and_now_cooldown_days: 7
  then_and_now_min_gap: 3       # Min years between "then" and "now"

  # Trip Highlights
  trip_highlights_enabled: true
  trip_highlights_cooldown_days: 7
  trip_highlights_min_photos: 5
  trip_highlights_repeat_days: 90  # Don't show the same trip again for N days

  # Collage
  weekly_collage_enabled: true
  collage_cooldown_days: 7      # Min days between collages
  collage_person_limit: 5       # Max people per collage
  collage_template: random      # or: grid_custom, mosaic_custom, polaroid_custom, strip_custom
  collage_album_name: Weekly Highlights

  # Notification windows — each window sends one notification per day.
  # If the container was down when a window started, the scheduler catches
  # up within 10 minutes (as long as the window ended less than 3 hours ago).
  # Every window picks from its own events list using a layered priority system
  # (specials first, then weighted random). Window 1 lists only `memory` by default;
  # add more events to it (e.g. [memory, person, album]) to let it vary, which is
  # handy if you only want one window a day.
  notification_windows:
    - start: "08:00"
      end: "10:00"
      events: [memory]                          # Window 1: memory only
    - start: "12:00"
      end: "14:00"
      events: [memory, person, album, context, then_and_now, trip_highlights, collage]
    - start: "20:00"
      end: "22:00"
      events: [person, album, trip_highlights, collage]
```

</details>

<details>
<summary><strong>User config</strong></summary>

Each user can use either ntfy or Apprise for notifications:

```yaml
users:
  - name: Alice
    immich_api_key: ${IMMICH_API_KEY_ALICE}
    ntfy_topic: immich-memories-alice
    ntfy_username: alice
    ntfy_password: ${NTFY_PASSWORD_ALICE}
    ntfy_priority: default      # min, low, default, high, max
    enabled: true
    home_cities: [London]       # Excluded from Trip Highlights
    album_names: [Favorites]    # Album photo notifications

  - name: Bob
    immich_api_key: ${IMMICH_API_KEY_BOB}
    notification_service: apprise
    apprise_url: ${APPRISE_URL_BOB}   # e.g. tgram://bottoken/ChatID
    enabled: true
```

Secrets (API keys, passwords, Apprise URLs) go in `.env` and are referenced with `${VAR_NAME}` in config.yaml. The dashboard manages this automatically.

</details>

<details>
<summary><strong>Message templates</strong></summary>

```yaml
messages:                    # {year} {years_ago} {location} {album_name}
  - "Remember this day {years_ago} years ago?"
person_messages:             # {person_name} {location} {album_name}
  - "A lovely moment with {person_name}..."
album_messages:              # {album_name} {location}
  - "A surprise from {album_name}!"
birthday_messages:           # {person_name}
  - "Happy Birthday, {person_name}! 🎂"
then_and_now_messages:       # {person_name} {then_year} {now_year} {gap}
  - "Then and now — {person_name}, {gap} years apart"
trip_highlights_messages:    # {city} {country} {year} {gap}
  - "Remember this trip to {city}? Back in {year}!"
context_messages:            # {theme} {theme_title} {count} {first_year} {last_year}
  - "{count} photos of {theme}, from {first_year} to {last_year}"
```

Memory, person, and album messages also have `video_*` variants (used when a video is picked), and every type has a `*_titles` list for notification titles (e.g. `memory_titles`, `person_titles`, `album_titles`, `context_titles`) with the same core placeholders.

</details>

## Self-Hosting ntfy

**Bundled (easiest):** Say yes when `setup.sh` asks. Everything is configured automatically.

**Bring your own:** Your ntfy `server.yaml` needs attachment support for thumbnail previews:
```yaml
base-url: "https://notify.yourdomain.com"
auth-file: /var/lib/ntfy/user.db
auth-default-access: deny-all
attachment-cache-dir: /var/lib/ntfy/attachments
attachment-total-size: 5G
attachment-file-size: 15M
attachment-expiry-duration: 3h
```

## Dashboard

Set in `.env` to customize the dashboard:
```
DASHBOARD_TOKEN=your-secret-token   # Dashboard password — strongly recommended
DASHBOARD_PORT=8080                 # Change port (default: 5000)
PUID=1000                           # Run as this uid/gid inside the container
PGID=1000                           # (match the owner of config.yaml, .env, state/)
```

**Security model:** the dashboard container runs as an unprivileged user and never mounts the Docker socket. Only the bundled ntfy server needs Docker access (so the dashboard can create ntfy users in it): the `docker-socket-proxy` service on `127.0.0.1:2375` is started when `COMPOSE_PROFILES=bundled-ntfy` is set in `.env`, which `setup.sh` does for you. The proxy limits the Docker API to containers, but that includes creating them, so treat access to that port like root on the host and leave it off if you use your own ntfy server or Apprise.

## Immich API Key Permissions

When creating an API key in Immich, grant these permissions:

| Permission | Used for |
|---|---|
| `memory.read` | On-this-day notifications |
| `person.read` | Face recognition features |
| `asset.read` | Asset details and metadata search |
| `asset.view` | Thumbnail previews in notifications |
| `asset.statistics` | Counting photos per person, to find your top people |
| `asset.upload` | Collage upload |
| `album.read` | Album notifications |
| `album.create` | Creating the collage album |
| `albumAsset.create` | Adding collages to the album |
| `tag.read`, `tag.create`, `tag.asset` | Tagging collages, so they are never sent as memories |
| `memory.create` | Themed memories: creating the lane |
| `memory.delete` | Themed memories: removing old lanes |

If you don't use the Collage, Trip Highlights, or Then & Now features, you can skip `asset.upload`, `album.create`, `albumAsset.create` and the `tag.*` permissions (all three features upload their composites to albums). If you don't use Themed Memories, you can skip `memory.create` and `memory.delete`. Without `memory.create` a themed notification opens its cover photo instead of a lane; without `memory.delete` old lanes are not removed (a warning is logged on each run).

## Troubleshooting

| Problem | Fix |
|---------|-----|
| Clicking notification doesn't open Immich app | Notifications use `immich://` deep links by default (needs Immich app + server 1.136+). If you read notifications on a device without the app, set *Tap opens* to **Web** in Settings → General and `IMMICH_EXTERNAL_URL` in `.env` |
| No notifications | `docker compose logs dashboard` shows every scheduled run, including failed sends (retried up to 3 times). `docker compose run --rm notify --slot 1 --dry-run --no-delay` checks for memories |
| `Could not count assets ... 403` in the log | Add the `asset.statistics` permission to the Immich API key |
| No thumbnails | Run with `--test --force`, look for upload warnings in output |
| No person photos | Name your people in Immich, ensure photos older than 30 days exist |
| Already sent today | Use `--force` flag, or delete `state/state.json` |
| Dashboard not loading | `docker compose logs dashboard` to check errors |
| `Permission denied` on config.yaml / state.json | Container user (PUID/PGID, default 1000) can't write the bind-mounted files. The entrypoint chowns them on start; if that fails, set `PUID`/`PGID` in `.env` to the files' owner |
| Scheduler stopped (`/health` returns 503) | `docker compose restart dashboard` — supercronic is supervised by the container and restarts with it |
| `mount ... Are you trying to mount a directory onto a file?` | Host `config.yaml` or `.env` was missing at first start, so Docker created a directory. Stop, `rm -rf config.yaml && touch config.yaml` (same for `.env`), start again |
| `git pull` fails with local changes | `git stash && git pull && git stash pop` — your `.env` and `config.yaml` are preserved |

## Requirements

- [Immich](https://immich.app/) (self-hosted)
- **Notification service** — one of:
  - [ntfy](https://ntfy.sh/) (self-hosted or bundled) with the mobile app ([Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy) / [iOS](https://apps.apple.com/app/ntfy/id1625396347))
  - [Apprise](https://github.com/caronc/apprise)-compatible service (Telegram, Discord, Slack, email, [and more](https://github.com/caronc/apprise/wiki))
- Docker & Docker Compose
- Named people in Immich for face features
- Birthday in Immich for birthday notifications

## Contributing

Built with AI assistance, manually reviewed and tested. PRs, issues, and feedback welcome!

```bash
pip install -r requirements-dev.txt
ruff check notify dashboard tests   # lint
pytest                              # unit tests (no Immich/ntfy needed)
```

CI runs the same lint + tests and a Docker build on every pull request.

See [CONTRIBUTORS.md](CONTRIBUTORS.md) for a list of contributors.

## License

MIT — see [LICENSE](LICENSE).

---

**Made with love for the Immich community**
