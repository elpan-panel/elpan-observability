# This file is part of Elpan software.
#
# (c) PT Elpan Solusi Digital <https://elpan.io>
#
# For the full copyright and license information, please view the LICENSE file
# that was distributed with this source code.

r"""The fleet registry (fleet.yaml): one entry per Elpan server, or per host
that is not one (no panel: see below).

    - id: srv1                          # == elpan.server.id == the credential's name
      panel: control.srv1.example       # optional: the panel's public name
      ips: [203.0.113.10, 2001:db8::10] # every public address; probes use the
                                        # first, DNSBL checks all of them
      ssh_port: 41222                   # optional: the ssh probe
      zone: srv1.example                # optional: a zone it is authoritative for
      names: [mail.srv1.example]        # optional: names it sends mail as (DNSBL)
      mail: mail.srv1.example           # optional: the name the mail probes connect
                                        # to; default the first of names, else panel
      sites:                            # optional: web checks; a URL alone takes
        - https://www.example.com/      # any answer (http_any), a mapping says
        - url: https://api.example.com/health   # what success is (see SITE_KEYS)
          status: [200]
          body: '"status":\s*"ok"'
      tier: production                  # free text
      skip: [pop3s]                     # optional: probes not to run (see PROBES)
      cert_days: [14, 3]                # optional: certificate alerts (ticket, page)
                                        # at this many days left; lower them for
                                        # short-lived certificates
      reach_skip: [http]                # optional: satellite checks not to run
                                        # against it (see REACH_CHECKS)
      reach_sites: [https://www.example.com/]   # optional: hosted sites the
                                        # satellites check by name
      reach_ips: [203.0.113.10]         # optional: the addresses of ips the
                                        # satellites probe (default: all of them);
                                        # leave out ones that serve no web

An entry without `panel` is a host that is not an Elpan server: no panel
probe, no mail probes unless `mail` names the host to probe, and no
satellite target (the satellites check a server through the Elpan edge's
ping, which such a host does not answer), so the reach_* keys are refused
there. Everything else (ping, ssh, the SOA of a zone, sites, DNSBL, the
agent's heartbeat) is the same.

An entry with `dns_cluster: true` is a DNS cluster (package
elpan-dns-cluster), not a machine: its primary pushes the metrics of the
whole cluster under this id.

    - id: tambora-dns
      dns_cluster: true
      sites:                            # optional: as above, e.g. the member API
        - https://dns.example.com/
      tier: production                  # optional
      cert_days: [14, 3]                # optional

The machine the primary runs on, an Elpan server or not, is an entry of its
own.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from dataclasses import dataclass, field

import yaml

SERVER_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
HOSTNAME = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$", re.I)

# name: (port, module, what it targets)
PROBES = {
    "panel": (443, "http_2xx", "panel"),
    "smtp": (25, "smtp_starttls", "mail"),
    "submission": (587, "smtp_starttls", "mail"),
    "smtps": (465, "smtps", "mail"),
    "imaps": (993, "imaps", "mail"),
    "pop3s": (995, "pop3s", "mail"),
    "managesieve": (4190, "managesieve_starttls", "mail"),
    "dns": (53, None, "ip"),          # module: dns_soa_<zone>
    "ssh": (None, "ssh_banner", "ip"),  # port: ssh_port
    "icmp": (None, "icmp", "ip"),
}


# A site given as a mapping: what success is. Each distinct combination is
# a blackbox module of its own, generated like the DNS modules (site_module).
#   url               the URL (http or https)
#   status            the status codes that are success: one or a list
#                     (default: any 2xx)
#   body              a regular expression (RE2) the body must match
#   follow_redirects  follow redirects and judge the last answer (default:
#                     false: a redirect is judged by its own status)
SITE_KEYS = {"url", "status", "body", "follow_redirects"}


# What the reachability satellites check on every server by default
# (docs/satellite-protocol.md); reach_skip takes them out per server.
REACH_CHECKS = ["dns", "http", "https", "site"]


# What an entry with dns_cluster may say
DNS_CLUSTER_KEYS = {"id", "dns_cluster", "sites", "tier", "cert_days"}


class RegistryError(Exception):
    pass


@dataclass(frozen=True)
class Site:
    url: str
    status: tuple[int, ...] | None = None   # None: a plain URL entry (http_any)
    body: str | None = None
    follow_redirects: bool = False
    strict: bool = False                    # given as a mapping

    @property
    def module(self) -> str:
        return site_module(self)[0]


@dataclass
class Server:
    id: str
    panel: str | None
    ips: list[str]
    tier: str = ""
    ssh_port: int | None = None
    zone: str | None = None
    names: list[str] = field(default_factory=list)
    mail: str | None = None
    sites: list[Site] = field(default_factory=list)
    skip: list[str] = field(default_factory=list)
    cert_days: tuple[float, float] = (14.0, 3.0)
    reach_skip: list[str] = field(default_factory=list)
    reach_sites: list[str] = field(default_factory=list)
    reach_ips: list[str] = field(default_factory=list)
    dns_cluster: bool = False

    @property
    def mail_host(self) -> str | None:
        """The name the mail probes connect to; None: no mail probes (a host
        without a panel is not assumed to take mail unless `mail` says so)."""
        if self.panel is None:
            return self.mail
        return self.mail or (self.names[0] if self.names else self.panel)

    @property
    def dnsbl_names(self) -> list[str]:
        seen: list[str] = []
        for n in [self.panel, self.zone, *self.names, self.mail]:
            if n and n not in seen:
                seen.append(n)
        return seen


def parse_site(s, where: str) -> Site:
    if isinstance(s, dict):
        unknown = set(s) - SITE_KEYS
        if unknown:
            raise RegistryError(f"{where}: site: unknown keys {sorted(unknown)} (known: {sorted(SITE_KEYS)})")
        url = str(s.get("url", ""))
        status = s.get("status")
        if status is not None:
            codes = status if isinstance(status, list) else [status]
            if not codes or not all(isinstance(c, int) and not isinstance(c, bool) and 100 <= c <= 599 for c in codes):
                raise RegistryError(f"{where}: site {url!r}: status must be a status code or a list of them")
            status = tuple(sorted(set(codes)))
        body = s.get("body")
        if body is not None:
            body = str(body)
            try:
                re.compile(body)
            except re.error as ex:
                raise RegistryError(f"{where}: site {url!r}: body is not a regular expression: {ex}")
        follow = s.get("follow_redirects", False)
        if not isinstance(follow, bool):
            raise RegistryError(f"{where}: site {url!r}: follow_redirects must be true or false")
        site = Site(url=url, status=status, body=body, follow_redirects=follow, strict=True)
    else:
        site = Site(url=str(s))
    if not re.match(r"^https?://", site.url):
        raise RegistryError(f"{where}: site {site.url!r} is not an http(s) URL")
    return site


def site_module(site: Site) -> tuple[str, dict | None]:
    """The blackbox module a site is probed with: http_any for a plain URL,
    else one generated from what the mapping says success is, named after
    it, so sites that agree share one (http_200, http_200_body_<hash>,
    http_2xx_follow_plain, ...)."""
    if not site.strict:
        return "http_any", None
    tls = site.url.startswith("https://")
    name = "http_" + ("_".join(map(str, site.status)) if site.status else "2xx")
    if site.body is not None:
        name += "_body_" + hashlib.sha256(site.body.encode()).hexdigest()[:10]
    if site.follow_redirects:
        name += "_follow"
    if not tls:
        name += "_plain"
    http: dict = {
        "preferred_ip_protocol": "ip4",
        "ip_protocol_fallback": True,
        "valid_status_codes": list(site.status or []),   # []: 2xx
        "follow_redirects": site.follow_redirects,
        "fail_if_not_ssl": tls,
    }
    if site.body is not None:
        http["fail_if_body_not_matches_regexp"] = [site.body]
    return name, {"prober": "http", "timeout": "15s", "http": http}


def dns_module(zone: str) -> str:
    return "dns_soa_" + re.sub(r"[^a-z0-9]+", "_", zone.lower()).strip("_")


def host_port(host: str, port: int) -> str:
    try:
        if ipaddress.ip_address(host).version == 6:
            return f"[{host}]:{port}"
    except ValueError:
        pass
    return f"{host}:{port}"


def load(path: str) -> list[Server]:
    try:
        with open(path) as f:
            data = yaml.safe_load(f) or []
    except FileNotFoundError:
        raise RegistryError(f"{path} does not exist (./obsctl init copies fleet.example.yaml)")
    if isinstance(data, dict) and "servers" in data:
        data = data["servers"] or []
    if not isinstance(data, list):
        raise RegistryError(f"{path}: expected a list of servers")
    servers: list[Server] = []
    known = {"id", "panel", "ips", "tier", "ssh_port", "zone", "names", "mail", "sites", "skip", "cert_days",
             "reach_skip", "reach_sites", "reach_ips", "dns_cluster"}
    for i, entry in enumerate(data):
        where = f"{path}: entry {i + 1}"
        if not isinstance(entry, dict):
            raise RegistryError(f"{where}: not a mapping")
        unknown = set(entry) - known
        if unknown:
            raise RegistryError(f"{where}: unknown keys {sorted(unknown)}")
        sid = str(entry.get("id", ""))
        if not SERVER_ID.match(sid):
            raise RegistryError(f"{where}: id {sid!r} must match {SERVER_ID.pattern}")
        where = f"{path}: {sid}"
        dns_cluster = entry.get("dns_cluster", False)
        if not isinstance(dns_cluster, bool):
            raise RegistryError(f"{where}: dns_cluster must be true or false")
        if dns_cluster and set(entry) - DNS_CLUSTER_KEYS:
            raise RegistryError(f"{where}: {', '.join(sorted(set(entry) - DNS_CLUSTER_KEYS))} with dns_cluster: the "
                                f"machine the primary runs on is an entry of its own")
        panel = entry.get("panel")
        if panel is not None:
            panel = str(panel)
            if not HOSTNAME.match(panel):
                raise RegistryError(f"{where}: panel {panel!r} is not a host name")
        else:
            reach = sorted(k for k in ("reach_skip", "reach_sites", "reach_ips") if k in entry)
            if reach:
                raise RegistryError(f"{where}: {', '.join(reach)} without a panel: the satellites check only "
                                    f"Elpan servers (through the edge's ping), so a host without a panel has no "
                                    f"satellite target")
        ips = [str(a) for a in entry.get("ips") or []]
        if not ips and not dns_cluster:
            raise RegistryError(f"{where}: ips is empty")
        for a in ips:
            try:
                ipaddress.ip_address(a)
            except ValueError:
                raise RegistryError(f"{where}: {a!r} is not an IP address")
        for key in ("zone", "mail"):
            v = entry.get(key)
            if v is not None and not HOSTNAME.match(str(v)):
                raise RegistryError(f"{where}: {key} {v!r} is not a host name")
        names = [str(n) for n in entry.get("names") or []]
        for n in names:
            if not HOSTNAME.match(n):
                raise RegistryError(f"{where}: name {n!r} is not a host name")
        sites = [parse_site(s, where) for s in entry.get("sites") or []]
        skip = [str(s) for s in entry.get("skip") or []]
        for s in skip:
            if s not in PROBES and s != "sites":
                raise RegistryError(f"{where}: skip {s!r}: known probes are {sorted(PROBES)} and sites")
        reach_skip = [str(s) for s in entry.get("reach_skip") or []]
        for s in reach_skip:
            if s not in REACH_CHECKS:
                raise RegistryError(f"{where}: reach_skip {s!r}: known checks are {REACH_CHECKS}")
        reach_sites = [str(s) for s in entry.get("reach_sites") or []]
        for s in reach_sites:
            if not re.match(r"^https?://", s):
                raise RegistryError(f"{where}: reach_site {s!r} is not an http(s) URL")
        reach_ips = [str(a) for a in entry.get("reach_ips") or []]
        for a in reach_ips:
            if a not in ips:
                raise RegistryError(f"{where}: reach_ips {a!r} is not one of ips")
        ssh_port = entry.get("ssh_port")
        if ssh_port is not None and not (isinstance(ssh_port, int) and 0 < ssh_port < 65536):
            raise RegistryError(f"{where}: ssh_port {ssh_port!r} is not a port")
        cert_days = entry.get("cert_days", [14, 3])
        if (not isinstance(cert_days, list) or len(cert_days) != 2
                or not all(isinstance(d, (int, float)) and d > 0 for d in cert_days) or cert_days[1] > cert_days[0]):
            raise RegistryError(f"{where}: cert_days must be [ticket days, page days], page <= ticket")
        if any(s.id == sid for s in servers):
            raise RegistryError(f"{where}: id used twice")
        servers.append(Server(
            id=sid, panel=panel, ips=ips, tier=str(entry.get("tier") or ""),
            ssh_port=ssh_port, zone=entry.get("zone"), names=names,
            mail=entry.get("mail"), sites=sites, skip=skip,
            cert_days=(float(cert_days[0]), float(cert_days[1])),
            reach_skip=reach_skip, reach_sites=reach_sites, reach_ips=reach_ips,
            dns_cluster=dns_cluster,
        ))
    return servers


def probe_targets(server: Server) -> list[dict]:
    """file_sd entries: one target per probe, labels for the rules."""
    out = []
    base = {"elpan_server_id": server.id, "tier": server.tier}

    def add(probe: str, target: str, module: str, port: int | None):
        labels = dict(base, probe=probe, module=module)
        if port is not None:
            labels["port"] = str(port)
        out.append({"targets": [target], "labels": labels})

    for name, (port, module, kind) in PROBES.items():
        if name in server.skip:
            continue
        if kind == "panel":
            if server.panel:
                add(name, f"https://{server.panel}/", module, port)
        elif kind == "mail":
            if server.mail_host:
                add(name, host_port(server.mail_host, port), module, port)
        elif name == "dns":
            if server.zone:
                add(name, host_port(server.ips[0], port), dns_module(server.zone), port)
        elif name == "ssh":
            if server.ssh_port:
                add(name, host_port(server.ips[0], server.ssh_port), module, server.ssh_port)
        elif name == "icmp":
            if server.ips:
                add(name, server.ips[0], module, None)
    if "sites" not in server.skip:
        for site in server.sites:
            add("site", site.url, site.module, 443 if site.url.startswith("https") else 80)
    return out


def dns_modules(servers: list[Server]) -> dict:
    modules = {}
    for s in servers:
        if s.zone and "dns" not in s.skip:
            modules[dns_module(s.zone)] = {
                "prober": "dns",
                "timeout": "10s",
                "dns": {
                    "query_name": s.zone,
                    "query_type": "SOA",
                    "transport_protocol": "udp",
                    "preferred_ip_protocol": "ip4",
                    "ip_protocol_fallback": True,
                    "recursion_desired": False,
                    "valid_rcodes": ["NOERROR"],
                    "validate_answer_rrs": {"fail_if_none_matches_regexp": [r".*\tSOA\t.*"]},
                },
            }
    return modules


def site_modules(servers: list[Server]) -> dict:
    modules = {}
    for s in servers:
        if "sites" in s.skip:
            continue
        for site in s.sites:
            name, module = site_module(site)
            if module is not None:
                modules[name] = module
    return modules


def reach_target(server: Server) -> dict | None:
    """The server as the satellites see it (GET /satellite/v1/config); None
    for a host without a panel (no Elpan edge to answer their ping)."""
    if server.panel is None:
        return None
    return {
        "server": server.id,
        "name": server.panel,
        "addresses": server.reach_ips or server.ips,
        "checks": [c for c in REACH_CHECKS if c not in server.reach_skip],
        "sites": server.reach_sites,
    }
