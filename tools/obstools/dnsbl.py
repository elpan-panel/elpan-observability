# This file is part of Elpan software.
#
# (c) PT Elpan Solusi Digital <https://elpan.io>
#
# For the full copyright and license information, please view the LICENSE file
# that was distributed with this source code.

"""dnsbl-exporter: every registered server's addresses and names against the
blocklists of dnsbl/lists.yaml, through our own recursive resolver.

Besides the registry's addresses (generated/dnsbl/targets.json), each round
adds the addresses and HELO names a server's outgoing mail has moved to
(elpan-issues plans/mail-egress.md): the panel reports them as
elpan_mail_egress_address{address,helo}, read from VictoriaMetrics
(DNSBL_VM_URL; empty turns it off). A server not in the registry is checked
too, under the tier it reports.

Checks run every DNSBL_INTERVAL seconds (default 1800) in the background;
/metrics serves the last round's result, so the scrape interval does not
drive the query volume.

    dnsbl_listed{elpan_server_id,tier,target,target_kind,list}       0/1
    dnsbl_listing{elpan_server_id,tier,target,list,listing,severity,code}
                                                         1, only while listed
    dnsbl_check_error{elpan_server_id,target,list}       0/1, the list did not
                                                         give a usable answer
    dnsbl_list_working{list,target_kind}  0/1, the list's test entry is listed
    dnsbl_round_timestamp_seconds, dnsbl_round_duration_seconds
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import dns.exception
import dns.rdatatype
import dns.resolver
import yaml

log = logging.getLogger("dnsbl")


def code_range(spec: str) -> set[str]:
    """127.0.0.4-7 -> {127.0.0.4, ..., 127.0.0.7}"""
    spec = str(spec)
    if "-" in spec:
        start, last = spec.rsplit("-", 1)
        prefix, first = start.rsplit(".", 1)
        return {f"{prefix}.{i}" for i in range(int(first), int(last) + 1)}
    ipaddress.ip_address(spec)
    return {spec}


@dataclass
class Listing:
    listing: str
    severity: str


@dataclass
class DnsblList:
    name: str
    kind: str
    zone: str
    ipv6: bool
    listed: dict[str, Listing]
    errors: set[str] = field(default_factory=set)
    ignore: set[str] = field(default_factory=set)
    test: str | None = None


def load_lists(path: str, dqs_key: str) -> list[DnsblList]:
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    out = []
    for entry in data.get("lists") or []:
        name = entry["name"]
        kind = entry.get("kind")
        if kind not in ("ip", "domain"):
            raise ValueError(f"dnsbl list {name}: kind must be ip or domain")
        zone = entry["zone"]
        if dqs_key and entry.get("zone_dqs"):
            zone = entry["zone_dqs"].replace("{key}", dqs_key)
        listed: dict[str, Listing] = {}
        for item in entry.get("listed") or []:
            sev = item.get("severity", "ticket")
            if sev not in ("page", "ticket", "info"):
                raise ValueError(f"dnsbl list {name}: severity {sev!r} must be page, ticket or info")
            for c in code_range(item["code"]):
                listed[c] = Listing(item["listing"], sev)
        if not listed:
            raise ValueError(f"dnsbl list {name}: no listed codes")
        errors: set[str] = set()
        for c in entry.get("errors") or []:
            errors |= code_range(c)
        ignore: set[str] = set()
        for c in entry.get("ignore") or []:
            ignore |= code_range(c)
        out.append(DnsblList(name, kind, zone.rstrip("."), bool(entry.get("ipv6")), listed, errors, ignore, entry.get("test")))
    return out


def query_name(target: str, lst: DnsblList) -> str | None:
    if lst.kind == "domain":
        return f"{target.rstrip('.')}.{lst.zone}"
    ip = ipaddress.ip_address(target)
    if ip.version == 6 and not lst.ipv6:
        return None
    # reverse_pointer: 4.3.2.1.in-addr.arpa / nibbles.ip6.arpa
    rev = ip.reverse_pointer.rsplit(".", 2)[0]
    return f"{rev}.{lst.zone}"


@dataclass
class Result:
    listed: list[tuple[str, Listing]] = field(default_factory=list)  # (code, listing)
    error: str | None = None


def lookup(resolver: dns.resolver.Resolver, name: str, lst: DnsblList) -> Result:
    try:
        answer = resolver.resolve(name, "A", raise_on_no_answer=False)
    except dns.resolver.NXDOMAIN:
        return Result()
    except dns.resolver.NoNameservers as ex:
        return Result(error=f"no name server answered (SERVFAIL/REFUSED): {ex}")
    except dns.exception.Timeout:
        return Result(error="timeout")
    except dns.exception.DNSException as ex:
        return Result(error=f"{type(ex).__name__}: {ex}")
    res = Result()
    for rr in answer.rrset or []:
        code = rr.address
        if code in lst.errors:
            res.error = f"the list answered with error code {code}"
        elif code in lst.ignore:
            continue
        elif code in lst.listed:
            res.listed.append((code, lst.listed[code]))
        else:
            res.error = f"unexpected answer {code}"
    if res.error:
        res.listed = []
    return res


def egress_targets(vm_url: str) -> dict[str, dict]:
    """The sending addresses and HELO names of the servers whose mail leaves
    from another address, from the panel's elpan_mail_egress_address (seen in
    the last two hours): {server id: {"tier", "ips", "names"}}."""
    if not vm_url:
        return {}
    query = "last_over_time(elpan_mail_egress_address[2h])"
    url = vm_url.rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode({"query": query})
    with urllib.request.urlopen(url, timeout=15) as resp:
        data = json.load(resp)
    out: dict[str, dict] = {}
    for row in data.get("data", {}).get("result", []):
        m = row.get("metric", {})
        sid = m.get("elpan_server_id")
        if not sid:
            continue
        t = out.setdefault(sid, {"tier": m.get("elpan_server_tier", ""), "ips": [], "names": []})
        addr = m.get("address", "")
        try:
            addr = str(ipaddress.ip_address(addr))
        except ValueError:
            addr = ""
        if addr and addr not in t["ips"]:
            t["ips"].append(addr)
        helo = m.get("helo", "").rstrip(".").lower()
        if helo and helo not in t["names"]:
            t["names"].append(helo)
    return out


def merge_targets(servers: list[dict], extra: dict[str, dict]) -> list[dict]:
    """The registry's servers with the egress targets added (no duplicates);
    a server only the egress metrics know is appended."""
    merged = []
    seen = set()
    for srv in servers:
        srv = dict(srv, ips=list(srv.get("ips") or []), names=list(srv.get("names") or []))
        add = extra.get(srv["elpan_server_id"])
        if add:
            srv["ips"] += [a for a in add["ips"] if a not in srv["ips"]]
            srv["names"] += [n for n in add["names"] if n not in srv["names"]]
        merged.append(srv)
        seen.add(srv["elpan_server_id"])
    for sid, add in sorted(extra.items()):
        if sid not in seen:
            merged.append({"elpan_server_id": sid, "tier": add["tier"], "ips": add["ips"], "names": add["names"]})
    return merged


class Exporter:
    def __init__(self, lists_path: str, targets_path: str, resolver_host: str, interval: int, dqs_key: str,
                 vm_url: str = ""):
        self.vm_url = vm_url
        self.lists_path = lists_path
        self.targets_path = targets_path
        self.resolver_host = resolver_host
        self.interval = interval
        self.dqs_key = dqs_key
        self.text = "# no check round has finished yet\n"
        self.lock = threading.Lock()

    def resolver(self) -> dns.resolver.Resolver:
        r = dns.resolver.Resolver(configure=False)
        r.nameservers = [socket.gethostbyname(self.resolver_host)]
        r.timeout = 5
        r.lifetime = 12
        r.cache = None
        return r

    def round(self) -> None:
        started = time.time()
        lists = load_lists(self.lists_path, self.dqs_key)
        try:
            with open(self.targets_path) as f:
                servers = json.load(f)
        except FileNotFoundError:
            servers = []
        try:
            servers = merge_targets(servers, egress_targets(self.vm_url))
        except Exception as ex:  # the registry's targets are still checked
            log.warning("egress targets from %s: %s", self.vm_url, ex)
        resolver = self.resolver()
        listed_lines, listing_lines, error_lines, working_lines = [], [], [], []
        queries = errors = 0

        for lst in lists:
            if lst.test:
                name = query_name(lst.test, lst)
                r = lookup(resolver, name, lst) if name else Result(error="no test name")
                queries += 1
                ok = bool(r.listed) and not r.error
                if not ok:
                    log.warning("%s: test entry %s not listed (%s)", lst.name, lst.test, r.error or "no answer")
                working_lines.append(f'dnsbl_list_working{{list="{lst.name}",target_kind="{lst.kind}"}} {1 if ok else 0}\n')

        for srv in servers:
            sid, tier = srv["elpan_server_id"], srv.get("tier", "")
            for lst in lists:
                targets = srv["ips"] if lst.kind == "ip" else srv["names"]
                for target in targets:
                    name = query_name(target, lst)
                    if name is None:
                        continue
                    r = lookup(resolver, name, lst)
                    queries += 1
                    base = f'elpan_server_id="{sid}",tier="{tier}",target="{target}"'
                    listed_lines.append(
                        f'dnsbl_listed{{{base},target_kind="{lst.kind}",list="{lst.name}"}} {1 if r.listed else 0}\n')
                    error_lines.append(
                        f'dnsbl_check_error{{elpan_server_id="{sid}",target="{target}",list="{lst.name}"}} {1 if r.error else 0}\n')
                    if r.error:
                        errors += 1
                        log.warning("%s %s on %s: %s", sid, target, lst.name, r.error)
                    seen = set()
                    for code, l in r.listed:
                        if (l.listing, code) in seen:
                            continue
                        seen.add((l.listing, code))
                        log.info("%s %s LISTED on %s: %s (%s)", sid, target, lst.name, l.listing, code)
                        listing_lines.append(
                            f'dnsbl_listing{{{base},list="{lst.name}",listing="{l.listing}",'
                            f'severity="{l.severity}",code="{code}"}} 1\n')

        finished = time.time()
        text = "".join([
            "# HELP dnsbl_listed 1 when the target is on the list.\n# TYPE dnsbl_listed gauge\n", *listed_lines,
            "# HELP dnsbl_listing One series per listing while listed, with its severity.\n# TYPE dnsbl_listing gauge\n", *listing_lines,
            "# HELP dnsbl_check_error 1 when the list gave no usable answer for the target.\n# TYPE dnsbl_check_error gauge\n", *error_lines,
            "# HELP dnsbl_list_working 1 when the list's test entry answered as listed.\n# TYPE dnsbl_list_working gauge\n", *working_lines,
            "# HELP dnsbl_round_timestamp_seconds When the last check round finished.\n# TYPE dnsbl_round_timestamp_seconds gauge\n",
            f"dnsbl_round_timestamp_seconds {finished:.0f}\n",
            "# HELP dnsbl_round_duration_seconds How long the last check round took.\n# TYPE dnsbl_round_duration_seconds gauge\n",
            f"dnsbl_round_duration_seconds {finished - started:.3f}\n",
            "# HELP dnsbl_round_queries Queries in the last round.\n# TYPE dnsbl_round_queries gauge\n",
            f"dnsbl_round_queries {queries}\n",
        ])
        with self.lock:
            self.text = text
        log.info("round: %d servers, %d queries, %d errors, %d listings, %.1fs",
                 len(servers), queries, errors, len(listing_lines), finished - started)

    def loop(self) -> None:
        while True:
            try:
                self.round()
            except Exception:
                log.exception("check round failed")
            time.sleep(self.interval)

    def serve(self, port: int) -> None:
        exporter = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.split("?")[0] != "/metrics":
                    self.send_error(404)
                    return
                with exporter.lock:
                    body = exporter.text.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


def main() -> None:
    ap = argparse.ArgumentParser(prog="dnsbl-exporter")
    ap.add_argument("--lists", default="/etc/dnsbl/lists.yaml")
    ap.add_argument("--targets", default="/etc/dnsbl/generated/targets.json")
    ap.add_argument("--port", type=int, default=9142)
    ap.add_argument("--once", action="store_true", help="one round, print the metrics, exit")
    args = ap.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    exp = Exporter(args.lists, args.targets, os.environ.get("DNSBL_RESOLVER", "unbound"),
                   int(os.environ.get("DNSBL_INTERVAL", "1800")), os.environ.get("SPAMHAUS_DQS_KEY", ""),
                   os.environ.get("DNSBL_VM_URL", ""))
    if args.once:
        exp.round()
        print(exp.text, end="")
        return
    threading.Thread(target=exp.loop, daemon=True).start()
    exp.serve(args.port)


if __name__ == "__main__":
    main()
