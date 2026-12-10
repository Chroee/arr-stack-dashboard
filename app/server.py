#!/usr/bin/env python3
"""Homelab dashboard backend.

Serves the dashboard page and one JSON endpoint (/api/state) holding everything
the page shows. A background thread checks every service on an interval, reads
*arr health and history when an API key is given, and samples host CPU, memory
and network. API keys never leave this process.
"""
from __future__ import annotations

import copy
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import ssl
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

import yaml

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
EXAMPLE_CONFIG = APP_DIR / "config.example.yml"
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
CONFIG_PATH = Path(os.environ.get("CONFIG_FILE", CONFIG_DIR / "config.yml"))
STATE_PATH = CONFIG_DIR / "state" / "events.json"
HOST_PROC = Path(os.environ.get("HOST_PROC") or ("/host/proc" if Path("/host/proc/stat").exists() else "/proc"))
HOST_HOSTNAME_FILE = Path(os.environ.get("HOST_HOSTNAME_FILE", "/host/etc/hostname"))
PORT = int(os.environ.get("PORT", "8099"))

log = logging.getLogger("dashboard")

# ---------------------------------------------------------------- presets
# type: (name, monogram, description, category, tile colour, integration)
PRESETS = {
    "sonarr": ("Sonarr", "SO", "TV shows", "arr", "#4FC3F7", "arr:v3"),
    "radarr": ("Radarr", "RA", "Movies", "arr", "#F0B429", "arr:v3"),
    "lidarr": ("Lidarr", "LI", "Music", "arr", "#3FB950", "arr:v1"),
    "readarr": ("Readarr", "RE", "Books", "arr", "#F778BA", "arr:v1"),
    "whisparr": ("Whisparr", "WH", "Adult", "arr", "#F778BA", "arr:v3"),
    "prowlarr": ("Prowlarr", "PR", "Indexers", "arr", "#F0883E", "arr:v1"),
    "bazarr": ("Bazarr", "BZ", "Subtitles", "arr", "#79C0FF", "bazarr"),
    "qbittorrent": ("qBittorrent", "QB", "Downloads", "arr", "#56D4DD", None),
    "transmission": ("Transmission", "TR", "Downloads", "arr", "#F85149", None),
    "deluge": ("Deluge", "DE", "Downloads", "arr", "#79C0FF", None),
    "sabnzbd": ("SABnzbd", "SA", "Usenet", "arr", "#F0B429", None),
    "nzbget": ("NZBGet", "NG", "Usenet", "arr", "#3FB950", None),
    "jellyfin": ("Jellyfin", "JF", "Media server", "media", "#B392F0", None),
    "plex": ("Plex", "PX", "Media server", "media", "#F0B429", None),
    "emby": ("Emby", "EM", "Media server", "media", "#3FB950", None),
    "jellyseerr": ("Jellyseerr", "JS", "Requests", "media", "#B392F0", None),
    "overseerr": ("Overseerr", "OS", "Requests", "media", "#B392F0", None),
    "tautulli": ("Tautulli", "TA", "Plex stats", "media", "#F0B429", None),
    "audiobookshelf": ("Audiobookshelf", "AB", "Audiobooks", "media", "#E3B341", None),
    "proxmox": ("Proxmox", "PV", "Hypervisor", "infra", "#F0883E", None),
    "portainer": ("Portainer", "PT", "Containers", "infra", "#4FC3F7", None),
    "npm": ("Nginx Proxy Mgr", "NP", "Reverse proxy", "infra", "#3DD6B5", None),
    "traefik": ("Traefik", "TF", "Reverse proxy", "infra", "#3DD6B5", None),
    "adguard": ("AdGuard Home", "AG", "DNS + ad block", "infra", "#3FB950", None),
    "pihole": ("Pi-hole", "PH", "DNS + ad block", "infra", "#F85149", None),
    "uptime-kuma": ("Uptime Kuma", "UK", "Monitoring", "infra", "#3DD6B5", None),
    "grafana": ("Grafana", "GF", "Metrics", "infra", "#F0883E", None),
    "truenas": ("TrueNAS", "TN", "Storage", "infra", "#4FC3F7", None),
    "unraid": ("Unraid", "UR", "Storage", "infra", "#F0883E", None),
    "homeassistant": ("Home Assistant", "HA", "Smart home", "home", "#79C0FF", None),
    "nextcloud": ("Nextcloud", "NC", "Files", "home", "#4FC3F7", None),
    "vaultwarden": ("Vaultwarden", "VW", "Passwords", "home", "#C9D1D9", None),
    "immich": ("Immich", "IM", "Photos", "home", "#F778BA", None),
    "paperless": ("Paperless", "PL", "Documents", "home", "#3FB950", None),
}
DEFAULT_CATEGORIES = [("media", "Media"), ("arr", "Arr stack"), ("infra", "Infra"), ("home", "Home")]
ARR_HISTORY_INCLUDE = {
    "sonarr": ("includeSeries=true&includeEpisode=true", "episodes"),
    "whisparr": ("includeSeries=true&includeEpisode=true", "scenes"),
    "radarr": ("includeMovie=true", "movies"),
    "lidarr": ("includeArtist=true&includeAlbum=true", "tracks"),
    "readarr": ("includeAuthor=true&includeBook=true", "books"),
}
HEX = re.compile(r"^#[0-9a-fA-F]{3,8}$")


class ConfigError(Exception):
    pass


# ---------------------------------------------------------------- http client
class _NoRedirect(HTTPRedirectHandler):
    """A redirect already proves the service answered: don't follow it."""

    def redirect_request(self, *a, **kw):
        return None


_INSECURE = ssl.create_default_context()
_INSECURE.check_hostname = False
_INSECURE.verify_mode = ssl.CERT_NONE
_OPENERS = {
    True: build_opener(_NoRedirect, HTTPSHandler(context=ssl.create_default_context())),
    False: build_opener(_NoRedirect, HTTPSHandler(context=_INSECURE)),
}


def http_get(url, headers=None, timeout=6.0, verify=False, limit=4_000_000):
    """Return (status code, body bytes, latency ms). Raises on network errors."""
    req = Request(url, headers={"User-Agent": "homelab-dashboard", "Accept": "application/json, */*", **(headers or {})})
    t0 = time.monotonic()
    try:
        with _OPENERS[bool(verify)].open(req, timeout=timeout) as r:
            body, code = r.read(limit), r.status
    except HTTPError as e:
        body, code = b"", e.code
    return code, body, round((time.monotonic() - t0) * 1000)


def short_error(e):
    reason = getattr(e, "reason", None) or e
    text = str(reason)
    if isinstance(reason, socket.timeout) or "timed out" in text:
        return "timed out"
    if "Connection refused" in text:
        return "connection refused"
    if "Name or service not known" in text or "nodename nor servname" in text or "Temporary failure in name resolution" in text:
        return "host not found"
    if "No route to host" in text:
        return "no route to host"
    return text[:120] or e.__class__.__name__


# ---------------------------------------------------------------- config
ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def interpolate(v):
    if isinstance(v, str):
        return ENV_RE.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ""), v)
    if isinstance(v, list):
        return [interpolate(x) for x in v]
    if isinstance(v, dict):
        return {k: interpolate(x) for k, x in v.items()}
    return v


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-") or "service"


def monogram(name):
    words = re.findall(r"[A-Za-z0-9]+", name)
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    return (words[0][:2] if words else name[:2]).upper()


def num(v, default, lo, hi, name):
    if v is None:
        return default
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ConfigError(f"{name} must be a number")
    return max(lo, min(hi, v))


def normalize_config(raw):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("the file must be a mapping of settings (key: value)")
    raw = interpolate(raw)
    verify_default = bool(raw.get("verify_tls", False))
    cfg = {
        "title": str(raw.get("title") or "homelab"),
        "subtitle": raw.get("subtitle"),
        "accent": str(raw.get("accent") or "#4FC3F7"),
        "refresh": int(num(raw.get("refresh"), 30, 5, 3600, "refresh")),
        "timeout": num(raw.get("timeout"), 6, 1, 60, "timeout"),
        "slow_ms": int(num(raw.get("slow_ms"), 1500, 50, 60000, "slow_ms")),
        "activity_limit": int(num(raw.get("activity_limit"), 8, 0, 50, "activity_limit")),
        "new_tab": bool(raw.get("open_in_new_tab", True)),
        "server_name": raw.get("server_name"),
    }
    if not HEX.match(cfg["accent"]):
        raise ConfigError("accent must be a hex colour like \"#4FC3F7\"")
    net = raw.get("network") or {}
    if not isinstance(net, dict):
        raise ConfigError("network must be a mapping (interface:, wan:)")
    cfg["interface"] = net.get("interface") or "auto"
    cfg["wan"] = str(net["wan"]) if net.get("wan") else None

    services, seen = [], set()
    raw_services = raw.get("services") or []
    if not isinstance(raw_services, list):
        raise ConfigError("services must be a list (each entry starts with '- ')")
    for i, s in enumerate(raw_services, 1):
        if isinstance(s, str):
            s = {"type": s} if s.lower() in PRESETS else {"url": s}
        if not isinstance(s, dict):
            raise ConfigError(f"services entry #{i} must be a mapping")
        typ = str(s.get("type") or "").lower() or None
        if typ and typ not in PRESETS and not s.get("name"):
            raise ConfigError(f"services entry #{i}: unknown type '{typ}' — give it a name, or use one of: {', '.join(sorted(PRESETS))}")
        p = PRESETS.get(typ, (None, None, "", None, None, None))
        name = str(s.get("name") or p[0] or "").strip()
        url = str(s.get("url") or "").strip()
        if not name:
            raise ConfigError(f"services entry #{i} needs a name")
        if not url:
            raise ConfigError(f"{name}: url is missing (the address that opens when you click the tile)")
        if "://" not in url:
            url = "http://" + url
        check = s.get("check", True)
        if check is True or check is None:
            check = url
        elif check is False:
            check = None
        else:
            check = str(check)
            if "://" not in check:
                check = "http://" + check
        sid = slug(s.get("id") or name)
        while sid in seen:
            sid += "-2"
        seen.add(sid)
        color = str(s.get("color") or p[4] or cfg["accent"])
        if not HEX.match(color):
            raise ConfigError(f"{name}: color must be a hex colour")
        u = urlsplit(url)
        services.append({
            "id": sid,
            "name": name,
            "type": typ,
            "kind": p[5],
            "mono": str(s.get("icon") or p[1] or monogram(name))[:3],
            "desc": str(s.get("description") if s.get("description") is not None else p[2]),
            "category": slug(s.get("category") or p[3] or "other"),
            "color": color,
            "url": url,
            "host": u.netloc + (u.path.rstrip("/") if u.path not in ("", "/") else ""),
            "check": check,
            "api_key": str(s["api_key"]) if s.get("api_key") else None,
            "verify_tls": bool(s.get("verify_tls", verify_default)),
            "history": bool(s.get("activity", True)),
        })
    cfg["services"] = services

    cats = []
    raw_cats = raw.get("categories")
    if raw_cats is None:
        cats = list(DEFAULT_CATEGORIES)
    elif isinstance(raw_cats, list):
        for c in raw_cats:
            if isinstance(c, dict):
                cid = slug(c.get("id") or c.get("label") or "")
                cats.append((cid, str(c.get("label") or cid.title())))
            else:
                cats.append((slug(c), str(c)))
    elif isinstance(raw_cats, dict):
        cats = [(slug(k), str(v)) for k, v in raw_cats.items()]
    else:
        raise ConfigError("categories must be a list")
    known = {c for c, _ in cats}
    for s in services:
        if s["category"] not in known:
            known.add(s["category"])
            cats.append((s["category"], s["category"].replace("-", " ").title()))
    used = {s["category"] for s in services}
    cfg["categories"] = [{"id": c, "label": l} for c, l in cats if c in used]

    disks = raw.get("disks") or []
    if not isinstance(disks, list):
        raise ConfigError("disks must be a list of {label, path}")
    cfg["disks"] = []
    for d in disks:
        if isinstance(d, str):
            d = {"path": d}
        if not isinstance(d, dict) or not d.get("path"):
            raise ConfigError("each disk needs a path (the folder mounted into the container)")
        cfg["disks"].append({"label": str(d.get("label") or d["path"]), "path": str(d["path"])})

    if cfg["subtitle"] is None:
        cfg["subtitle"] = auto_subtitle(services)
    cfg["subtitle"] = str(cfg["subtitle"] or "")
    return cfg


def auto_subtitle(services):
    hosts = {urlsplit(s["url"]).hostname for s in services} - {None}
    if not hosts:
        return ""
    n = f"{len(hosts)} host{'s' if len(hosts) != 1 else ''}"
    try:
        nets = {ipaddress.ip_network(f"{h}/24", strict=False) for h in hosts}
        if len(nets) == 1 and all(ipaddress.ip_address(h).version == 4 for h in hosts):
            return f"{n} · {next(iter(nets))}"
    except ValueError:
        pass
    return f"{n} · {len(services)} services"


# ---------------------------------------------------------------- host stats
class HostStats:
    """Samples CPU and network counters every few seconds to compute rates."""

    def __init__(self):
        self.lock = threading.Lock()
        self.prev_cpu = self.prev_net = None
        self.data = {}
        self.iface_pref = "auto"

    def _read(self, *parts):
        return (HOST_PROC.joinpath(*parts)).read_text()

    def _net_file(self, name):
        # /proc/1/net/* is the host's network namespace when the host /proc is mounted.
        for p in (HOST_PROC / "1" / "net" / name, HOST_PROC / "net" / name):
            try:
                return p.read_text()
            except OSError:
                continue
        return ""

    def _pick_iface(self, counters):
        if self.iface_pref != "auto":
            return self.iface_pref if self.iface_pref in counters else None
        for line in self._net_file("route").splitlines()[1:]:
            f = line.split()
            if len(f) > 2 and f[1] == "00000000" and f[0] in counters:
                return f[0]
        virtual = re.compile(r"^(lo|docker|veth|br-|virbr|cni|flannel|cali|tailscale|wg|tun|tap|zt)")
        real = {k: v for k, v in counters.items() if not virtual.match(k)}
        return max(real, key=lambda k: sum(real[k]), default=None)

    def sample(self):
        now = time.monotonic()
        out = {}
        try:
            f = [int(x) for x in self._read("stat").splitlines()[0].split()[1:]]
            idle, total = f[3] + (f[4] if len(f) > 4 else 0), sum(f[:8])
            if self.prev_cpu and total > self.prev_cpu[1]:
                out["cpu"] = round(100 * (1 - (idle - self.prev_cpu[0]) / (total - self.prev_cpu[1])), 1)
            self.prev_cpu = (idle, total)
            out["cores"] = sum(1 for l in self._read("stat").splitlines() if re.match(r"cpu\d", l))
        except (OSError, ValueError, IndexError):
            pass
        try:
            mi = dict(re.findall(r"^(\w+):\s+(\d+)", self._read("meminfo"), re.M))
            total = int(mi["MemTotal"]) * 1024
            avail = int(mi.get("MemAvailable", mi.get("MemFree", 0))) * 1024
            out["mem_total"], out["mem_used"] = total, total - avail
        except (OSError, KeyError, ValueError):
            pass
        try:
            out["uptime"] = float(self._read("uptime").split()[0])
            out["load"] = [float(x) for x in self._read("loadavg").split()[:3]]
        except (OSError, ValueError, IndexError):
            pass
        counters = {}
        for line in self._net_file("dev").splitlines()[2:]:
            if ":" in line:
                name, rest = line.split(":", 1)
                f = rest.split()
                if len(f) >= 9:
                    counters[name.strip()] = (int(f[0]), int(f[8]))
        iface = self._pick_iface(counters)
        if iface:
            out["iface"] = iface
            rx, tx = counters[iface]
            p = self.prev_net
            if p and p[0] == iface and now > p[1]:
                dt = now - p[1]
                out["rx_bps"] = max(0, (rx - p[2]) * 8 / dt)
                out["tx_bps"] = max(0, (tx - p[3]) * 8 / dt)
            self.prev_net = (iface, now, rx, tx)
        with self.lock:
            keep = {k: self.data[k] for k in ("cpu", "rx_bps", "tx_bps") if k in self.data and k not in out}
            self.data = {**keep, **out}

    def snapshot(self):
        with self.lock:
            return dict(self.data)

    def run(self):
        while True:
            try:
                self.sample()
            except Exception:  # never let the sampler die
                log.exception("host sample failed")
            time.sleep(3)


def host_name(cfg):
    if cfg.get("server_name"):
        return str(cfg["server_name"])
    try:
        n = HOST_HOSTNAME_FILE.read_text().strip()
        if n:
            return n
    except OSError:
        pass
    return os.environ.get("HOST_HOSTNAME") or socket.gethostname()


def disk_usage(disks):
    out = []
    for d in disks:
        item = {"label": d["label"], "path": d["path"]}
        try:
            st = os.statvfs(d["path"])
            total = st.f_blocks * st.f_frsize
            if total <= 0:
                raise OSError("empty filesystem")
            item.update(total=total, used=total - st.f_bfree * st.f_frsize)
        except OSError as e:
            item["error"] = "not mounted in the container" if isinstance(e, FileNotFoundError) else (e.strerror or str(e))
        out.append(item)
    return out


# ---------------------------------------------------------------- activity helpers
def parse_ts(s):
    if not s:
        return None
    s = re.sub(r"(\.\d{6})\d+", r"\1", str(s)).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def classify(event_type):
    e = str(event_type or "")
    if e == "grabbed":
        return "grabbed", "info"
    if re.search(r"fail", e, re.I):
        return "failed to import" if re.search(r"import", e, re.I) else "failed to download", "bad"
    if re.search(r"import", e, re.I):
        return "imported", "ok"
    if re.search(r"deleted", e, re.I):
        return "deleted", "muted"
    return None, None


def describe(typ, r):
    pad = lambda n: f"{int(n or 0):02d}"
    if typ in ("sonarr", "whisparr"):
        parent = (r.get("series") or {}).get("title")
        ep = r.get("episode") or {}
        item = f"{parent} S{pad(ep.get('seasonNumber'))}E{pad(ep.get('episodeNumber'))}" if parent and ep else None
        return parent, item
    if typ == "radarr":
        m = r.get("movie") or {}
        return None, (f"{m['title']} ({m['year']})" if m.get("title") and m.get("year") else m.get("title"))
    if typ == "lidarr":
        artist = (r.get("artist") or {}).get("artistName")
        album = (r.get("album") or {}).get("title")
        return artist, (f"{artist} – {album}" if artist and album else artist)
    if typ == "readarr":
        author = (r.get("author") or {}).get("authorName")
        book = (r.get("book") or {}).get("title")
        return author, (f"{book} by {author}" if author and book else author)
    return None, None


def arr_activity(svc, records):
    unit = ARR_HISTORY_INCLUDE.get(svc["type"], ("", "items"))[1]
    groups = []
    for r in records:
        verb, level = classify(r.get("eventType"))
        ts = parse_ts(r.get("date"))
        if not verb or not ts:
            continue
        parent, item = describe(svc["type"], r)
        item = item or r.get("sourceTitle") or "an item"
        g = groups[-1] if groups else None
        if g and parent and g["key"] == (verb, parent) and g["oldest"] - ts < 1800:
            g["n"] += 1
            g["oldest"] = ts
            continue
        groups.append({"key": (verb, parent), "n": 1, "ts": ts, "oldest": ts, "level": level, "item": item})
    out = []
    for g in groups:
        verb, parent = g["key"]
        what = g["item"] if g["n"] == 1 else f"{g['n']} {unit} of {parent}"
        out.append({"ts": g["ts"], "level": g["level"], "text": f"{svc['name']} {verb} {what}", "source": svc["type"] or svc["id"], "svc": svc["id"]})
    return out


# ---------------------------------------------------------------- monitor
class Monitor:
    def __init__(self):
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.cfg = None
        self.cfg_error = None
        self.cfg_notice = None
        self.cfg_mtime = None
        self.cfg_version = 0
        self.results = {}
        self.history = {}
        self.events = deque(maxlen=300)
        self.host = HostStats()
        self.pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="check")
        self._load_events()

    # --- persistence of status-change events
    def _load_events(self):
        try:
            for e in json.loads(STATE_PATH.read_text()):
                self.events.append(e)
        except (OSError, ValueError):
            pass

    def _save_events(self):
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(list(self.events)))
            tmp.replace(STATE_PATH)
        except OSError:
            pass  # read-only config volume: keep events in memory only

    # --- config
    def load_config(self):
        path = CONFIG_PATH
        if not path.exists():
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(EXAMPLE_CONFIG, path)
                self.cfg_notice = f"Created a starter config at {path}. Edit it to list your own services; changes load automatically."
                log.info("wrote starter config to %s", path)
            except OSError as e:
                self.cfg_notice = f"No config found at {path} and it could not be created ({e.strerror}). Showing the example config."
                path = EXAMPLE_CONFIG
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = None
        if mtime == self.cfg_mtime and self.cfg is not None:
            return
        first = self.cfg is None
        try:
            cfg = normalize_config(yaml.safe_load(path.read_text()))
        except yaml.YAMLError as e:
            mark = getattr(e, "problem_mark", None)
            where = f" (line {mark.line + 1})" if mark else ""
            self._config_failed(f"config.yml is not valid YAML{where}: {getattr(e, 'problem', None) or e}", mtime)
            return
        except (ConfigError, OSError, ValueError, TypeError) as e:
            self._config_failed(f"config.yml: {e}", mtime)
            return
        with self.lock:
            self.cfg, self.cfg_error, self.cfg_mtime = cfg, None, mtime
            self.cfg_version += 1
            if not first and self.cfg_notice and path == CONFIG_PATH:
                self.cfg_notice = None  # the user edited the starter config
            ids = {s["id"] for s in cfg["services"]}
            self.results = {k: v for k, v in self.results.items() if k in ids}
            self.history = {k: v for k, v in self.history.items() if k in ids}
            self.host.iface_pref = cfg["interface"]
        log.info("loaded config: %d services, %d disks", len(cfg["services"]), len(cfg["disks"]))

    def _config_failed(self, msg, mtime):
        log.warning(msg)
        with self.lock:
            self.cfg_error, self.cfg_mtime = msg, mtime
            if self.cfg is None:
                self.cfg = normalize_config({})

    # --- checks
    def check(self, s, cfg):
        r, hist = self._check(s, cfg)
        if r["status"] == "down" and r["error"] != f"HTTP {r.get('code')}":
            time.sleep(1)  # one quick retry so a dropped packet doesn't count as an outage
            r, hist = self._check(s, cfg)
        return r, hist

    def _check(self, s, cfg):
        r = {"status": "down", "latency": None, "version": None, "issues": [], "error": None, "checked": time.time()}
        hist = None
        if not s["check"]:
            r["status"] = "link"
            return r, None
        base = s["check"].rstrip("/")
        kind, key = s["kind"], s["api_key"]
        get = lambda path, hdr=None: http_get(base + path, hdr, cfg["timeout"], s["verify_tls"])
        try:
            if kind and kind.startswith("arr:") and key:
                api, hdr = f"/api/{kind[4:]}", {"X-Api-Key": key}
                code, body, r["latency"] = get(api + "/system/status", hdr)
                if code in (401, 403):
                    r["issues"].append({"level": "warn", "msg": "API key was rejected — check api_key in config.yml"})
                elif code < 400:
                    r["version"] = json.loads(body or b"{}").get("version")
                    code2, body2, _ = get(api + "/health", hdr)
                    if code2 < 400:
                        for h in json.loads(body2 or b"[]"):
                            if h.get("type") in ("warning", "error"):
                                r["issues"].append({"level": "bad" if h["type"] == "error" else "warn", "msg": h.get("message", "")})
                    if s["type"] in ARR_HISTORY_INCLUDE and s["history"]:
                        q = "page=1&pageSize=30&sortKey=date&sortDirection=descending&" + ARR_HISTORY_INCLUDE[s["type"]][0]
                        code3, body3, _ = get(f"{api}/history?{q}", hdr)
                        if code3 < 400:
                            hist = arr_activity(s, json.loads(body3 or b"{}").get("records") or [])
            elif kind == "bazarr" and key:
                hdr = {"X-API-KEY": key}
                code, body, r["latency"] = get("/api/system/status", hdr)
                if code in (401, 403):
                    r["issues"].append({"level": "warn", "msg": "API key was rejected — check api_key in config.yml"})
                elif code < 400:
                    r["version"] = (json.loads(body or b"{}").get("data") or {}).get("bazarr_version")
                    code2, body2, _ = get("/api/system/health", hdr)
                    if code2 < 400:
                        for h in json.loads(body2 or b"{}").get("data") or []:
                            r["issues"].append({"level": "warn", "msg": f"{h.get('object', '')}: {h.get('issue', '')}".strip(": ")})
            else:
                code, _, r["latency"] = get("", None)
            r["code"] = code
            if code >= 500:
                r["error"] = f"HTTP {code}"
            else:
                r["status"] = "up"
        except (ValueError, AttributeError) as e:  # bad JSON: the service answered, so it is up
            r["status"] = "up"
            r["issues"].append({"level": "warn", "msg": f"unexpected API response ({e.__class__.__name__})"})
        except Exception as e:  # network errors of every kind
            r["error"] = short_error(e)
        if r["status"] == "up":
            if r["issues"]:
                r["status"] = "warn"
            elif r["latency"] is not None and r["latency"] > cfg["slow_ms"]:
                r["status"] = "slow"
        return r, hist

    def check_all(self):
        with self.lock:
            cfg = self.cfg
        futures = {s["id"]: (s, self.pool.submit(self.check, s, cfg)) for s in cfg["services"]}
        changed = False
        for sid, (s, fut) in futures.items():
            try:
                res, hist = fut.result()
            except Exception as e:
                log.exception("check failed for %s", s["name"])
                res, hist = {"status": "down", "error": str(e), "issues": [], "latency": None, "version": None, "checked": time.time()}, None
            with self.lock:
                if self.cfg is not cfg:
                    return  # config changed mid-check; the next cycle starts over
                prev = self.results.get(sid)
                # Only call a service slow when two checks in a row were slow.
                if res["status"] == "slow" and not (prev and (prev.get("latency") or 0) > cfg["slow_ms"]):
                    res["status"] = "up"
                self.results[sid] = res
                if hist is not None:
                    self.history[sid] = hist
            changed |= self._transitions(s, prev, res, cfg)
        if changed:
            self._save_events()

    def _emit(self, s, level, kind, text, window=None):
        """Record a status-change event unless it would repeat the last one."""
        now = time.time()
        for e in reversed(self.events):
            if e.get("svc") != s["id"]:
                continue
            if kind in ("down", "up") and e.get("kind") in ("down", "up"):
                if e["kind"] == kind:
                    return False
                break
            if window and e.get("kind") == kind and e.get("text") == text and now - e["ts"] < window:
                return False
        self.events.append({"ts": now, "level": level, "kind": kind, "text": text, "source": "dashboard", "svc": s["id"]})
        return True

    def _transitions(self, s, prev, res, cfg):
        st, name = res["status"], s["name"]
        if st == "link":
            return False
        pst = prev["status"] if prev else None
        changed = False
        with self.lock:
            if st == "down" and pst != "down":
                why = f" ({res['error']})" if res.get("error") else ""
                changed |= self._emit(s, "bad", "down", f"{name} stopped responding{why}")
            elif st != "down" and (pst == "down" or pst is None):
                # On the first check only close out an open 'down' from before a restart.
                if pst == "down" or any(e.get("svc") == s["id"] and e.get("kind") == "down" for e in self.events):
                    changed |= self._emit(s, "ok", "up", f"{name} is back up")
            if st == "slow" and pst in ("up", "warn", None):
                secs = cfg["slow_ms"] / 1000
                changed |= self._emit(s, "warn", "slow", f"{name} response time over {secs:g} s", window=3600)
            old = {i["msg"] for i in (prev or {}).get("issues", [])}
            for i in res["issues"]:
                if i["msg"] not in old:
                    changed |= self._emit(s, i["level"], "issue", f"{name}: {i['msg']}", window=86400)
        return changed

    # --- loop
    def run(self):
        while True:
            t0 = time.monotonic()
            try:
                self.load_config()
                self.check_all()
            except Exception:
                log.exception("check cycle failed")
            wait = max(2, self.cfg["refresh"] - (time.monotonic() - t0)) if self.cfg else 10
            # Poll the config file every 2 s so edits show up almost immediately.
            end = time.monotonic() + wait
            while time.monotonic() < end:
                if self.wake.wait(min(2, max(0, end - time.monotonic()))):
                    self.wake.clear()
                    break
                before = self.cfg_version
                try:
                    self.load_config()
                except Exception:
                    log.exception("config reload failed")
                if self.cfg_version != before:
                    break

    def snapshot(self):
        with self.lock:
            cfg = self.cfg
            results = copy.deepcopy(self.results)
            history = [e for h in self.history.values() for e in h]
            events = [{k: v for k, v in e.items() if k != "kind"} for e in self.events]
            error, notice, version = self.cfg_error, self.cfg_notice, self.cfg_version
        services = []
        for s in cfg["services"]:
            r = results.get(s["id"]) or {"status": "pending", "issues": []}
            services.append({k: s[k] for k in ("id", "name", "mono", "desc", "category", "color", "url", "host")} | {
                "status": r["status"], "latency": r.get("latency"), "version": r.get("version"),
                "issues": r.get("issues", []), "error": r.get("error"), "checked": r.get("checked"),
            })
        ids = {s["id"] for s in cfg["services"]}
        activity = sorted((e for e in history + events if e.get("svc") in ids), key=lambda e: e["ts"], reverse=True)
        return {
            "version": version,
            "now": time.time(),
            "config": {k: cfg[k] for k in ("title", "subtitle", "accent", "refresh", "new_tab", "wan", "slow_ms")},
            "config_error": error,
            "notice": notice,
            "categories": cfg["categories"],
            "services": services,
            "system": self.host.snapshot() | {"hostname": host_name(cfg)},
            "disks": disk_usage(cfg["disks"]),
            "activity": activity[: cfg["activity_limit"]],
        }


MON: Monitor  # set in main()


# ---------------------------------------------------------------- web server
CSP = "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'"
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".woff2": "font/woff2", ".svg": "image/svg+xml", ".txt": "text/plain; charset=utf-8", ".json": "application/json", ".webmanifest": "application/manifest+json"}


class Handler(BaseHTTPRequestHandler):
    server_version = "homelab-dashboard"
    sys_version = ""

    def version_string(self):
        return self.server_version
    protocol_version = "HTTP/1.1"

    def _send(self, code, body, ctype, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        # The page may sit behind a reverse proxy under a sub-path: match on the tail.
        if path.endswith("/api/state"):
            return self._send(200, json.dumps(MON.snapshot(), separators=(",", ":")).encode(), "application/json")
        if path.endswith("/healthz"):
            return self._send(200, b"ok\n", "text/plain")
        if path.endswith("/api/refresh"):
            MON.wake.set()
            return self._send(202, b"{}", "application/json")
        m = re.search(r"/static/([A-Za-z0-9._/-]+)$", path)
        if m and ".." not in m.group(1):
            f = (STATIC_DIR / m.group(1)).resolve()
            if f.is_file() and STATIC_DIR in f.parents:
                cache = "public, max-age=31536000, immutable" if f.suffix == ".woff2" else "no-cache"
                return self._send(200, f.read_bytes(), TYPES.get(f.suffix, "application/octet-stream"), cache)
            return self._send(404, b"not found\n", "text/plain")
        if path == "/" or path.endswith("/") or path.endswith("/index.html"):
            return self._send(200, (STATIC_DIR / "index.html").read_bytes(), TYPES[".html"], "no-cache")
        self._send(404, b"not found\n", "text/plain")

    do_HEAD = do_GET

    def log_message(self, fmt, *args):
        if log.isEnabledFor(logging.DEBUG):
            log.debug("%s %s", self.address_string(), fmt % args)


def main():
    global MON
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(message)s")
    MON = Monitor()
    MON.load_config()
    MON.host.sample()
    threading.Thread(target=MON.host.run, daemon=True, name="host").start()
    threading.Thread(target=MON.run, daemon=True, name="monitor").start()
    srv = ThreadingHTTPServer(("", PORT), Handler)
    srv.daemon_threads = True
    log.info("dashboard on http://0.0.0.0:%d  (config %s, host proc %s)", PORT, CONFIG_PATH, HOST_PROC)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
