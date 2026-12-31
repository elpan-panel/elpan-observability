# This file is part of Elpan software.
#
# (c) PT Elpan Solusi Digital <https://elpan.io>
#
# For the full copyright and license information, please view the LICENSE file
# that was distributed with this source code.

"""satellite-api: what the reachability satellites talk to, behind Caddy
(docs/satellite-protocol.md).

    POST /satellite/v1/register   unauthenticated: a satellite asks to be let in
    GET  /auth                    Caddy's forward_auth for everything else under
                                  /satellite/v1/: checks the basic auth, answers
                                  X-Elpan-Auth-Satellite
    GET  /satellite/v1/config     the targets, the interval, the caller's network
    POST /satellite/v1/network    addresses -> ASN, ISP, line type
    POST /satellite/v1/flushed    late rounds arrived: reset VictoriaMetrics' query cache
    GET  /metrics                 the registry, who is pending, who is expected online

Caddy passes the client's address in X-Forwarded-For (its own, it does not
trust the client's); it is looked up and dropped, never logged or stored.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import ipaddress
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bcrypt

from . import registry
from . import satellites as sr

log = logging.getLogger("satellite-api")

TARGETS = "generated/satellite/targets.json"
PAIRING = re.compile(r"^[A-Z2-7]{4}-[A-Z2-7]{4}$")
BCRYPT = re.compile(r"^\$2[aby]\$1[0-2]\$[./A-Za-z0-9]{53}$")
MAX_PENDING = 500
PENDING_DAYS = 30
AUTH_CACHE_SECONDS = 600
SEEN_RECENTLY = 600          # an approved satellite authenticated this recently is "still reporting"


def now() -> float:
    return time.time()


class RateLimit:
    """A token bucket per key: `rate` requests per minute, bursts of `rate`."""

    def __init__(self, rate: int) -> None:
        self.rate = rate
        self.buckets: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        t = now()
        with self.lock:
            tokens, last = self.buckets.get(key, (float(self.rate), t))
            tokens = min(float(self.rate), tokens + (t - last) * self.rate / 60.0)
            if tokens < 1:
                self.buckets[key] = (tokens, t)
                return False
            self.buckets[key] = (tokens - 1, t)
            if len(self.buckets) > 10000:
                self.buckets = {k: v for k, v in self.buckets.items() if t - v[1] < 120}
            return True


class State:
    def __init__(self, domain: str, mode: str, vm_url: str) -> None:
        self.domain = domain
        self.mode = mode
        self.vm_url = vm_url.rstrip("/")
        self.lock = threading.Lock()
        self.networks = sr.NetworkLookup()
        self.ip_limit = RateLimit(10)
        self.device_limit = RateLimit(4)
        self.auth_cache: dict[tuple[str, str], float] = {}
        self.last_auth: dict[str, float] = {}
        self.last_flush_reset = 0.0
        self.expected: dict[str, int] = {}
        self.learned: dict[str, int] = {}
        # the newest published satellite, per track (image: containers, Pis
        # and the center; android: the app), for the dashboard's "up to date"
        self.latest: dict[str, str] = {}
        self.image = os.environ.get("SATELLITE_IMAGE_REF", "ghcr.io/elpan-panel/elpan-satellite:latest")
        # where this operator publishes the Android app (its latest.json):
        # told to the apps in their config, and read for "up to date"
        self.android_latest = os.environ.get("SATELLITE_ANDROID_LATEST", "").strip()
        self._registry_mtime = None
        self._sats: list[sr.Satellite] = []

    # ----------------------------------------------------------- registry

    def satellites(self) -> list[sr.Satellite]:
        try:
            m = os.stat(sr.SATELLITES).st_mtime
        except FileNotFoundError:
            m = None
        if m != self._registry_mtime:
            try:
                self._sats = sr.load()
                self._registry_mtime = m
            except sr.RegistryError as ex:
                # keep serving the last good registry
                log.error("%s", ex)
        return self._sats

    def credentials(self) -> dict[str, str]:
        return sr.effective_credentials(self.satellites())

    def by_id(self, sid: str) -> sr.Satellite | None:
        return next((s for s in self.satellites() if s.id == sid), None)

    # --------------------------------------------------------------- auth

    def authenticate(self, header: str | None) -> str | None:
        if not header or not header.startswith("Basic "):
            return None
        try:
            user, _, password = base64.b64decode(header[6:].strip()).decode().partition(":")
        except (ValueError, UnicodeDecodeError):
            return None
        h = self.credentials().get(user)
        if not h:
            return None
        key = (user, hashlib.sha256((h + "\0" + password).encode()).hexdigest())
        t = now()
        with self.lock:
            ok_until = self.auth_cache.get(key, 0)
        if ok_until < t:
            if not bcrypt.checkpw(password.encode(), h.encode()):
                return None
            with self.lock:
                if len(self.auth_cache) > 5000:
                    self.auth_cache = {k: v for k, v in self.auth_cache.items() if v > t}
                self.auth_cache[key] = t + AUTH_CACHE_SECONDS
        with self.lock:
            self.last_auth[user] = t
        return user

    # ------------------------------------------------------- registration

    def register(self, req: dict, client: str) -> tuple[int, dict]:
        device = str(req.get("device", ""))
        kind = str(req.get("kind", ""))
        h = str(req.get("credential_hash", ""))
        pairing = str(req.get("pairing", ""))
        if not sr.DEVICE_ID.match(device):
            return 400, {"error": "device must match " + sr.DEVICE_ID.pattern}
        if kind not in sr.KINDS:
            return 400, {"error": f"kind must be one of {list(sr.KINDS)}"}
        if not BCRYPT.match(h):
            return 400, {"error": "credential_hash must be a bcrypt hash, cost 10 to 12"}
        if not PAIRING.match(pairing):
            return 400, {"error": "pairing must be XXXX-XXXX (base32)"}
        hardware = str(req.get("hardware", ""))[:128]
        version = str(req.get("version", ""))[:128]

        sats = self.satellites()
        creds = self.credentials()
        with self.lock:
            rejected = sr.read_json(sr.REJECTED, {})
            r = rejected.get(device)
            if r and (r.get("block") or (r.get("credential_hash") == h and r.get("until", 0) > now())):
                return 200, {"state": "rejected", "poll": 3600}

            note = ""
            entry = next((s for s in sats if s.device == device), None)
            if entry is not None:
                approved_hash = creds.get(entry.id)
                if approved_hash == h:
                    self._forget_pending(device)
                    return 200, {"state": "approved", "id": entry.id}
                if approved_hash is None and entry.preapproved:
                    # first credential wins (trust on first use)
                    tofu = sr.read_json(sr.TOFU, {})
                    tofu[device] = {"credential_hash": h, "at": int(now())}
                    sr.write_json(sr.TOFU, tofu, 0o600)
                    self._forget_pending(device)
                    log.info("preapproved device %s registered as %s", device, entry.id)
                    return 200, {"state": "approved", "id": entry.id}
                if self.last_auth.get(entry.id, 0) > now() - SEEN_RECENTLY:
                    note = f"conflict: {entry.id} is approved on this device and still reporting with another credential"
                else:
                    note = f"new credential for {entry.id}"
            else:
                moved = next((s for s in sats if creds.get(s.id) == h), None)
                if moved is not None:
                    note = f"card from {moved.id}"
                elif self.mode == "off":
                    return 403, {"state": "closed"}
                elif self.mode == "preapproved":
                    return 403, {"state": "closed"}

            pending = self._pending()
            p = pending.get(device)
            t = int(now())
            if p is None:
                if len(pending) >= MAX_PENDING:
                    oldest = min(pending, key=lambda d: pending[d]["last_seen"])
                    del pending[oldest]
                p = {"first_seen": t}
                log.info("new registration: %s (%s)", device, kind)
            try:
                isp = self.networks.lookup(client).isp if client else "unknown"
            except ValueError:
                isp = "unknown"
            p.update(kind=kind, credential_hash=h, pairing=pairing, hardware=hardware, version=version,
                     last_seen=t, isp=isp, note=note)
            pending[device] = p
            sr.write_json(sr.PENDING, pending)
            poll = 60 if t - p["first_seen"] < 3600 else 300
        return 200, {"state": "pending", "poll": poll}

    def _pending(self) -> dict:
        pending = sr.read_json(sr.PENDING, {})
        cutoff = now() - PENDING_DAYS * 86400
        return {d: p for d, p in pending.items() if p.get("last_seen", 0) >= cutoff}

    def _forget_pending(self, device: str) -> None:
        pending = sr.read_json(sr.PENDING, {})
        if device in pending:
            del pending[device]
            sr.write_json(sr.PENDING, pending)

    def pending_view(self) -> dict:
        """pending.json as obsctl should see it: without approved or rejected devices."""
        sats = self.satellites()
        creds = self.credentials()
        approved = {s.device: creds.get(s.id) for s in sats}
        rejected = sr.read_json(sr.REJECTED, {})
        out = {}
        for d, p in self._pending().items():
            if approved.get(d) == p.get("credential_hash"):
                continue
            r = rejected.get(d)
            if r and (r.get("block") or (r.get("credential_hash") == p.get("credential_hash") and r.get("until", 0) > now())):
                continue
            out[d] = p
        return out

    # ------------------------------------------------------------- config

    def config(self, sid: str, client: str) -> dict:
        s = self.by_id(sid)
        targets = sr.read_json(TARGETS, [])
        checks = s.effective_checks if s is not None else []
        if checks:
            wanted = set(checks)
            targets = [dict(t, checks=[c for c in t["checks"] if c in wanted] +
                            [c for c in checks if c.startswith("tcp:") or c in ("h3", "icmp")])
                       for t in targets]
        net = None
        if client:
            try:
                n = self.networks.lookup(client)
                net = {"address_seen": True, **n.as_dict()}
            except ValueError:
                pass
        kind = s.kind if s else "oci"
        return {
            "satellite": {
                "id": sid, "kind": kind,
                "interval": s.round_interval if s else sr.DEFAULT_INTERVAL.get(kind, 60),
                "interval_metered": s.round_interval_metered if s else sr.DEFAULT_INTERVAL_METERED,
                "metered_budget_bytes": s.metered_budget_bytes if s else sr.DEFAULT_METERED_BUDGET_MB * 1024 * 1024,
            },
            "network": net or {"address_seen": False},
            "control": {"url": f"https://{self.domain}/.well-known/elpan/ping"},
            **({"updates": {"android": self.android_latest}} if self.android_latest else {}),
            "targets": targets,
        }

    def network(self, addresses: list) -> tuple[int, dict]:
        if not isinstance(addresses, list) or len(addresses) > 64:
            return 400, {"error": "addresses: a list of at most 64"}
        out = []
        for a in addresses:
            try:
                n = self.networks.lookup(str(a))
            except ValueError:
                return 400, {"error": f"{a!r} is not an address"}
            out.append({"address": str(a), **n.as_dict()})
        return 200, {"networks": out}

    def flushed(self) -> None:
        with self.lock:
            if now() - self.last_flush_reset < 60:
                return
            self.last_flush_reset = now()
        try:
            # data makes it a POST: VictoriaMetrics refuses a GET since v1.158.0
            urllib.request.urlopen(self.vm_url + "/internal/resetRollupResultCache", data=b"", timeout=10).read()
        except OSError as ex:
            log.warning("resetting VictoriaMetrics' cache: %s", ex)

    # ------------------------------------------------- expected online

    def vm_query(self, q: str) -> dict[str, float]:
        url = self.vm_url + "/api/v1/query?" + urllib.parse.urlencode({"query": q})
        with urllib.request.urlopen(url, timeout=30) as r:
            data = json.load(r)
        return {res["metric"].get("elpan_satellite_id", ""): float(res["value"][1])
                for res in data.get("data", {}).get("result", [])}

    def learn(self) -> None:
        """auto: expected online at a time of the week when it reported in at
        least two of the same hour of the past three weeks (plan §3.9)."""
        votes: dict[str, int] = {}
        for k in (1, 2, 3):
            offset = f"{k * 168 * 60 - 30}m"
            try:
                present = self.vm_query(
                    f"count by (elpan_satellite_id) (count_over_time(elpan_satellite_control_success[1h] offset {offset}))")
            except (OSError, ValueError, KeyError) as ex:
                log.warning("learning availability: %s", ex)
                return
            for sid in present:
                votes[sid] = votes.get(sid, 0) + 1
        self.learned = {sid: 1 if n >= 2 else 0 for sid, n in votes.items()}

    def compute_expected(self) -> None:
        t = dt.datetime.now(dt.timezone.utc)
        out = {}
        for s in self.satellites():
            if s.availability == "always":
                out[s.id] = 1
            elif s.availability == "none":
                out[s.id] = 0
            elif s.availability == "schedule" and s.schedule:
                out[s.id] = 1 if s.schedule.online(t) else 0
            else:
                days = s.approved_days(t.date())
                if days is None or days < sr.AUTO_LEARNING_DAYS:
                    out[s.id] = 0
                else:
                    out[s.id] = self.learned.get(s.id, 0)
        self.expected = out

    def _get_json(self, url: str, headers: dict | None = None):
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)

    def image_version(self) -> str:
        """The org.opencontainers.image.version label of an image in an OCI
        registry that serves it anonymously (ghcr.io does for a public one)."""
        ref, _, tag = self.image.rpartition(":")
        registry, _, repo = ref.partition("/")
        token = self._get_json(f"https://{registry}/token?scope=repository:{repo}:pull").get("token", "")
        auth = {"Authorization": f"Bearer {token}"}
        accept = ("application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, "
                  "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json")
        m = self._get_json(f"https://{registry}/v2/{repo}/manifests/{tag}", dict(auth, Accept=accept))
        if "manifests" in m:
            first = next((x for x in m["manifests"] if x.get("platform", {}).get("architecture") == "amd64"),
                         m["manifests"][0])
            m = self._get_json(f"https://{registry}/v2/{repo}/manifests/{first['digest']}", dict(auth, Accept=accept))
        cfg = self._get_json(f"https://{registry}/v2/{repo}/blobs/{m['config']['digest']}", auth)
        return (cfg.get("config", {}).get("Labels") or {}).get("org.opencontainers.image.version", "")

    def check_latest(self) -> None:
        latest = dict(self.latest)
        try:
            v = self.image_version()
            if v:
                latest["image"] = v
        except (OSError, ValueError, KeyError, IndexError) as ex:
            log.warning("the latest satellite image (%s): %s", self.image, ex)
        if self.android_latest:
            try:
                v = str(self._get_json(self.android_latest).get("versionName", ""))
                if v:
                    latest["android"] = v
            except (OSError, ValueError) as ex:
                log.warning("the latest Android app (%s): %s", self.android_latest, ex)
        self.latest = latest

    def background(self) -> None:
        last_learn = 0.0
        last_latest = 0.0
        while True:
            try:
                # every 10 minutes: a release shows as "up to date" on the
                # dashboard soon after it is published (two small requests)
                if now() - last_latest > 600:
                    last_latest = now()
                    self.check_latest()
                if now() - last_learn > 900:
                    self.learn()
                    last_learn = now()
                self.compute_expected()
            except Exception:  # noqa: BLE001 -- the thread must not die
                log.exception("background")
            time.sleep(60)

    # ------------------------------------------------------------ metrics

    def metrics(self) -> str:
        def lv(v: str) -> str:
            return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

        out = ["# HELP elpan_satellite_registered A satellite in satellites.yaml.\n",
               "# TYPE elpan_satellite_registered gauge\n"]
        creds = self.credentials()
        for s in self.satellites():
            out.append(f'elpan_satellite_registered{{elpan_satellite_id="{lv(s.id)}",kind="{lv(s.kind)}",'
                       f'site="{lv(s.site)}",host="{lv(s.host)}",availability="{lv(s.availability)}",'
                       f'credential="{1 if s.id in creds else 0}"}} 1\n')
        out += ["# HELP elpan_satellite_expected_online 1 while the satellite is expected to report (availability, plan §3.9).\n",
                "# TYPE elpan_satellite_expected_online gauge\n"]
        for sid, v in sorted(self.expected.items()):
            out.append(f'elpan_satellite_expected_online{{elpan_satellite_id="{lv(sid)}"}} {v}\n')
        out += ["# HELP elpan_satellite_pending A device waiting for approval (./obsctl satellite pending).\n",
                "# TYPE elpan_satellite_pending gauge\n"]
        for d, p in sorted(self.pending_view().items()):
            out.append(f'elpan_satellite_pending{{device="{lv(d)}",kind="{lv(p.get("kind", ""))}",'
                       f'isp="{lv(p.get("isp", ""))}",pairing="{lv(p.get("pairing", ""))}",'
                       f'conflict="{1 if str(p.get("note", "")).startswith("conflict") else 0}"}} {p.get("first_seen", 0)}\n')
        out += ["# HELP elpan_isp_watched An ISP isps.yaml asks to keep covered (watch: true).\n",
                "# TYPE elpan_isp_watched gauge\n"]
        for w in self.networks.watched():
            out.append(f'elpan_isp_watched{{elpan_net_isp="{lv(w["isp"])}",elpan_net_asn="{w["asn"]}",'
                       f'page="{1 if w["page"] else 0}"}} 1\n')
        out += ["# HELP elpan_satellite_latest_version The newest published satellite, per track (image, android).\n",
                "# TYPE elpan_satellite_latest_version gauge\n"]
        for track, v in sorted(self.latest.items()):
            out.append(f'elpan_satellite_latest_version{{track="{track}",version="{lv(v)}"}} 1\n')
        return "".join(out)


def client_address(handler: BaseHTTPRequestHandler) -> str:
    # Caddy sets X-Forwarded-For to the peer it saw (it trusts no client
    # value), so the last entry is the client
    xff = handler.headers.get("X-Forwarded-For", "")
    addr = xff.split(",")[-1].strip() if xff else ""
    try:
        ipaddress.ip_address(addr)
        return addr
    except ValueError:
        return ""


def make_handler(state: State):
    class Handler(BaseHTTPRequestHandler):
        server_version = "satellite-api"
        sys_version = ""

        def log_message(self, fmt, *args):  # no addresses in the logs
            pass

        def reply(self, code: int, body=None, headers: dict | None = None) -> None:
            data = b"" if body is None else (body if isinstance(body, bytes) else (json.dumps(body) + "\n").encode())
            self.send_response(code)
            if body is not None:
                self.send_header("Content-Type", "application/json" if not isinstance(body, bytes) else "text/plain; version=0.0.4")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def body(self, limit: int):
            n = int(self.headers.get("Content-Length") or 0)
            if n > limit:
                raise ValueError("body too large")
            raw = self.rfile.read(n) if n else b""
            return json.loads(raw or b"{}")

        def authed(self) -> str | None:
            return self.headers.get("X-Elpan-Auth-Satellite") or None

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/auth":
                sid = state.authenticate(self.headers.get("Authorization"))
                if sid is None:
                    return self.reply(401, {"error": "unauthorized"}, {"WWW-Authenticate": 'Basic realm="satellite"'})
                return self.reply(200, None, {"X-Elpan-Auth-Satellite": sid})
            if path == "/metrics":
                return self.reply(200, state.metrics().encode())
            if path == "/healthz":
                return self.reply(200, {"ok": True})
            if path == "/satellite/v1/config":
                sid = self.authed()
                if not sid:
                    return self.reply(401, {"error": "unauthorized"})
                return self.reply(200, state.config(sid, client_address(self)))
            if path == "/pending":
                # for obsctl, on the internal network only (Caddy does not route it)
                return self.reply(200, state.pending_view())
            self.reply(404, {"error": "not found"})

        do_HEAD = do_GET

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            try:
                if path == "/satellite/v1/register":
                    client = client_address(self)
                    if client and not state.ip_limit.allow(client):
                        return self.reply(429, {"error": "slow down"}, {"Retry-After": "60"})
                    req = self.body(4096)
                    if not isinstance(req, dict):
                        return self.reply(400, {"error": "expected an object"})
                    if not state.device_limit.allow(str(req.get("device", ""))):
                        return self.reply(429, {"error": "slow down"}, {"Retry-After": "60"})
                    code, resp = state.register(req, client)
                    headers = {"Retry-After": "3600"} if code == 403 else None
                    return self.reply(code, resp, headers)
                sid = self.authed()
                if not sid:
                    return self.reply(401, {"error": "unauthorized"})
                if path == "/satellite/v1/network":
                    req = self.body(16384)
                    code, resp = state.network(req.get("addresses") if isinstance(req, dict) else None)
                    return self.reply(code, resp)
                if path == "/satellite/v1/flushed":
                    threading.Thread(target=state.flushed, daemon=True).start()
                    return self.reply(204)
            except (ValueError, json.JSONDecodeError) as ex:
                return self.reply(400, {"error": str(ex)})
            self.reply(404, {"error": "not found"})

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(prog="satellite-api", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--listen", default="0.0.0.0:8080")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    mode = os.environ.get("SATELLITE_REGISTRATION", "open").strip() or "open"
    if mode not in ("open", "preapproved", "off"):
        raise SystemExit(f"SATELLITE_REGISTRATION must be open, preapproved or off, not {mode!r}")
    domain = os.environ.get("DOMAIN", "").strip()
    if not domain:
        raise SystemExit("DOMAIN is not set")
    # the fleet registry is read by render; this only checks it parses
    registry.load("fleet.yaml")
    state = State(domain, mode, os.environ.get("VM_URL", "http://victoriametrics:8428"))
    threading.Thread(target=state.background, daemon=True).start()
    host, port = args.listen.rsplit(":", 1)
    srv = ThreadingHTTPServer((host, int(port)), make_handler(state))
    log.info("listening on %s, registration %s", args.listen, mode)
    srv.serve_forever()


if __name__ == "__main__":
    main()
