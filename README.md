# homelab dashboard

![Dashboard screenshot](docs/screenshot.png)

A self-hosted start page for your homelab and *arr stack. It shows every
service as a tile with a live status light, plus host CPU, memory, network and
uptime, drive usage, and a feed of recent activity (outages, health warnings,
and what Sonarr/Radarr grabbed and imported).

- One small container: Python, with PyYAML as its only dependency.
- One YAML file to configure it. Edits load within 2 seconds, with no restart.
  A typo shows as a banner on the page while the last good config stays in use.
- API keys stay on the server. The browser only ever sees status results.
- Fonts are bundled, so it works with no internet access.

## Quick start

```bash
git clone https://github.com/chroee/arr-stack-dashboard.git
cd arr-stack-dashboard
mkdir config                 # make it yourself so it's owned by your user, not root
cp .env.example .env         # optional: paste in your *arr API keys
docker compose up -d --build
```

Open `http://your-server:8099`. On first start the dashboard writes a starter
`config/config.yml` for you. Edit it and the page updates on its own.

If your user ID isn't 1000, change `user:` in `docker-compose.yml` to the
output of `echo "$(id -u):$(id -g)"`.

## Configuring

Everything is in `config/config.yml`. The starter file is commented; the short
version:

```yaml
title: homelab
accent: "#4FC3F7"

services:
  - type: sonarr                       # fills in name, colour, icon, category
    url: http://192.168.1.30:8989      # opens when you click the tile
    api_key: ${SONARR_API_KEY}         # read from .env
  - type: jellyfin
    url: https://jellyfin.example.com
    check: http://jellyfin:8096        # ping this instead (e.g. over the docker network)
  - name: Router                       # anything without a preset
    url: http://192.168.1.1
    category: infra
    check: false                       # plain link, no status light

disks:
  - { label: media · ZFS pool, path: /mnt/media }
```

**Status lights.** Any HTTP answer below 500 counts as up, including a login
redirect or a 401. A service shows as down after a failed check and one quick
retry. It shows as slow when two checks in a row take longer than `slow_ms`.

**\*arr apps.** Add an `api_key` to Sonarr, Radarr, Lidarr, Readarr, Whisparr,
Prowlarr or Bazarr to get:
- the version on hover,
- their own health warnings on the tile (it shows "1 issue" in amber, and
  hovering lists them),
- grabs, imports and failures in Recent activity (for example, "Sonarr
  imported 3 episodes of Harbor Lights").

Find the key under Settings → General in each app.

**Presets** (`type:`): sonarr radarr lidarr readarr whisparr prowlarr bazarr
qbittorrent transmission deluge sabnzbd nzbget jellyfin plex emby jellyseerr
overseerr tautulli audiobookshelf proxmox portainer npm traefik adguard pihole
uptime-kuma grafana truenas unraid homeassistant nextcloud vaultwarden immich
paperless. You can override any field (`name`, `description`, `icon`,
`color`, `category`).

### Checking containers by name

If your stack runs in Docker on the same machine, put the dashboard on the
same network and point `check:` at the container name. Keep `url:` as the
address your browser uses:

```yaml
# docker-compose.yml
services:
  dashboard:
    networks: [media]
networks:
  media:
    external: true
    name: arr_default        # see `docker network ls`
```

### Storage

Mount each drive read-only into the container, then list its container path
under `disks:`:

```yaml
volumes:
  - /mnt/media:/mnt/media:ro
```

Bars turn amber at 75% and red at 90%.

### Host stats

The compose file mounts the host's `/proc` read-only at `/host/proc`, so the
cards show the whole machine rather than the container. The network card
follows the interface that holds the default route. You can choose a different
one with `network.interface`. The CPU and Uptime cards use the host's name
from `/etc/hostname`. Set `server_name` to use a different name.

## Using it

| Key | Action |
| --- | --- |
| `/` or `Ctrl/⌘ K` | Search |
| `Enter` in search | Open the first match |
| `↓` from search, then arrow keys | Move between tiles |
| `Esc` | Clear the search |

Click the status pill (for example, `15/17 up`) to recheck everything now. The
category filter you pick is remembered. The page polls every 5 seconds and
pauses while the tab is hidden.

## Reverse proxy

The page uses relative URLs, so it works behind a reverse proxy at a domain or
under a sub-path (`/dashboard/`). The dashboard has no login of its own. If
you expose it outside your LAN, put authentication in front of it (Authelia,
Authentik, or your proxy's basic auth).

## Running without Docker

```bash
pip install pyyaml
CONFIG_DIR=./config python app/server.py
```

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `PORT` | `8099` | Listen port |
| `CONFIG_DIR` | `/config` | Holds `config.yml` and `state/events.json` |
| `HOST_PROC` | `/host/proc` if mounted, else `/proc` | Where host stats are read |
| `LOG_LEVEL` | `INFO` | `DEBUG` also logs requests |

## Files

```
app/server.py            backend: checks, *arr integrations, host stats, web server
app/config.example.yml   starter config, copied to /config on first run
app/static/              the page (HTML, CSS, JS, bundled fonts under the OFL)
Dockerfile, docker-compose.yml
```
