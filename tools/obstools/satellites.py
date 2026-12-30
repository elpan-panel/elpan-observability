# This file is part of Elpan software.
#
# (c) PT Elpan Solusi Digital <https://elpan.io>
#
# For the full copyright and license information, please view the LICENSE file
# that was distributed with this source code.

"""The satellite registry (satellites.yaml) and the state around it.

Satellites register themselves (docs/satellite-protocol.md); ./obsctl
satellite approve writes their entry here. An entry:

    - id: sin-home-01            # == the basic-auth user == elpan.satellite.id
      device: rpi-10000000a3b4c5d6-dca632a1b2c3   # the hardware it was approved on
      kind: rpi                  # rpi | oci | android | center
      site: Singapore            # free text
      host: Alice (volunteer)    # who has it
      approved: 2026-10-24       # written by approve; the start of its history
      preapproved: true          # approved before it registered (first credential wins)
      interval: 60               # optional: seconds between rounds
      interval_metered: 900      # optional: the same on a metered network
      metered_budget_mb: 500     # optional: data a month on a metered network
      checks: [dns, https]       # optional: a subset of what the servers ask for
      availability: auto         # auto | always | none | schedule
      schedule: {tz: Asia/Singapore, hours: ["mon-fri 08:00-17:00"]}

Files (state/ is the operator's and never committed):

    state/satellite-credentials     id:bcrypt-hash, written by obsctl
    state/satellite/pending.json    who asked, written by satellite-api only
    state/satellite/tofu.json       first credentials of preapproved devices,
                                    written by satellite-api only
    state/satellite/rejected.json   rejected and blocked devices, written by obsctl
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

SATELLITES = "satellites.yaml"
CREDENTIALS = "state/satellite-credentials"
PENDING = "state/satellite/pending.json"
TOFU = "state/satellite/tofu.json"
REJECTED = "state/satellite/rejected.json"
ISPS = "satellite/isps.yaml"
LOCAL_ISPS = "local/satellite/isps.yaml"
LOCAL_NETWORKS = "local/satellite/networks.yaml"
ASN_DB = "local/geoip/asn.mmdb"

SATELLITE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
DEVICE_ID = re.compile(r"^(rpi|oci|android)-[a-z0-9-]{4,80}$")
KINDS = ("rpi", "oci", "android", "center")
AVAILABILITY = ("auto", "always", "none", "schedule")
CHECKS = ("dns", "http", "https", "site", "h3", "icmp")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

# seconds between rounds when the entry does not say (reachability plan §3.4)
DEFAULT_INTERVAL = {"rpi": 60, "oci": 60, "center": 60, "android": 300}
DEFAULT_INTERVAL_METERED = 900
# data a month on a metered network (plan §3.4): a satellite spreads its
# targets over rounds to stay under it
DEFAULT_METERED_BUDGET_MB = 500
# checks a kind runs when its entry names none: a phone skips `site` (the
# same name end to end again, about a third of a round's data on a SIM)
DEFAULT_CHECKS = {"android": ["dns", "http", "https"]}
# how long `auto` learns before it expects anything (three weeks of history)
AUTO_LEARNING_DAYS = 21


class RegistryError(Exception):
    pass


def write_file(path: str, content: str, mode: int = 0o644) -> None:
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        f.write(content)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def read_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: str, data, mode: int = 0o644) -> None:
    write_file(path, json.dumps(data, indent=2, sort_keys=True) + "\n", mode)


# ---------------------------------------------------------------- schedule

@dataclass
class Schedule:
    tz: str
    spans: list[tuple[set[int], int, int]]   # (weekdays 0=mon, start minute, end minute)

    def online(self, now: dt.datetime) -> bool:
        local = now.astimezone(ZoneInfo(self.tz))
        minute = local.hour * 60 + local.minute
        day = local.weekday()
        for days, start, end in self.spans:
            if start < end:
                if day in days and start <= minute < end:
                    return True
            else:
                # across midnight: the evening on a listed day, the morning after it
                if (day in days and minute >= start) or ((day - 1) % 7 in days and minute < end):
                    return True
        return False


def parse_days(spec: str) -> set[int]:
    days: set[int] = set()
    for part in spec.split(","):
        part = part.strip().lower()
        if "-" in part:
            a, b = part.split("-", 1)
            if a not in DAYS or b not in DAYS:
                raise ValueError(f"unknown day in {spec!r}")
            i, j = DAYS.index(a), DAYS.index(b)
            while True:
                days.add(i)
                if i == j:
                    break
                i = (i + 1) % 7
        elif part in DAYS:
            days.add(DAYS.index(part))
        elif part in ("daily", "*"):
            days.update(range(7))
        else:
            raise ValueError(f"unknown day {part!r}")
    return days


def parse_minute(s: str) -> int:
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if not m or int(m.group(1)) > 24 or int(m.group(2)) > 59 or (int(m.group(1)) == 24 and int(m.group(2))):
        raise ValueError(f"{s!r} is not HH:MM")
    return int(m.group(1)) * 60 + int(m.group(2))


def parse_schedule(data) -> Schedule:
    if not isinstance(data, dict) or not isinstance(data.get("hours"), list) or not data["hours"]:
        raise ValueError('schedule must be {tz: <zone>, hours: ["mon-fri 08:00-17:00", ...]}')
    tz = str(data.get("tz") or "UTC")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"unknown time zone {tz!r}")
    spans = []
    for h in data["hours"]:
        m = re.match(r"^\s*(\S+)\s+(\d{1,2}:\d{2})-(\d{1,2}:\d{2})\s*$", str(h))
        if not m:
            raise ValueError(f"{h!r}: expected '<days> HH:MM-HH:MM'")
        start, end = parse_minute(m.group(2)), parse_minute(m.group(3))
        if start == end:
            raise ValueError(f"{h!r}: empty span")
        spans.append((parse_days(m.group(1)), start, end))
    return Schedule(tz=tz, spans=spans)


# ---------------------------------------------------------------- registry

@dataclass
class Satellite:
    id: str
    device: str
    kind: str
    site: str = ""
    host: str = ""
    approved: str = ""
    preapproved: bool = False
    interval: int | None = None
    interval_metered: int | None = None
    metered_budget_mb: int | None = None
    checks: list[str] = field(default_factory=list)
    availability: str = "auto"
    schedule: Schedule | None = None
    raw: dict = field(default_factory=dict)

    @property
    def round_interval(self) -> int:
        return self.interval or DEFAULT_INTERVAL.get(self.kind, 60)

    @property
    def round_interval_metered(self) -> int:
        return self.interval_metered or max(DEFAULT_INTERVAL_METERED, self.round_interval)

    @property
    def effective_checks(self) -> list[str]:
        return self.checks or DEFAULT_CHECKS.get(self.kind, [])

    @property
    def metered_budget_bytes(self) -> int:
        mb = self.metered_budget_mb if self.metered_budget_mb is not None else DEFAULT_METERED_BUDGET_MB
        return mb * 1024 * 1024

    def approved_days(self, now: dt.date) -> float | None:
        try:
            return (now - dt.date.fromisoformat(self.approved)).days
        except ValueError:
            return None


def load(path: str = SATELLITES) -> list[Satellite]:
    try:
        with open(path) as f:
            data = yaml.safe_load(f) or []
    except FileNotFoundError:
        return []
    if not isinstance(data, list):
        raise RegistryError(f"{path}: expected a list of satellites")
    known = {"id", "device", "kind", "site", "host", "approved", "preapproved", "interval", "interval_metered",
             "metered_budget_mb",
             "checks", "availability", "schedule"}
    out: list[Satellite] = []
    for i, e in enumerate(data):
        where = f"{path}: entry {i + 1}"
        if not isinstance(e, dict):
            raise RegistryError(f"{where}: not a mapping")
        unknown = set(e) - known
        if unknown:
            raise RegistryError(f"{where}: unknown keys {sorted(unknown)}")
        sid = str(e.get("id", ""))
        if not SATELLITE_ID.match(sid):
            raise RegistryError(f"{where}: id {sid!r} must match {SATELLITE_ID.pattern}")
        where = f"{path}: {sid}"
        device = str(e.get("device", ""))
        if not DEVICE_ID.match(device):
            raise RegistryError(f"{where}: device {device!r} must match {DEVICE_ID.pattern}")
        kind = str(e.get("kind", ""))
        if kind not in KINDS:
            raise RegistryError(f"{where}: kind must be one of {KINDS}")
        for key in ("interval", "interval_metered"):
            v = e.get(key)
            if v is not None and not (isinstance(v, int) and 10 <= v <= 86400):
                raise RegistryError(f"{where}: {key} must be seconds, 10 to 86400")
        budget = e.get("metered_budget_mb")
        if budget is not None and not (isinstance(budget, int) and budget >= 0):
            raise RegistryError(f"{where}: metered_budget_mb must be MiB a month, 0 for no limit")
        checks = [str(c) for c in e.get("checks") or []]
        for c in checks:
            if c not in CHECKS and not re.match(r"^tcp:\d{1,5}$", c):
                raise RegistryError(f"{where}: unknown check {c!r}")
        availability = str(e.get("availability") or ("schedule" if e.get("schedule") else
                                                       "always" if kind == "center" else "auto"))
        if availability not in AVAILABILITY:
            raise RegistryError(f"{where}: availability must be one of {AVAILABILITY}")
        schedule = None
        if availability == "schedule":
            try:
                schedule = parse_schedule(e.get("schedule"))
            except ValueError as ex:
                raise RegistryError(f"{where}: {ex}")
        if any(s.id == sid for s in out):
            raise RegistryError(f"{where}: id used twice")
        if any(s.device == device for s in out):
            raise RegistryError(f"{where}: device {device} is already {next(s.id for s in out if s.device == device)}")
        out.append(Satellite(
            id=sid, device=device, kind=kind, site=str(e.get("site") or ""), host=str(e.get("host") or ""),
            approved=str(e.get("approved") or ""), preapproved=bool(e.get("preapproved")),
            interval=e.get("interval"), interval_metered=e.get("interval_metered"),
            metered_budget_mb=budget, checks=checks,
            availability=availability, schedule=schedule, raw=dict(e),
        ))
    return out


HEADER = """\
# The satellite registry: reachability probes on other people's networks.
# Entries are written by ./obsctl satellite approve (a satellite registers
# itself first; ./obsctl satellite pending lists who is waiting). site, host,
# interval, checks, availability and schedule may be edited here; comments
# are not kept when obsctl rewrites the file. See satellites.example.yaml.
"""


def save(sats: list[Satellite], path: str = SATELLITES) -> None:
    order = ["id", "device", "kind", "site", "host", "approved", "preapproved", "interval", "interval_metered",
             "metered_budget_mb",
             "checks", "availability", "schedule"]
    data = []
    for s in sats:
        e = dict(s.raw)
        e.update(id=s.id, device=s.device, kind=s.kind, site=s.site, host=s.host, approved=s.approved)
        if s.preapproved:
            e["preapproved"] = True
        else:
            e.pop("preapproved", None)
        for k in ("site", "host"):
            if not e.get(k):
                e.pop(k, None)
        data.append({k: e[k] for k in order if k in e})
    write_file(path, HEADER + (yaml.safe_dump(data, sort_keys=False, allow_unicode=True) if data else "[]\n"))


# ------------------------------------------------------------- credentials

def read_credentials(path: str = CREDENTIALS) -> dict[str, str]:
    creds: dict[str, str] = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and ":" in line:
                    sid, h = line.split(":", 1)
                    creds[sid] = h
    except FileNotFoundError:
        pass
    return creds


def write_credentials(creds: dict[str, str], path: str = CREDENTIALS) -> None:
    lines = ["# id:bcrypt-hash, one per approved satellite (the hash the satellite made). Written by obsctl.\n"]
    lines += [f"{sid}:{h}\n" for sid, h in sorted(creds.items())]
    write_file(path, "".join(lines), 0o600)


def effective_credentials(sats: list[Satellite]) -> dict[str, str]:
    """id -> bcrypt hash: obsctl's, or the first credential of a preapproved device."""
    creds = read_credentials()
    tofu = read_json(TOFU, {})
    out: dict[str, str] = {}
    for s in sats:
        if s.id in creds:
            out[s.id] = creds[s.id]
        elif s.preapproved and s.device in tofu:
            out[s.id] = tofu[s.device]["credential_hash"]
    return out


# ------------------------------------------------------------- networks

@dataclass
class Network:
    prefix: str
    asn: int
    org: str
    isp: str
    type: str

    def as_dict(self) -> dict:
        return {"prefix": self.prefix, "asn": self.asn, "org": self.org, "isp": self.isp, "type": self.type}


class NetworkLookup:
    """Address -> ASN -> ISP. local/satellite/networks.yaml first (the lab's
    private ranges, corrections), then the ASN database, then isps.yaml for a
    short name and the line's type. Nothing is cached or logged here."""

    def __init__(self) -> None:
        self.mtimes: dict[str, float] = {}
        self.isps: dict[int, dict] = {}
        self.overrides: list[tuple[ipaddress._BaseNetwork, int, str]] = []
        self.reader = None
        self.reload()

    def _changed(self) -> bool:
        changed = False
        for p in (ISPS, LOCAL_ISPS, LOCAL_NETWORKS, ASN_DB):
            try:
                m = os.stat(p).st_mtime
            except FileNotFoundError:
                m = 0.0
            if self.mtimes.get(p) != m:
                self.mtimes[p] = m
                changed = True
        return changed

    def reload(self) -> None:
        if not self._changed() and (self.isps or self.reader or self.overrides):
            return
        isps: dict[int, dict] = {}
        for p in (ISPS, LOCAL_ISPS):
            try:
                with open(p) as f:
                    data = yaml.safe_load(f) or []
            except FileNotFoundError:
                continue
            for e in data:
                isps[int(e["asn"])] = {"isp": str(e["isp"]), "type": str(e.get("type") or "unknown"),
                                       "watch": bool(e.get("watch")), "page": bool(e.get("page"))}
        overrides = []
        try:
            with open(LOCAL_NETWORKS) as f:
                for e in yaml.safe_load(f) or []:
                    overrides.append((ipaddress.ip_network(str(e["prefix"]), strict=False),
                                      int(e["asn"]), str(e.get("org") or "")))
        except FileNotFoundError:
            pass
        overrides.sort(key=lambda o: o[0].prefixlen, reverse=True)
        reader = None
        if os.path.exists(ASN_DB):
            import maxminddb
            reader = maxminddb.open_database(ASN_DB)
        self.isps, self.overrides, self.reader = isps, overrides, reader

    def watched(self) -> list[dict]:
        # /metrics asks this every scrape: an isps.yaml change shows without
        # waiting for a satellite's next lookup
        self.reload()
        return [{"asn": a, **v} for a, v in sorted(self.isps.items()) if v["watch"]]

    def lookup(self, address: str) -> Network:
        self.reload()
        ip = ipaddress.ip_address(address)
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        asn, org, prefix = 0, "", None
        for net, o_asn, o_org in self.overrides:
            if ip.version == net.version and ip in net:
                asn, org, prefix = o_asn, o_org, str(net)
                break
        if prefix is None and self.reader is not None:
            rec, plen = self.reader.get_with_prefix_len(str(ip))
            if rec:
                asn = int(rec.get("autonomous_system_number") or 0)
                org = str(rec.get("autonomous_system_organization") or "")
                prefix = str(ipaddress.ip_network(f"{ip}/{plen}", strict=False))
        if prefix is None:
            prefix = str(ipaddress.ip_network(f"{ip}/{ip.max_prefixlen}"))
        if asn == 0:
            return Network(prefix, 0, "", "unknown", "unknown")
        known = self.isps.get(asn)
        if known:
            return Network(prefix, asn, org, known["isp"], known["type"])
        return Network(prefix, asn, org, f"AS{asn} {org}".strip(), "unknown")
