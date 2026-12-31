#!/usr/bin/env python3

# This file is part of Elpan software.
#
# (c) PT Elpan Solusi Digital <https://elpan.io>
#
# For the full copyright and license information, please view the LICENSE file
# that was distributed with this source code.

"""Writes the Elpan dashboards (grafana/dashboards/*.json) from the
definitions below. Edit here and run it (python3 grafana/build.py, no
dependencies); the JSON is committed so the stack needs no build step.

The metric names are the telemetry contract's (elpan-issues plans/telemetry.md §5): hostmetrics under OTel names as
VictoriaMetrics translates them (system_filesystem_usage_bytes), the service
exporters' upstream names, elpan_* from the panel and the textfile scripts,
and this stack's own probe_* and dnsbl_*. Every series carries
elpan_server_id.
"""

from __future__ import annotations

import json
import os

DS = {"type": "prometheus", "uid": "victoriametrics"}
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboards")
# A regex match, so the same queries serve a board whose variable takes
# several servers (or All): there every query aggregates across them.
S = 'elpan_server_id=~"$server"'
# Alerts that leave every chart of a server without data: their bands go on
# every panel of a board with a server variable.
SERVER_DOWN = "ServerGone|AgentSilent"


class Board:
    def __init__(self, uid: str, title: str, description: str, server_var: bool = True, multi: bool = False, tags=(),
                 server_down: bool = True, registry: str = "elpan_fleet_registered", var_label: str = "Server"):
        """server_down: SERVER_DOWN's bands on every panel; off for a board
        of what this host sees from outside, which goes on without the agent.
        registry: the family that lists what the variable chooses from."""
        self.uid, self.title, self.description = uid, title, description
        self.server_var, self.multi, self.server_down = server_var, multi, server_down
        self.tags = ["elpan", *tags]
        self.registry, self.var_label = registry, var_label
        self.panels: list[dict] = []
        self.y = 0
        self.x = 0
        self.row_h = 0
        self.next_id = 1
        self.alerts: dict[str, list[int]] = {}
        # annotations of a board's own, beside the alert bands
        self.annotations: list[dict] = []

    def _place(self, w: int, h: int) -> dict:
        if self.x + w > 24:
            self.x = 0
            self.y += self.row_h
            self.row_h = 0
        pos = {"x": self.x, "y": self.y, "w": w, "h": h}
        self.x += w
        self.row_h = max(self.row_h, h)
        return pos

    def row(self, title: str) -> None:
        if self.x:
            self.x = 0
            self.y += self.row_h
            self.row_h = 0
        self.panels.append({"type": "row", "title": title, "id": self._id(), "collapsed": False,
                            "gridPos": {"x": 0, "y": self.y, "w": 24, "h": 1}, "panels": []})
        self.y += 1

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id

    def add(self, panel: dict, w: int, h: int, alerts: str = "") -> None:
        """alerts: the alerts whose firing bands this panel shows, an
        alertname regex or label matchers (alertname="ProbeFailed",probe="dns")."""
        panel["id"] = self._id()
        panel["gridPos"] = self._place(w, h)
        panel.setdefault("datasource", DS)
        self.panels.append(panel)
        if alerts:
            self.alerts.setdefault(alerts, []).append(panel["id"])

    def _annotation(self, alerts: str, ids: list[int] | None) -> dict:
        match = alerts if "=" in alerts else f'alertname=~"{alerts}"'
        a = {
            "name": "Alerts: " + (alerts if "=" in alerts else alerts.replace("|", ", ")),
            "datasource": DS, "enable": True, "hide": True, "iconColor": "red",
            "expr": f'ALERTS{{alertstate="firing",severity=~"page|ticket",{match}{"," + S if self.server_var else ""}}}',
            "titleFormat": "{{alertname}}", "textFormat": "{{elpan_server_id}} {{severity}}",
            "useValueForTime": False, "step": "1m",
        }
        if ids is not None:
            a["filter"] = {"exclude": False, "ids": ids}
        return a

    def json(self) -> dict:
        templating = []
        if self.server_var:
            templating.append({
                "name": "server", "label": self.var_label, "type": "query", "datasource": DS,
                "query": {"query": f"label_values({self.registry}, elpan_server_id)", "refId": "server"},
                "definition": f"label_values({self.registry}, elpan_server_id)",
                "refresh": 2, "sort": 1, "multi": self.multi, "includeAll": self.multi,
                **({"allValue": ".+", "current": {"text": "All", "value": "$__all"}} if self.multi else {}),
            })
        return {
            "uid": self.uid, "title": self.title, "description": self.description,
            "tags": self.tags, "timezone": "utc", "editable": False, "graphTooltip": 1,
            "schemaVersion": 39, "version": 1, "refresh": "1m",
            "time": {"from": "now-6h", "to": "now"},
            "templating": {"list": templating},
            "links": [{"type": "dashboards", "tags": ["elpan"], "asDropdown": True, "title": "Elpan",
                       "includeVars": True, "keepTime": True}],
            # A chart shows the bands of the alerts about what it plots, not
            # every alert of the server.
            "annotations": {"list": ([self._annotation(SERVER_DOWN, None)] if self.server_var and self.server_down else [])
                            + [self._annotation(a, ids) for a, ids in self.alerts.items()]
                            + self.annotations},
            "panels": self.panels,
        }


def q(expr: str, legend: str = "", ref: str = "A", instant: bool = False, table: bool = False) -> dict:
    t = {"expr": expr, "refId": ref, "legendFormat": legend or "__auto", "datasource": DS}
    if instant:
        t["instant"], t["range"] = True, False
    if table:
        t["format"] = "table"
    return t


def ts(title: str, targets: list[dict], unit: str = "short", stack: bool = False, desc: str = "",
       min0: bool = True, max_: float | None = None) -> dict:
    custom = {"lineWidth": 1, "fillOpacity": 20 if stack else 8, "showPoints": "never", "spanNulls": True}
    if stack:
        custom["stacking"] = {"mode": "normal", "group": "A"}
    defaults: dict = {"unit": unit, "custom": custom}
    if min0:
        defaults["min"] = 0
    if max_ is not None:
        defaults["max"] = max_
    return {"type": "timeseries", "title": title, "description": desc, "targets": targets,
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"legend": {"displayMode": "list", "placement": "bottom"},
                        "tooltip": {"mode": "multi", "sort": "desc"}}}


def stat(title: str, expr: str, unit: str = "short", desc: str = "", thresholds=None, mappings=None,
         decimals: int | None = None, color_mode: str = "background") -> dict:
    defaults: dict = {"unit": unit, "thresholds": {"mode": "absolute", "steps": thresholds or [{"color": "text", "value": None}]},
                      "mappings": mappings or []}
    if decimals is not None:
        defaults["decimals"] = decimals
    return {"type": "stat", "title": title, "description": desc, "targets": [q(expr, instant=True)],
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "colorMode": color_mode, "graphMode": "none", "textMode": "value", "justifyMode": "center"}}


def table(title: str, targets: list[dict], desc: str = "", transformations=None, overrides=None,
          sort=None, unit: str = "short") -> dict:
    return {"type": "table", "title": title, "description": desc, "targets": targets,
            "transformations": transformations or [],
            "fieldConfig": {"defaults": {"unit": unit, "custom": {"align": "auto", "cellOptions": {"type": "auto"}}},
                            "overrides": overrides or []},
            "options": {"showHeader": True, "cellHeight": "sm", "sortBy": sort or []}}


def text(title: str, content: str) -> dict:
    return {"type": "text", "title": title, "options": {"mode": "markdown", "content": content}, "datasource": None}


GREEN_RED = [{"color": "red", "value": None}, {"color": "green", "value": 1}]
UPDOWN = [{"type": "value", "options": {"0": {"text": "down", "color": "red"}, "1": {"text": "up", "color": "green"}}}]
LISTED = [{"type": "value", "options": {"0": {"text": "clear", "color": "green"}, "1": {"text": "LISTED", "color": "red"}}}]


def dnsbl_since(sel: str) -> str:
    """When each current listing began, as a timestamp: the last time the
    listing appeared after at least 15 minutes without it (a clear round
    lasts 30), to within the 10-minute step; else its first sample in the
    window. It reads only dnsbl_listing, whose series exist only while
    listed, so the 400-day window stays cheap. An exporter restart is shorter
    than the gap and does not reset it; a round in which the list answered
    with an error does. 400 days at a 10-minute step is under
    VictoriaMetrics' 100 000 points per subquery."""
    m = f"dnsbl_listing{{{sel}}}"
    return (f"((tlast_over_time((count_over_time({m}[10m]) unless count_over_time({m}[15m] offset 10m))[400d:10m]) "
            f"or tfirst_over_time({m}[400d])) and last_over_time({m}[35m]))")


DNSBL_SINCE_DESC = ("Since: when our checks first saw the current listing, after last seeing the target clear "
                    "(to within 10 minutes; a listing older than the stored history shows its first sample). "
                    "The lists do not say when they listed an address.")


def col(name: str, unit: str | None = None, mappings=None, thresholds=None, cell: str | None = None,
        decimals: int | None = None, width: int | None = None) -> dict:
    props = []
    if unit:
        props.append({"id": "unit", "value": unit})
    if mappings:
        props.append({"id": "mappings", "value": mappings})
    if thresholds:
        props.append({"id": "thresholds", "value": {"mode": "absolute", "steps": thresholds}})
    if cell:
        props.append({"id": "custom.cellOptions", "value": {"type": cell}})
    if decimals is not None:
        props.append({"id": "decimals", "value": decimals})
    if width:
        props.append({"id": "custom.width", "value": width})
    return {"matcher": {"id": "byName", "options": name}, "properties": props}


def joined(columns: list[tuple[str, str]], key: str = "elpan_server_id") -> tuple[list[dict], list[dict]]:
    """Instant table queries joined on one label; (title, expr) per column."""
    targets, rename = [], {}
    for i, (title, expr) in enumerate(columns):
        ref = chr(ord("A") + i)
        targets.append(q(expr, ref=ref, instant=True, table=True))
        rename[f"Value #{ref}"] = title
    transformations = [
        {"id": "joinByField", "options": {"byField": key, "mode": "outer"}},
        {"id": "filterFieldsByName", "options": {"include": {"pattern": "^(?!Time).*"}}},
        {"id": "organize", "options": {"renameByName": dict(rename, **{key: "Server"})}},
    ]
    return targets, transformations


# ---------------------------------------------------------------- Fleet
def fleet() -> Board:
    b = Board("elpan-fleet", "Fleet", "One row per registered server, worst first. The page that stays open on a screen.",
              server_var=False)
    b.add(stat("Servers registered", "count(elpan_fleet_registered)"), 4, 4)
    b.add(stat("Reporting", 'count(max by (elpan_server_id) (last_over_time(up{job="node"}[5m])) == 1) or vector(0)',
               thresholds=[{"color": "green", "value": None}]), 4, 4)
    b.add(stat("Alerts: page", 'count(last_over_time(ALERTS{alertstate="firing",severity="page"}[1m])) or vector(0)',
               thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}]), 4, 4)
    b.add(stat("Alerts: ticket", 'count(last_over_time(ALERTS{alertstate="firing",severity="ticket"}[1m])) or vector(0)',
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 4, 4)
    b.add({**stat("DNSBL listings", 'count(last_over_time(dnsbl_listing{severity!="info"}[35m])) or vector(0)',
                  thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}]),
           "links": [{"title": "DNSBL dashboard", "url": "/d/elpan-dnsbl/dnsbl?${__url_time_range}"}]}, 4, 4)
    b.add(stat("Panel versions", 'count(count by (service_version) (last_over_time(up{job="node",service_version!=""}[1h])))',
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 2}]), 4, 4)

    targets, tr = joined([
        ("Problems", 'count by (elpan_server_id) (last_over_time(ALERTS{alertstate="firing",severity=~"page|ticket",elpan_server_id!=""}[1m]))'),
        ("Tier", 'max by (elpan_server_id, tier) (elpan_fleet_registered)'),
        # 0 for a registered server that has pushed nothing
        ("Agent", 'max by (elpan_server_id) (last_over_time(up{job="node"}[5m])) '
                  'or max by (elpan_server_id) (elpan_fleet_registered) * 0'),
        ("Ping", 'max by (elpan_server_id) (last_over_time(probe_success{probe="icmp"}[3m]))'),
        ("Probes down", 'count by (elpan_server_id) (last_over_time(probe_success[3m]) == 0)'),
        ("DNSBL", 'count by (elpan_server_id) (last_over_time(dnsbl_listing{severity!="info"}[35m]))'),
        ("Load 5m", 'max by (elpan_server_id) (last_over_time(system_cpu_load_average_5m[5m]))'),
        ("Disk max", 'max by (elpan_server_id) (1 - last_over_time(system_filesystem_usage_bytes{state="free"}[5m]) '
                     '/ ignoring (state) sum without (state) (last_over_time(system_filesystem_usage_bytes[5m])))'),
        ("Deferred mail", 'sum by (elpan_server_id) (last_over_time(elpan_mail_queue_messages{queue="deferred"}[5m]))'),
        ("Failed msgs", 'sum by (elpan_server_id) (last_over_time(elpan_messenger_failed_messages[5m]))'),
        ("Cert days", 'min by (elpan_server_id) ((last_over_time(probe_ssl_earliest_cert_expiry[10m]) - time()) / 86400)'),
        ("Backup age", 'max by (elpan_server_id) (time() - last_over_time(elpan_backup_last_success_timestamp_seconds[10m]))'),
        ("Version", 'max by (elpan_server_id, service_version) (last_over_time(up{job="node"}[1h]))'),
    ])
    tr[2]["options"]["excludeByName"] = {"Value #B": True, "Value #M": True}
    tr[2]["options"]["renameByName"].update({"tier": "Tier", "service_version": "Version"})
    b.add(table("Servers", targets, desc="Worst first: sorted by firing page/ticket alerts.", transformations=tr,
                sort=[{"displayName": "Problems", "desc": True}], overrides=[
                    col("Problems", thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}],
                        cell="color-background", width=90),
                    col("Agent", mappings=UPDOWN, cell="color-background", width=80),
                    col("Ping", mappings=UPDOWN, cell="color-background", width=80),
                    col("Probes down", thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}],
                        cell="color-text", width=100),
                    col("DNSBL", thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}],
                        cell="color-text", width=70),
                    {"matcher": {"id": "byName", "options": "DNSBL"}, "properties": [
                        {"id": "links", "value": [{"title": "DNSBL dashboard",
                                                   "url": "/d/elpan-dnsbl/dnsbl?var-server=${__data.fields.Server}&${__url_time_range}"}]}]},
                    col("Load 5m", decimals=2),
                    col("Disk max", unit="percentunit", decimals=0,
                        thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 0.8},
                                    {"color": "red", "value": 0.9}], cell="color-text"),
                    col("Deferred mail", thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 200},
                                                     {"color": "red", "value": 2000}], cell="color-text"),
                    col("Failed msgs", thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}],
                        cell="color-text"),
                    col("Cert days", decimals=0, thresholds=[{"color": "red", "value": None}, {"color": "orange", "value": 3},
                                                             {"color": "green", "value": 14}], cell="color-text"),
                    col("Backup age", unit="s", thresholds=[{"color": "green", "value": None},
                                                            {"color": "red", "value": 36 * 3600}], cell="color-text"),
                    {"matcher": {"id": "byName", "options": "Server"}, "properties": [
                        {"id": "links", "value": [{"title": "Server dashboard",
                                                   "url": "/d/elpan-server/server?var-server=${__value.raw}&${__url_time_range}"}]}]},
                ]), 24, 12)

    b.row("Alerts")
    b.add(table("Firing", [q('last_over_time(ALERTS{alertstate="firing",severity=~"page|ticket"}[1m])', instant=True, table=True)],
                transformations=[{"id": "organize", "options": {
                    "excludeByName": {"Time": True, "Value": True, "__name__": True, "alertstate": True},
                    "indexByName": {"severity": 0, "alertname": 1, "elpan_server_id": 2}}}],
                sort=[{"displayName": "severity", "desc": False}]), 24, 8)
    b.row("Ingestion")
    b.add(ts("Gateway: datapoints per second",
             [q('sum(rate({__name__=~"otelcol_receiver_accepted_metric_points(_total)?"}[5m]))', "accepted"),
              q('sum(rate({__name__=~"otelcol_processor_filter_datapoints_filtered(_total)?"}[5m]))', "dropped", "B")],
             unit="ops", desc="What the gateway accepted, and what it dropped (identity mismatch, per-tenant labels)."), 12, 7,
          alerts="GatewayDroppedData|GatewayExportFailing")
    b.add(ts("Series pushed, by server", [q('count by (elpan_server_id) ({elpan_server_id!="",job!~"probe|dnsbl|central-.*"})',
                                            "{{elpan_server_id}}")],
             desc="The contract's arithmetic: a few thousand per server, flat as accounts grow."), 12, 7, alerts=SERVER_DOWN)
    return b


# --------------------------------------------------------------- Server
def server() -> Board:
    b = Board("elpan-server", "Server", "Everything about one server.")
    b.add(stat("Agent", f'max(last_over_time(up{{job="node",{S}}}[5m]))', mappings=UPDOWN, thresholds=GREEN_RED), 3, 4)
    b.add(stat("Ping", f'max(last_over_time(probe_success{{probe="icmp",{S}}}[3m]))', mappings=UPDOWN, thresholds=GREEN_RED), 3, 4)
    b.add(stat("Probes failing", f'count(last_over_time(probe_success{{{S}}}[3m]) == 0) or vector(0)',
               thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}]), 3, 4)
    b.add(stat("Failed units", f'count(last_over_time(node_systemd_unit_state{{state="failed",{S}}}[5m]) == 1) or vector(0)',
               thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}]), 3, 4)
    b.add(stat("Firing alerts", f'count(last_over_time(ALERTS{{alertstate="firing",severity=~"page|ticket",{S}}}[1m])) or vector(0)',
               thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}]), 3, 4)
    b.add({**stat("Version", f'max by (service_version) (last_over_time(up{{job="node",{S}}}[1h]))', color_mode="none"),
           "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}, "textMode": "name",
                       "colorMode": "none", "graphMode": "none"},
           "targets": [q(f'max by (service_version) (last_over_time(up{{job="node",{S}}}[1h]))', "{{service_version}}", instant=True)]}, 5, 4)
    b.add(stat("Uptime", f'max(last_over_time(system_uptime_seconds{{{S}}}[5m]))', unit="s",
               color_mode="none", decimals=0), 4, 4)

    b.row("Host")
    b.add(ts("CPU", [q(f'sum by (state) (rate(system_cpu_time_seconds_total{{{S},state!="idle"}}[5m])) '
                       f'/ scalar(count(count by (cpu) (system_cpu_time_seconds_total{{{S}}})))', "{{state}}")],
             unit="percentunit", stack=True, max_=1), 8, 8)
    b.add(ts("Load", [q(f'system_cpu_load_average_1m{{{S}}}', "1m"), q(f'system_cpu_load_average_5m{{{S}}}', "5m", "B"),
                      q(f'system_cpu_load_average_15m{{{S}}}', "15m", "C")]), 8, 8)
    b.add(ts("Memory", [q(f'sum by (state) (system_memory_usage_bytes{{{S}}})', "{{state}}")], unit="bytes", stack=True), 8, 8)
    b.add(ts("Filesystem used", [q(f'1 - system_filesystem_usage_bytes{{state="free",{S}}} / ignoring (state) '
                                   f'sum without (state) (system_filesystem_usage_bytes{{{S}}})', "{{mountpoint}}")],
             unit="percentunit", max_=1), 8, 8, alerts="DiskFillingUp|DiskAlmostFull")
    b.add(ts("Disk I/O", [q(f'sum by (device, direction) (rate(system_disk_io_bytes_total{{{S}}}[5m]))', "{{device}} {{direction}}")],
             unit="Bps"), 8, 8)
    b.add(ts("Paging / swap", [q(f'sum by (state) (system_paging_usage_bytes{{{S}}})', "{{state}}")], unit="bytes", stack=True), 8, 8)
    b.add(ts("Pressure: time waiting", [
        q(f'rate(node_pressure_cpu_waiting_seconds_total{{{S}}}[5m])', "cpu"),
        q(f'rate(node_pressure_memory_waiting_seconds_total{{{S}}}[5m])', "memory", "B"),
        q(f'rate(node_pressure_io_waiting_seconds_total{{{S}}}[5m])', "io", "C")], unit="percentunit"), 8, 8)
    b.add(ts("Network", [q(f'sum by (device) (rate(node_network_receive_bytes_total{{{S},device!~"lo|veth.*"}}[5m]))', "{{device}} in"),
                         q(f'-sum by (device) (rate(node_network_transmit_bytes_total{{{S},device!~"lo|veth.*"}}[5m]))', "{{device}} out", "B")],
             unit="Bps", min0=False), 8, 8)
    b.add(ts("OOM kills and processes", [q(f'increase(node_vmstat_oom_kill{{{S}}}[1h])', "OOM kills / h"),
                                         q(f'sum by (state) (node_processes_state{{{S}}})', "processes {{state}}", "B")]), 8, 8,
          alerts="OomKills")

    b.row("Units and containers")
    b.add(table("Failed units", [q(f'last_over_time(node_systemd_unit_state{{state="failed",{S}}}[5m]) == 1', instant=True, table=True)],
                transformations=[{"id": "filterFieldsByName", "options": {"include": {"names": ["name", "type"]}}}]), 8, 8)
    b.add(table("Container health", [q(f'last_over_time(elpan_podman_container_healthy{{{S}}}[5m])', instant=True, table=True)],
                transformations=[{"id": "filterFieldsByName", "options": {"include": {"names": ["container", "Value"]}}},
                                 {"id": "organize", "options": {"renameByName": {"Value": "Healthy"}}}],
                overrides=[col("Healthy", mappings=[{"type": "value", "options": {
                    "0": {"text": "unhealthy", "color": "red"}, "1": {"text": "healthy", "color": "green"}}}],
                    cell="color-background")]), 8, 8)
    b.add(table("Scrape jobs (up)", [q(f'max by (job) (last_over_time(up{{{S}}}[5m]))', instant=True, table=True)],
                transformations=[{"id": "filterFieldsByName", "options": {"include": {"names": ["job", "Value"]}}},
                                 {"id": "organize", "options": {"renameByName": {"Value": "Up"}}}],
                overrides=[col("Up", mappings=UPDOWN, cell="color-background")]), 8, 8)
    b.add(ts("Journal: share of its budget", [q(f'elpan_journal_disk_bytes{{{S}}} / on (elpan_server_id) elpan_journal_budget_bytes{{{S}}}', "journal")],
             unit="percentunit", max_=1), 8, 7)
    b.add(ts("Journal: history kept", [q(f'time() - elpan_journal_oldest_entry_timestamp_seconds{{{S}}}', "oldest entry")],
             unit="s", desc="Age of the oldest entry in the persistent system journal (JournalHistoryShort)."), 8, 7,
          alerts="JournalHistoryShort")
    b.add(ts("Mail logger dead letters", [q(f'elpan_mail_logger_dead_letters{{{S}}}', "{{stream}}")]), 8, 7,
          alerts="MailLoggerDeadLetters")
    b.add(ts("OS updates pending", [q(f'elpan_os_updates_pending{{{S}}}', "all"),
                                    q(f'elpan_os_security_updates_pending{{{S}}}', "security", "B")]), 12, 7,
          alerts="SecurityUpdatesPending")
    b.add(ts("Kernel reboot and update check", [q(f'time() - elpan_kernel_pending_since_timestamp_seconds{{{S}}}', "newer kernel waiting"),
                                                q(f'time() - (elpan_os_updates_last_check_timestamp_seconds{{{S}}} > 0)', "since last update check", "B")],
             unit="s", desc="How long a newer kernel has waited for a reboot (absent when none does, and in containers), and the age of the last successful update check."), 12, 7,
          alerts="KernelRebootPending|UpdateCheckFailing")

    b.row("From outside")
    b.add(table("Probes", [q(f'last_over_time(probe_success{{{S}}}[3m])', instant=True, table=True, ref="A"),
                           q(f'last_over_time(probe_duration_seconds{{{S}}}[3m])', instant=True, table=True, ref="B"),
                           q(f'(last_over_time(probe_ssl_earliest_cert_expiry{{{S}}}[10m]) - time()) / 86400', instant=True, table=True, ref="C")],
                transformations=[{"id": "joinByField", "options": {"byField": "instance", "mode": "outer"}},
                                 {"id": "filterFieldsByName", "options": {"include": {"pattern": "^(instance|probe 1|module 1|Value #.)$"}}},
                                 {"id": "organize", "options": {"renameByName": {"probe 1": "Probe", "module 1": "Module", "instance": "Target",
                                                                                 "Value #A": "Up", "Value #B": "Duration", "Value #C": "Cert days"},
                                                                "indexByName": {"probe 1": 0, "instance": 1}}}],
                overrides=[col("Up", mappings=UPDOWN, cell="color-background"), col("Duration", unit="s"),
                           col("Cert days", decimals=0, thresholds=[{"color": "red", "value": None}, {"color": "orange", "value": 3},
                                                                    {"color": "green", "value": 14}], cell="color-text")]), 12, 10)
    b.add({**table("DNSBL", [q(f'last_over_time(dnsbl_listed{{{S}}}[35m])', instant=True, table=True, ref="A"),
                             q(f'{dnsbl_since(S)} * 1000', instant=True, table=True, ref="B")],
                   desc=DNSBL_SINCE_DESC,
                   transformations=[{"id": "merge", "options": {}},
                                    {"id": "filterFieldsByName", "options": {"include": {
                                        "names": ["target_kind", "target", "list", "Value #A", "listing", "Value #B"]}}},
                                    {"id": "organize", "options": {"renameByName": {"target_kind": "Kind", "target": "Target", "list": "List",
                                                                                    "Value #A": "Listed", "listing": "Listing",
                                                                                    "Value #B": "Since"},
                                                                   "indexByName": {"target_kind": 0, "target": 1, "list": 2, "Value #A": 3,
                                                                                   "listing": 4, "Value #B": 5}}}],
                   overrides=[col("Listed", mappings=LISTED, cell="color-background", width=80), col("Kind", width=70),
                              col("Since", unit="dateTimeAsIso")],
                   sort=[{"displayName": "Listed", "desc": True}]),
           "links": [{"title": "DNSBL dashboard", "url": "/d/elpan-dnsbl/dnsbl?var-server=${server}&${__url_time_range}"}]}, 12, 10)
    b.add(ts("Probe duration", [q(f'probe_duration_seconds{{{S}}}', "{{probe}}")], unit="s"), 24, 7, alerts="ProbeFailed")

    b.row("User databases")
    b.add(ts("Tenant connections", [q(f'max by (userdb_instance) (userdb_connections{{{S}}})', "{{userdb_instance}}"),
                                    q(f'max by (userdb_instance) (userdb_connections_limit{{{S}}})', "{{userdb_instance}} limit", "B")],
             desc="The tenants' client connections on each userdb instance, and how many they share (the admin's reserved slots apart)."),
          6, 8, alerts="UserdbConnectionsRefused|UserdbConnectionsHigh")
    b.add(ts("Connections refused", [q(f'sum by (userdb_instance) (increase(mysql_connection_errors_total{{job="mariadb-userdb",error="max_connections",{S}}}[5m]))',
                                       "{{userdb_instance}}")],
             desc="MariaDB's refusals for max_connections, per 5 min. PostgreSQL counts none: there the connections reaching their limit is the sign."),
          6, 8, alerts="UserdbConnectionsRefused")
    b.add(ts("Oldest running statement", [q(f'max by (userdb_instance) (userdb_statement_oldest_seconds{{{S}}})', "{{userdb_instance}}")],
             unit="s", desc="How long the oldest running statement of a tenant has run."), 6, 8, alerts="UserdbLongQuery")
    b.add(ts("Statements waiting for a lock", [q(f'max by (userdb_instance) (userdb_lock_waiters{{{S}}})', "{{userdb_instance}}")]),
          6, 8, alerts="UserdbLockWaiters")

    b.row("Panel")
    b.add(ts("Messenger streams", [q(f'elpan_messenger_stream_length{{{S}}}', "{{transport}} length"),
                                   q(f'elpan_messenger_stream_pending{{{S}}}', "{{transport}} pending", "B"),
                                   q(f'sum(elpan_messenger_failed_messages{{{S}}})', "failed", "C")]), 8, 8,
          alerts="MessengerFailed|MessengerBacklog")
    b.add(ts("Mail queue", [q(f'elpan_mail_queue_messages{{{S}}}', "{{mta}} {{queue}}")]), 8, 8, alerts="MailDeferredGrowing")
    b.add(ts("Failed sign-ins (10 min window)", [q(f'elpan_auth_login_failures_recent{{{S}}}', "{{method}}")]), 8, 8,
          alerts="AuthBruteForce")
    return b


# ------------------------------------------------------- Panel internals
def panel_internals() -> Board:
    b = Board("elpan-panel", "Panel internals",
              "The panel's own state (its /metrics): messenger, workers, scheduler, the configuration transformers, deploys, FrankenPHP. "
              "Several servers or All: counts are summed, ages and durations are the worst.", multi=True)
    b.add(stat("Failed messages", f'sum(last_over_time(elpan_messenger_failed_messages{{{S}}}[5m])) or vector(0)',
               thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}]), 4, 4)
    b.add(stat("Stale worker pools", f'sum(last_over_time(elpan_worker_stale{{{S}}}[5m])) or vector(0)',
               thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}]), 4, 4)
    b.add(stat("Deploy tasks pending", f'sum(last_over_time(elpan_deploy_tasks_pending{{{S}}}[5m]))',
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 4, 4)
    b.add(stat("Migrations pending", f'sum(last_over_time(elpan_migrations_pending{{{S}}}[5m]))',
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 4, 4)
    b.add(stat("DNS publications pending", f'sum(last_over_time(elpan_dns_publications_pending{{{S}}}[5m]))',
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 4, 4)
    b.add(stat("/metrics providers", f'max(sum by (elpan_server_id) (last_over_time(elpan_metrics_provider_duration_seconds{{{S}}}[5m])))', unit="s",
               desc="Time the panel spent in its metrics providers on the last scrape (a scrape takes one of FrankenPHP's PHP threads).",
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 0.05}, {"color": "red", "value": 0.2}]), 4, 4)

    b.row("Messenger")
    b.add(ts("Stream length", [q(f'sum by (transport) (elpan_messenger_stream_length{{{S}}})', "{{transport}}")]), 8, 8,
          alerts="MessengerBacklog")
    b.add(ts("Pending (delivered, not acknowledged)", [q(f'sum by (transport) (elpan_messenger_stream_pending{{{S}}})', "{{transport}}")]), 8, 8)
    b.add(ts("Failed transport, by message class", [q(f'sum by (class) (elpan_messenger_failed_messages{{{S}}})', "{{class}}")], stack=True), 8, 8,
          alerts="MessengerFailed")
    b.add(ts("Worker pools stale", [q(f'max by (pool) (elpan_worker_stale{{{S}}})', "{{pool}}")], max_=1), 12, 7, alerts="WorkerStale")
    b.add(table("Scheduler: last success", [q(f'max by (task) (time() - last_over_time(elpan_scheduler_task_last_success_timestamp_seconds{{{S}}}[10m]))',
                                              instant=True, table=True)],
                transformations=[{"id": "filterFieldsByName", "options": {"include": {"names": ["task", "Value"]}}},
                                 {"id": "organize", "options": {"renameByName": {"Value": "Since last success"}}}],
                overrides=[col("Since last success", unit="s")], sort=[{"displayName": "Since last success", "desc": True}]), 12, 7)

    b.add(table("Metrics providers", [q(f'min by (provider) (last_over_time(elpan_metrics_provider_up{{{S}}}[5m]))', instant=True, table=True, ref="A"),
                                       q(f'max by (provider) (last_over_time(elpan_metrics_provider_duration_seconds{{{S}}}[5m]))', instant=True, table=True, ref="B")],
                transformations=[{"id": "joinByField", "options": {"byField": "provider", "mode": "outer"}},
                                 {"id": "filterFieldsByName", "options": {"include": {"names": ["provider", "Value #A", "Value #B"]}}},
                                 {"id": "organize", "options": {"renameByName": {"Value #A": "Up", "Value #B": "Duration"}}}],
                overrides=[col("Up", mappings=UPDOWN, cell="color-background"), col("Duration", unit="s")]), 12, 8)
    b.add(table("Scheduler: late tasks", [q(f'max by (task) (time() - last_over_time(elpan_scheduler_task_next_run_timestamp_seconds{{{S}}}[10m]))',
                                            instant=True, table=True)],
                desc="How long past its next planned run each task is; negative is on time.",
                transformations=[{"id": "filterFieldsByName", "options": {"include": {"names": ["task", "Value"]}}},
                                 {"id": "organize", "options": {"renameByName": {"Value": "Late by"}}}],
                overrides=[col("Late by", unit="s", thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 3600}],
                               cell="color-text")], sort=[{"displayName": "Late by", "desc": True}]), 12, 8)

    # The confgen transformers, one row per server and consumer (its package)
    by = "max by (elpan_server_id, consumer)"
    b.add(table("Configuration", [
        q(f'{by} (4 * last_over_time(elpan_confgen_report_missing{{{S}}}[5m]), '
          f'3 * last_over_time(elpan_confgen_last_run_failed{{{S}}}[5m]), '
          f'2 * last_over_time(elpan_confgen_behind{{{S}}}[5m]), '
          f'last_over_time(elpan_confgen_waiting{{{S}}}[5m]))', instant=True, table=True, ref="A"),
        q(f'{by} (time() - last_over_time(elpan_confgen_last_run_timestamp_seconds{{{S}}}[5m]))', instant=True, table=True, ref="B"),
        q(f'{by} (time() - last_over_time(elpan_confgen_last_success_timestamp_seconds{{{S}}}[5m]))', instant=True, table=True, ref="C"),
        q(f'sum by (elpan_server_id, consumer) (last_over_time(elpan_confgen_refused_objects{{{S}}}[5m]))', instant=True, table=True, ref="D")],
        desc="The configuration transformers, by consumer package, from their reports. State, worst first: no report, failed (it "
             "keeps its last good configuration), behind (a kind the panel changed over 2 minutes ago not applied yet), waiting "
             "(for the panel to write a kind it reads), ok. A transformer runs only when something it reads changed, so an old "
             "last run is normal. Refused: objects it refused, which keep their last good configuration. On the server: "
             "elpanctl intent status.",
        transformations=[{"id": "merge", "options": {}},
                         {"id": "filterFieldsByName", "options": {"include": {
                             "names": ["elpan_server_id", "consumer", "Value #A", "Value #B", "Value #C", "Value #D"]}}},
                         {"id": "organize", "options": {"renameByName": {"elpan_server_id": "Server", "consumer": "Consumer",
                                                                         "Value #A": "State", "Value #B": "Last run",
                                                                         "Value #C": "Last success", "Value #D": "Refused"},
                                                        "indexByName": {"elpan_server_id": 0, "consumer": 1, "Value #A": 2,
                                                                        "Value #B": 3, "Value #C": 4, "Value #D": 5}}}],
        overrides=[col("State", cell="color-background", mappings=[{"type": "value", "options": {
                       "0": {"text": "ok", "color": "green"}, "1": {"text": "waiting", "color": "blue"},
                       "2": {"text": "behind", "color": "orange"}, "3": {"text": "FAILED", "color": "red"},
                       "4": {"text": "no report", "color": "red"}}}]),
                   col("Last run", unit="s"), col("Last success", unit="s"),
                   col("Refused", decimals=0, thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
                       cell="color-text")],
        sort=[{"displayName": "State", "desc": True}]), 24, 10)

    b.row("Webhooks")
    b.add(ts("Deliveries pending or in flight", [q(f'sum by (audience) (elpan_outbound_pending{{{S}}})', "{{audience}}")]), 8, 7,
          alerts="OutboundBacklogGrowing")
    b.add(ts("Deliveries settled in the last hour", [q(f'sum by (outcome) (elpan_outbound_deliveries_recent{{{S}}})', "{{outcome}}")],
             stack=True), 8, 7)
    b.add(ts("Skipped (backlog full) and disabled endpoints", [q(f'sum by (audience) (elpan_outbound_dropped_recent{{{S}}})', "skipped {{audience}}"),
                                                                q(f'sum(elpan_outbound_subscribers_disabled{{{S}}})', "endpoints disabled", "B")],
             desc="Skipped: deliveries not created in the last hour because an account was over its backlog cap; its owner is mailed once a day."),
          8, 7)

    b.row("FrankenPHP")
    b.add(ts("PHP threads", [q(f'sum(frankenphp_busy_threads{{{S}}})', "busy"), q(f'sum(frankenphp_total_threads{{{S}}})', "total", "B"),
                             q(f'sum(frankenphp_queue_depth{{{S}}})', "queued requests", "C")]), 6, 8, alerts="PanelSaturated")
    b.add(ts("Open file descriptors", [q(f'max(process_open_fds{{job="panel-web",{S}}})', "open")],
             desc="FrankenPHP's own. Past 1024 (FD_SETSIZE) PHP can no longer read a privhelper's output."),
          6, 8, alerts="PanelFdsNearSelectLimit")
    b.add(ts("Requests by site", [q(f'sum by (server) (rate(caddy_http_requests_total{{{S}}}[5m]))', "{{server}}")], unit="reqps"), 6, 8)
    b.add(ts("Request duration p95, by site", [q(f'histogram_quantile(0.95, sum by (server, le) '
                                                 f'(rate(caddy_http_request_duration_seconds_bucket{{{S}}}[5m])))', "{{server}}")], unit="s"), 6, 8)

    b.row("Capacity")
    b.add(ts("Accounts", [q(f'sum by (status) (elpan_accounts{{{S}}})', "{{status}}")], stack=True), 8, 7)
    b.add(ts("Hosts and domain users", [q(f'sum(elpan_hosts{{{S}}})', "hosts"), q(f'sum(elpan_domain_users{{{S}}})', "domain users", "B")]), 8, 7)
    b.add(ts("Fullest account (storage)", [q(f'max(elpan_account_storage_bytes_ratio_max{{{S}}})', "max ratio")], unit="percentunit"), 8, 7)
    b.add(ts("Web applications", [q(f'sum(elpan_webapp_outdated{{{S}}})', "outdated"),
                                  q(f'sum by (severity) (elpan_webapp_with_advisory{{{S}}})', "advisory {{severity}}", "B"),
                                  q(f'sum(elpan_webapp_remediation_failed{{{S}}})', "remediation failed", "C")]), 12, 7)
    b.add(ts("DNS backend errors unresolved", [q(f'sum by (backend) (elpan_dns_backend_errors_unresolved{{{S}}})', "{{backend}}")]), 12, 7,
          alerts="DnsNotPublished")
    return b


# ----------------------------------------------- Backups & certificates
def backups_certs() -> Board:
    b = Board("elpan-backups-certs", "Backups & certificates",
              "Fleet-wide: age of the last successful backup per asset type; certificates by days to expiry.", server_var=False)
    b.add(table("Last successful backup", [q('time() - last_over_time(elpan_backup_last_success_timestamp_seconds[10m])', instant=True, table=True, ref="A"),
                                           q('last_over_time(elpan_backup_last_run_failed[10m])', instant=True, table=True, ref="B")],
                transformations=[{"id": "merge", "options": {}},
                                 {"id": "filterFieldsByName", "options": {"include": {"names": ["elpan_server_id", "asset_type", "Value #A", "Value #B"]}}},
                                 {"id": "organize", "options": {"renameByName": {"elpan_server_id": "Server", "asset_type": "Asset",
                                                                                 "Value #A": "Age", "Value #B": "Last run failed"}}}],
                overrides=[col("Age", unit="s", thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 36 * 3600},
                                                             {"color": "red", "value": 3 * 86400}], cell="color-background"),
                           col("Last run failed", mappings=[{"type": "value", "options": {"0": {"text": "no", "color": "green"},
                                                                                         "1": {"text": "FAILED", "color": "red"}}}],
                               cell="color-text")],
                sort=[{"displayName": "Age", "desc": True}]), 12, 12)
    b.add(table("Certificates, soonest first", [q('(last_over_time(elpan_certificate_expiry_seconds[10m]) - time()) / 86400', instant=True, table=True)],
                transformations=[{"id": "filterFieldsByName", "options": {"include": {"names": ["elpan_server_id", "host", "Value"]}}},
                                 {"id": "organize", "options": {"renameByName": {"elpan_server_id": "Server", "host": "Host", "Value": "Days left"}}}],
                overrides=[col("Days left", decimals=1, thresholds=[{"color": "red", "value": None}, {"color": "orange", "value": 3},
                                                                    {"color": "yellow", "value": 14}, {"color": "green", "value": 30}],
                               cell="color-background")],
                sort=[{"displayName": "Days left", "desc": False}]), 12, 12)
    b.add(table("Certificates seen by the probes", [q('(last_over_time(probe_ssl_earliest_cert_expiry[10m]) - time()) / 86400', instant=True, table=True)],
                transformations=[{"id": "filterFieldsByName", "options": {"include": {"names": ["elpan_server_id", "probe", "instance", "Value"]}}},
                                 {"id": "organize", "options": {"renameByName": {"elpan_server_id": "Server", "probe": "Probe",
                                                                                 "instance": "Target", "Value": "Days left"}}}],
                overrides=[col("Days left", decimals=1, thresholds=[{"color": "red", "value": None}, {"color": "orange", "value": 3},
                                                                    {"color": "yellow", "value": 14}, {"color": "green", "value": 30}],
                               cell="color-background")],
                sort=[{"displayName": "Days left", "desc": False}]), 12, 12)
    b.add(stat("Certificate provisioning failures (fleet)", 'sum(last_over_time(elpan_certificate_provisioning_failures[10m])) or vector(0)',
               thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}]), 12, 4)
    return b


# ------------------------------------------------------------- Versions
def versions() -> Board:
    b = Board("elpan-versions", "Versions", "service.version across the fleet: who is behind.", server_var=False)
    b.add(table("Panel version per server", [q('max by (elpan_server_id, service_version) (last_over_time(up{job="node"}[1h]))',
                                               instant=True, table=True)],
                transformations=[{"id": "filterFieldsByName", "options": {"include": {"names": ["elpan_server_id", "service_version"]}}},
                                 {"id": "organize", "options": {"renameByName": {"elpan_server_id": "Server", "service_version": "Version"}}}],
                sort=[{"displayName": "Version", "desc": False}]), 12, 12)
    b.add(table("Servers per version", [q('count by (service_version) (max by (elpan_server_id, service_version) (last_over_time(up{job="node"}[1h])))',
                                          instant=True, table=True)],
                transformations=[{"id": "filterFieldsByName", "options": {"include": {"names": ["service_version", "Value"]}}},
                                 {"id": "organize", "options": {"renameByName": {"service_version": "Version", "Value": "Servers"}}}]), 12, 12)
    b.add(ts("Versions over time", [q('count by (service_version) (max by (elpan_server_id, service_version) (up{job="node"}))', "{{service_version}}")],
             stack=True), 24, 8)
    return b


# ----------------------------------------------------------- Mail, DNSBL
def dnsbl_matrix(title: str, kind: str, row_title: str, desc: str = "") -> dict:
    """Targets of one kind against the lists of that kind; 2 is a check error.
    A row is the target and its server, so several servers share a matrix."""
    expr = (f'label_join(last_over_time(dnsbl_listed{{{S},target_kind="{kind}"}}[35m]) '
            f'+ on (elpan_server_id, target, list) 2 * last_over_time(dnsbl_check_error{{{S}}}[35m]), '
            f'"row", " · ", "target", "elpan_server_id")')
    return table(title, [q(expr, instant=True, table=True)], desc=desc,
                 transformations=[{"id": "filterFieldsByName", "options": {"include": {"names": ["row", "list", "Value"]}}},
                                  {"id": "groupingToMatrix", "options": {"columnField": "list", "rowField": "row", "valueField": "Value",
                                                                        "emptyValue": "null"}},
                                  {"id": "organize", "options": {"renameByName": {"row\\list": row_title}}}],
                 sort=[{"displayName": row_title, "desc": False}],
                 overrides=[col(row_title, width=300), {"matcher": {"id": "byType", "options": "number"}, "properties": [
                     {"id": "mappings", "value": [
                         {"type": "value", "options": {"0": {"text": "clear", "color": "green"},
                                                       "1": {"text": "LISTED", "color": "red"},
                                                       "2": {"text": "error", "color": "orange"}}},
                         {"type": "special", "options": {"match": "null", "result": {"text": "n/a", "color": "transparent"}}}]},
                     {"id": "custom.cellOptions", "value": {"type": "color-background"}}]}])


def mail() -> Board:
    b = Board("elpan-mail", "Mail", "Queues, rspamd, Postfix and Dovecot, and how the blocklists see the server. "
              "Several servers or All: counts and rates are summed.", multi=True)
    b.add(ts("Mail queue", [q(f'sum by (mta, queue) (elpan_mail_queue_messages{{{S}}})', "{{mta}} {{queue}}")]), 8, 8,
          alerts="MailDeferredGrowing")
    b.add(ts("Relay spool", [q(f'sum(elpan_mail_relay_spool_messages{{{S}}})', "spool")]), 8, 8)
    b.add(ts("rspamd actions", [q(f'sum by (job, type) (rate(rspamd_actions_total{{{S}}}[5m]))', "{{job}} {{type}}")],
             unit="ops", stack=True), 8, 8)
    b.add(ts("Postfix queues", [q(f'sum by (job, queue) (postfix_showq_queue_depth{{{S},queue!="maildrop"}})', "{{job}} {{queue}}")]), 8, 8)
    b.add(ts("Postfix: smtpd connections and rejections", [
        q(f'sum by (job) (rate(postfix_smtpd_connects_total{{{S}}}[5m]))', "{{job}} connects"),
        q(f'sum by (job) (rate(postfix_smtpd_messages_rejected_total{{{S}}}[5m]))', "{{job}} rejected", "B"),
        q(f'sum by (job) (rate(postfix_smtpd_sasl_authentication_failures_total{{{S}}}[5m]))', "{{job}} SASL failures", "C")], unit="ops"), 8, 8)
    b.add(ts("Postfix: delivery trouble", [
        q(f'sum by (job) (rate(postfix_smtp_status_deferred_total{{{S}}}[5m]))', "{{job}} deferred"),
        q(f'sum by (job) (rate(postfix_bounce_non_delivery_notification_total{{{S}}}[5m]))', "{{job}} bounces", "B"),
        q(f'sum by (job) (rate(postfix_smtp_connection_timed_out_total{{{S}}}[5m]))', "{{job}} timeouts", "C")], unit="ops"), 8, 8)
    b.add(ts("Dovecot", [q(f'sum by (success) (rate(dovecot_auth_requests_count_total{{{S}}}[5m]))', "auth success={{success}}"),
                         q(f'sum by (tagged_reply_state) (rate(dovecot_imap_commands_count_total{{{S}}}[5m]))', "IMAP {{tagged_reply_state}}", "B"),
                         q(f'sum(rate(dovecot_mail_deliveries_total{{{S}}}[5m]))', "deliveries", "C")], unit="ops"), 8, 8)
    b.add(ts("rspamd scan time", [q(f'max by (job) (rspamd_scan_time_average{{{S}}})', "{{job}}")], unit="s",
             desc="Several servers: the slowest."), 8, 8)
    b.add(ts("Delivery processes", [
        q(f'max(elpan_dovecot_processes{{{S},service="lmtp"}})', "in use"),
        q(f'min(elpan_dovecot_process_limit{{{S},service="lmtp"}})', "limit", "B")],
             desc="Dovecot's LMTP processes: a delivery that hangs keeps one, and at the limit nobody gets mail. "
                  "Several servers: the fullest."), 8, 8, alerts="MailDeliveryProcessesHigh")
    b.row("Blocklists")
    b.add(dnsbl_matrix("DNSBL: addresses against the IP lists", "ip", "Address",
                       "An IPv6 address against a list that takes only IPv4 shows n/a."), 18, 8)
    b.add(dnsbl_working("IP lists working", "ip"), 6, 8)
    b.add(dnsbl_matrix("DNSBL: names against the domain lists", "domain", "Name"), 18, 8)
    b.add(dnsbl_working("Domain lists working", "domain"), 6, 8)
    b.add(ts("Listings over time", [q(f'sum by (target, list, listing) (dnsbl_listing{{{S}}})', "{{target}} {{list}} {{listing}}")],
             stack=True, desc="Since when: the first point of each series."), 24, 7, alerts="DnsblListed")
    return b


def dnsbl_working(title: str, kind: str) -> dict:
    """Whether each list of one kind still lists its own test entry."""
    return table(title, [q(f'last_over_time(dnsbl_list_working{{target_kind="{kind}"}}[35m])', instant=True, table=True)],
                 desc="The list's test entry answered as listed. BLIND: the list stopped answering us, and its clear cells mean nothing.",
                 transformations=[{"id": "filterFieldsByName", "options": {"include": {"names": ["list", "Value"]}}},
                                  {"id": "organize", "options": {"renameByName": {"list": "List", "Value": "Working"}}}],
                 sort=[{"displayName": "List", "desc": False}],
                 overrides=[col("List", width=110),
                            col("Working", mappings=[{"type": "value", "options": {"0": {"text": "BLIND", "color": "red"},
                                                                                   "1": {"text": "ok", "color": "green"}}}],
                                cell="color-background", width=70)])


SERVER_LINK = {"id": "links", "value": [{"title": "Server dashboard",
                                         "url": "/d/elpan-server/server?var-server=${__value.raw}&${__url_time_range}"}]}


def dnsbl() -> Board:
    b = Board("elpan-dnsbl", "DNSBL", "How the blocklists see every server: what is listed now and since when, "
              "every address and name against every list, and whether the lists still answer us. "
              "Checked every 30 minutes from this host (dnsbl/lists.yaml).", multi=True, server_down=False)
    red = [{"color": "green", "value": None}, {"color": "red", "value": 1}]
    b.add(stat("Servers", f'count(count by (elpan_server_id) (last_over_time(dnsbl_listed{{{S}}}[35m]))) or vector(0)'), 3, 4)
    b.add(stat("Listed", f'count(count by (elpan_server_id) (last_over_time(dnsbl_listing{{{S},severity!="info"}}[35m]))) or vector(0)',
               desc="Servers on a list with a listing of severity page or ticket.", thresholds=red), 3, 4)
    b.add(stat("Page", f'count(last_over_time(dnsbl_listing{{{S},severity="page"}}[35m])) or vector(0)',
               desc="Listings of severity page (DnsblListed pages).", thresholds=red), 3, 4)
    b.add(stat("Ticket", f'count(last_over_time(dnsbl_listing{{{S},severity="ticket"}}[35m])) or vector(0)',
               desc="Listings of severity ticket, such as Spamhaus PBL (the provider's range policy).",
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 3, 4)
    b.add(stat("Info", f'count(last_over_time(dnsbl_listing{{{S},severity="info"}}[35m])) or vector(0)',
               desc="Listings of severity info: shown, never alerted on (UCEPROTECT level 1).",
               thresholds=[{"color": "green", "value": None}, {"color": "blue", "value": 1}]), 3, 4)
    b.add(stat("Errors", f'count(last_over_time(dnsbl_check_error{{{S}}}[35m]) == 1) or vector(0)',
               desc="Target and list pairs the last round got no usable answer for: unknown, not clear.",
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 3, 4)
    b.add(stat("Blind lists", 'count(last_over_time(dnsbl_list_working[35m]) == 0) or vector(0)',
               desc="Lists that no longer list their own test entry: their clear answers mean nothing.", thresholds=red), 3, 4)
    b.add(stat("Last round", 'time() - max(dnsbl_round_timestamp_seconds)', unit="s", decimals=0,
               desc="Rounds run every 30 minutes; DnsblCheckBroken after 2 hours without one.",
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 3600}, {"color": "red", "value": 7200}]), 3, 4)

    b.row("Listed now")
    since = dnsbl_since(S)
    b.add(table("Current listings", [q(f'last_over_time(dnsbl_listing{{{S}}}[35m])', instant=True, table=True, ref="A"),
                                     q(f'{since} * 1000', instant=True, table=True, ref="B"),
                                     q(f'time() - {since}', instant=True, table=True, ref="C")],
                desc=DNSBL_SINCE_DESC + " Newest first.",
                transformations=[{"id": "merge", "options": {}},
                                 {"id": "filterFieldsByName", "options": {"include": {
                                     "names": ["elpan_server_id", "target", "list", "listing", "code", "severity", "Value #B", "Value #C"]}}},
                                 {"id": "organize", "options": {"renameByName": {
                                     "elpan_server_id": "Server", "target": "Target", "list": "List", "listing": "Listing",
                                     "code": "Code", "severity": "Severity", "Value #B": "Since", "Value #C": "For"},
                                     "indexByName": {"elpan_server_id": 0, "target": 1, "list": 2, "listing": 3, "code": 4,
                                                     "severity": 5, "Value #B": 6, "Value #C": 7}}}],
                sort=[{"displayName": "Since", "desc": True}],
                overrides=[col("Since", unit="dateTimeAsIso", width=170), col("For", unit="dtdurations"),
                           col("List", width=130), col("Listing", width=80), col("Code", width=100),
                           col("Severity", width=80, mappings=[{"type": "value", "options": {
                               "page": {"color": "red"}, "ticket": {"color": "orange"}, "info": {"color": "blue"}}}],
                               cell="color-text"),
                           {"matcher": {"id": "byName", "options": "Server"}, "properties": [SERVER_LINK]}]),
          24, 8, alerts="DnsblListed")

    b.add(table("Servers × lists: targets listed",
                [q(f'sum by (elpan_server_id, list) (last_over_time(dnsbl_listed{{{S}}}[35m]))', instant=True, table=True)],
                desc="How many of the server's addresses (IP lists) or names (domain lists) each list has.",
                transformations=[{"id": "filterFieldsByName", "options": {"include": {"names": ["elpan_server_id", "list", "Value"]}}},
                                 {"id": "groupingToMatrix", "options": {"columnField": "list", "rowField": "elpan_server_id",
                                                                       "valueField": "Value", "emptyValue": "null"}},
                                 {"id": "organize", "options": {"renameByName": {"elpan_server_id\\list": "Server"}}}],
                sort=[{"displayName": "Server", "desc": False}],
                overrides=[col("Server", width=200), {"matcher": {"id": "byName", "options": "Server"}, "properties": [SERVER_LINK]},
                           {"matcher": {"id": "byType", "options": "number"}, "properties": [
                               {"id": "thresholds", "value": {"mode": "absolute", "steps": red}},
                               {"id": "mappings", "value": [
                                   {"type": "value", "options": {"0": {"text": "clear"}}},
                                   {"type": "special", "options": {"match": "null", "result": {"text": "n/a", "color": "transparent"}}}]},
                               {"id": "custom.cellOptions", "value": {"type": "color-background"}}]}]), 24, 8)

    b.row("Every target")
    b.add(dnsbl_matrix("Addresses against the IP lists", "ip", "Address",
                       "An IPv6 address against a list that takes only IPv4 shows n/a."), 18, 8)
    b.add(dnsbl_working("IP lists working", "ip"), 6, 8)
    b.add(dnsbl_matrix("Names against the domain lists", "domain", "Name"), 18, 8)
    b.add(dnsbl_working("Domain lists working", "domain"), 6, 8)

    b.row("History")
    b.add({"type": "state-timeline", "title": "Listings",
           "description": "One lane per listing ever seen in the window; a gap is a clear round.",
           "targets": [q(f'max by (elpan_server_id, target, list, listing) (dnsbl_listing{{{S}}})',
                         "{{elpan_server_id}} · {{target}} · {{list}} {{listing}}")],
           "fieldConfig": {"defaults": {"color": {"mode": "fixed", "fixedColor": "red"},
                                        "mappings": [{"type": "value", "options": {"1": {"text": "listed"}}}]}, "overrides": []},
           "options": {"showValue": "never", "mergeValues": True, "rowHeight": 0.8, "legend": {"showLegend": False}}},
          24, 8, alerts="DnsblListed")
    b.add(ts("Check errors, by list", [q(f'sum by (list) (dnsbl_check_error{{{S}}})', "{{list}}")], stack=True,
             desc="Targets the list gave no usable answer for."), 12, 7, alerts="DnsblCheckBroken")
    b.add(ts("Check rounds", [q('dnsbl_round_duration_seconds', "duration (s)"), q('dnsbl_round_queries', "queries", "B")]), 12, 7)
    return b


# ------------------------------------------------------------ Web edge
def edge() -> Board:
    b = Board("elpan-edge", "Web edge", "nginx at the edge, HAProxy, Apache per instance, and the edge's own request counters. "
              "Several servers or All: summed.", multi=True)
    b.add(ts("Requests by status class", [q(f'sum by (status_class) (rate(elpan_edge_requests_total{{{S}}}[5m]))', "{{status_class}}")],
             unit="reqps", stack=True, desc="Every request the edge answered (elpan-httpd-loghandler's counters)."), 8, 8,
          alerts="EdgeErrors")
    b.add(ts("Answered by", [q(f'sum by (answered_by) (rate(elpan_edge_requests_total{{{S}}}[5m]))', "{{answered_by}}")],
             unit="reqps", stack=True), 8, 8)
    b.add(ts("5xx share", [q(f'sum(rate(elpan_edge_requests_total{{{S},status_class="5xx"}}[10m])) / sum(rate(elpan_edge_requests_total{{{S}}}[10m]))',
                             "5xx")], unit="percentunit"), 8, 8, alerts="EdgeErrors")
    b.add(ts("Rate-limit rejections", [q(f'sum by (limit) (rate(elpan_edge_limited_total{{{S}}}[5m]))', "{{limit}}")], unit="reqps"), 8, 8)
    b.add(ts("nginx connections", [q(f'sum(nginx_connections_active{{{S}}})', "active"), q(f'sum(nginx_connections_reading{{{S}}})', "reading", "B"),
                                   q(f'sum(nginx_connections_writing{{{S}}})', "writing", "C"), q(f'sum(nginx_connections_waiting{{{S}}})', "waiting", "D")]), 8, 8)
    b.add(ts("nginx requests", [q(f'sum(rate(nginx_http_requests_total{{{S}}}[5m]))', "requests")], unit="reqps"), 8, 8)
    b.row("HAProxy")
    b.add(ts("HAProxy responses by code", [q(f'sum by (proxy, code) (rate(haproxy_frontend_http_responses_total{{{S}}}[5m]))', "{{proxy}} {{code}}")],
             unit="reqps"), 12, 8)
    b.add(ts("HAProxy sessions and denials", [q(f'sum by (proxy) (haproxy_frontend_current_sessions{{{S}}})', "{{proxy}} sessions"),
                                              q(f'sum by (proxy) (rate(haproxy_frontend_denied_connections_total{{{S}}}[5m]))', "{{proxy}} denied/s", "B")]), 12, 8)
    b.row("Apache")
    b.add(ts("Apache busy workers, by instance", [q(f'sum by (httpd_instance) (apache_workers{{{S},state="busy"}})', "{{httpd_instance}}")],
             stack=True, desc="With website PHP under mod_php_fpm a busy worker is mostly a request waiting on PHP."), 12, 8)
    b.add(ts("Apache requests, by instance", [q(f'sum by (httpd_instance) (rate(apache_accesses_total{{{S}}}[5m]))', "{{httpd_instance}}")],
             unit="reqps", stack=True), 12, 8)
    b.row("Connections")
    b.add(ts("TCP connection states", [q(f'sum by (state) (node_tcp_connection_states{{{S},state!="listen"}})', "{{state}}")], stack=True), 12, 8)
    b.add(ts("TCP trouble", [q(f'sum(rate(node_netstat_TcpExt_ListenOverflows{{{S}}}[5m]))', "listen overflows"),
                             q(f'sum(rate(node_netstat_Tcp_RetransSegs{{{S}}}[5m]))', "retransmits", "B"),
                             q(f'sum(rate(node_netstat_Tcp_InErrs{{{S}}}[5m]))', "in errors", "C")], unit="ops"), 12, 8)
    return b


# ----------------------------------------------------------------- DNS
def dns() -> Board:
    b = Board("elpan-dns", "DNS", "PowerDNS (authoritative), the resolver, publication state, and the SOA probe from outside. "
              "Several servers or All: counts and rates are summed, latencies and states are the worst.", multi=True)
    b.add(stat("Publications pending", f'sum(last_over_time(elpan_dns_publications_pending{{{S}}}[5m]))',
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 6, 4)
    b.add(stat("Backend errors unresolved", f'sum(last_over_time(elpan_dns_backend_errors_unresolved{{{S}}}[5m]))',
               thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}]), 6, 4)
    b.add(stat("SOA probe", f'min(last_over_time(probe_success{{probe="dns",{S}}}[3m]))', mappings=UPDOWN, thresholds=GREEN_RED), 6, 4)
    b.add(stat("PowerDNS security status", f'max(last_over_time(pdns_auth_security_status{{{S}}}[10m]))',
               desc="1 ok, 2 upgrade recommended, 3 security upgrade required",
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 2}, {"color": "red", "value": 3}]), 6, 4)
    b.row("PowerDNS")
    b.add(ts("Queries", [q(f'sum(rate(pdns_auth_udp_queries_total{{{S}}}[5m]))', "udp"), q(f'sum(rate(pdns_auth_tcp_queries_total{{{S}}}[5m]))', "tcp", "B")],
             unit="qps", stack=True), 8, 8)
    b.add(ts("Answers by rcode", [q(f'sum(rate(pdns_auth_noerror_packets_total{{{S}}}[5m]))', "NOERROR"),
                                  q(f'sum(rate(pdns_auth_nxdomain_packets_total{{{S}}}[5m]))', "NXDOMAIN", "B"),
                                  q(f'sum(rate(pdns_auth_servfail_packets_total{{{S}}}[5m]))', "SERVFAIL", "C")], unit="qps"), 8, 8)
    b.add(ts("Latency", [q(f'max(pdns_auth_latency{{{S}}}) / 1e6', "answer"), q(f'max(pdns_auth_backend_latency{{{S}}}) / 1e6', "backend", "B")], unit="s"), 8, 8)
    b.add(ts("Packet cache", [q(f'sum(rate(pdns_auth_packetcache_hit_total{{{S}}}[5m]))', "hit"), q(f'sum(rate(pdns_auth_packetcache_miss_total{{{S}}}[5m]))', "miss", "B")],
             unit="ops"), 12, 7)
    b.add(ts("Drops and timeouts", [q(f'sum(rate(pdns_auth_overload_drops_total{{{S}}}[5m]))', "overload drops"),
                                    q(f'sum(rate(pdns_auth_timedout_packets_total{{{S}}}[5m]))', "timed out", "B")], unit="ops"), 12, 7)
    b.row("Resolver (unbound)")
    b.add(ts("Answers by rcode", [q(f'sum by (rcode) (rate(unbound_answer_rcodes_total{{{S}}}[5m]))', "{{rcode}}")], unit="qps", stack=True), 12, 8)
    b.add(ts("Recursion time", [q(f'max(unbound_recursion_time_seconds_avg{{{S}}})', "average")], unit="s"), 12, 8)
    b.row("From outside")
    b.add(ts("SOA probe duration", [q(f'probe_duration_seconds{{probe="dns",{S}}}', "{{instance}}")], unit="s"), 12, 7,
          alerts='alertname="ProbeFailed",probe="dns"')
    b.add(ts("SOA serial seen from outside", [q(f'probe_dns_serial{{{S}}}', "{{instance}}")], min0=False), 12, 7)
    return b


# ---------------------------------------------------------- Reachability
# The satellites' view (reachability plan §4.1, docs/satellite-protocol.md):
# every series carries elpan_satellite_id and elpan_net_isp; the reach_*
# families also elpan_server_id, check, family, address.
R = 'elpan_net_isp!~"unattributed|"'


def keyed_table(title: str, columns: list[tuple[str, str]], key: str, key_title: str, desc: str = "",
                overrides=None, keep: list[str] | None = None, hide: list[str] | None = None,
                labels: dict[str, str] | None = None, strings: list[str] | None = None) -> dict:
    """Instant table queries joined on `key`; (title, expr) per column. `keep`
    adds label columns of the queries; `labels` renames them; `hide` drops
    columns by title (a query there only for its labels); `strings` are label
    columns Grafana must not read as numbers (an ASN is a name, not 134 K)."""
    targets, rename = [], {key: key_title, **(labels or {})}
    for i, (t, expr) in enumerate(columns):
        ref = chr(ord("A") + i)
        targets.append(q(expr, ref=ref, instant=True, table=True))
        rename[f"Value #{ref}"] = t
    names = [key, *(keep or []), *[f"Value #{chr(ord('A') + i)}" for i in range(len(columns))]]
    return table(title, targets, desc=desc, overrides=overrides, transformations=[
        {"id": "joinByField", "options": {"byField": key, "mode": "outer"}},
        {"id": "filterFieldsByName", "options": {"include": {"names": names}}},
        *([{"id": "convertFieldType", "options": {"conversions": [
            {"targetField": f, "destinationType": "string"} for f in strings]}}] if strings else []),
        {"id": "organize", "options": {"renameByName": rename, "indexByName": {n: i for i, n in enumerate(names)},
                                       "excludeByName": {f"Value #{chr(ord('A') + i)}": True
                                                         for i, (t, _) in enumerate(columns) if t in (hide or [])}}},
    ])


# 1 when a satellite's version (its last hour) is the newest published for
# its kind, 0 when not; satellite-api reads those (elpan_satellite_latest_version)
# (the version of its newest sample: right after an update the old version's
# series are still within the hour)
_SAT_VERSION = ('label_replace(label_replace(topk by (elpan_satellite_id) (1, max by (elpan_satellite_id, '
                'elpan_satellite_version, elpan_satellite_kind) (tlast_over_time(elpan_satellite_control_success[1h]))) '
                '* 0 + 1, '
                '"track", "image", "elpan_satellite_kind", "oci|rpi|center"), '
                '"track", "android", "elpan_satellite_kind", "android")')
_LATEST = ('label_replace(elpan_satellite_latest_version, "elpan_satellite_version", "$1", "version", "(.*)")')
SATELLITE_UP_TO_DATE = (f'max by (elpan_satellite_id, elpan_satellite_version) (({_SAT_VERSION} and on '
                        f'(elpan_satellite_version, track) {_LATEST}) or ({_SAT_VERSION} * 0))')


def reachability() -> Board:
    b = Board("elpan-reachability", "Reachability",
              "Every server as the satellites on the customers' ISPs and mobile carriers see it. "
              "A column is an ISP that had rounds in the window; no rounds is no cell, never a failure.",
              multi=True, tags=("reachability",))
    lost = "ReachabilityLostFromIsp|ReachabilityLostWidely"

    b.row("Server × ISP, last 15 minutes")
    worst = (f'min by (elpan_server_id, elpan_net_isp) (avg by (elpan_server_id, elpan_net_isp, check) '
             f'(avg_over_time(elpan_reach_success{{{S},{R}}}[15m])))')
    b.add(table("Success, the worst check", [q(worst, instant=True, table=True)],
                desc="Per server and ISP, the share of rounds that succeeded for its worst check (dns, http, https, "
                     "site), all satellites and addresses of that ISP together. Rounds in which a satellite could not "
                     "reach its own control are not here (they are offline spans).",
                transformations=[
                    {"id": "filterFieldsByName", "options": {"include": {"names": ["elpan_server_id", "elpan_net_isp", "Value"]}}},
                    {"id": "groupingToMatrix", "options": {"columnField": "elpan_net_isp", "rowField": "elpan_server_id",
                                                          "valueField": "Value", "emptyValue": "null"}},
                    {"id": "organize", "options": {"renameByName": {"elpan_server_id\\elpan_net_isp": "Server"}}}],
                overrides=[col("Server", width=200), {"matcher": {"id": "byType", "options": "number"}, "properties": [
                    {"id": "unit", "value": "percentunit"}, {"id": "decimals", "value": 0},
                    {"id": "thresholds", "value": {"mode": "absolute", "steps": [
                        {"color": "red", "value": None}, {"color": "orange", "value": 0.5}, {"color": "green", "value": 0.99}]}},
                    {"id": "mappings", "value": [{"type": "special", "options": {"match": "null", "result": {"text": "–", "color": "transparent"}}}]},
                    {"id": "custom.cellOptions", "value": {"type": "color-background"}}]}]), 24, 8, alerts=lost)
    b.add(table("Failures by result",
                [q(f'sum by (elpan_server_id, elpan_net_isp, check, family, result) '
                   f'(count_over_time(elpan_reach_result{{{S},result!~"ok|no_family"}}[15m]))', instant=True, table=True)],
                desc="What the failing rounds ran into: dns_mismatch (the ISP's resolver answers something else), "
                     "tls_reset (a middlebox resets on the name), http_body (something else answered), http_refused "
                     "(our edge refused: a ban on a shared address), tcp_timeout (no route)...",
                transformations=[{"id": "organize", "options": {"excludeByName": {"Time": True}, "renameByName": {
                    "elpan_server_id": "Server", "elpan_net_isp": "ISP", "Value": "Rounds"}}}],
                sort=[{"displayName": "Rounds", "desc": True}]), 24, 7)

    b.row("Over time")
    b.add(ts("https success by ISP", [q(f'avg by (elpan_net_isp, family) (avg_over_time(elpan_reach_success{{{S},check="https",{R}}}[5m]))',
                                        "{{elpan_net_isp}} {{family}}")], unit="percentunit", max_=1), 12, 8, alerts=lost)
    b.add(ts("Failures by result", [q(f'sum by (result) (count_over_time(elpan_reach_result{{{S},result!~"ok|no_family"}}[5m]))',
                                      "{{result}}")], stack=True), 12, 8, alerts=lost)
    b.add(ts("Time to first byte, median by ISP",
             [q(f'quantile by (elpan_net_isp) (0.5, avg_over_time(elpan_reach_duration_seconds{{{S},check="https",phase="ttfb",{R}}}[5m]))',
                "{{elpan_net_isp}}")], unit="s",
             desc="After the request is sent: one round trip plus nginx's constant-time answer, so the network's "
                  "latency. Comparable across satellites, unlike the tls phase, which includes the satellite's own "
                  "CPU (slow on a Pi 1)."), 12, 8, alerts="ReachLatencyHigh")
    b.add(ts("TCP connect, median by ISP",
             [q(f'quantile by (elpan_net_isp) (0.5, avg_over_time(elpan_reach_duration_seconds{{{S},check="https",phase="connect",{R}}}[5m]))',
                "{{elpan_net_isp}}")], unit="s"), 12, 8)

    b.row("DNS from the ISPs' resolvers")
    b.add(table("Wrong or missing answers, last hour",
                [q(f'sum by (elpan_server_id, target, elpan_net_isp, result) '
                   f'(count_over_time(elpan_reach_result{{{S},check="dns",result!~"ok|no_family"}}[1h]))', instant=True, table=True)],
                desc="Answers that differ from fleet.yaml's addresses (dns_mismatch), NXDOMAIN, SERVFAIL, timeouts, "
                     "through each satellite's own resolver: what the ISP's customers get.",
                transformations=[{"id": "organize", "options": {"excludeByName": {"Time": True}, "renameByName": {
                    "elpan_server_id": "Server", "target": "Name", "elpan_net_isp": "ISP", "Value": "Rounds"}}}]),
          24, 6, alerts="DnsAnswerMismatch")

    b.row("Satellites")
    b.add(keyed_table("Satellites", [
        ("Registered", 'max by (elpan_satellite_id, kind, site, host, availability) (elpan_satellite_registered)'),
        ("Expected online", 'max by (elpan_satellite_id) (elpan_satellite_expected_online)'),
        ("Last round", 'max by (elpan_satellite_id) (tlast_over_time(elpan_satellite_control_success[30d])) * 1000'),
        ("Control ok, 1h", 'avg by (elpan_satellite_id) (avg_over_time(elpan_satellite_control_success[1h]))'),
        ("Offline, 24h", 'sum by (elpan_satellite_id) (sum_over_time(elpan_satellite_offline_seconds[24h]))'),
        ("Data, 24h", 'sum by (elpan_satellite_id) (sum_over_time(elpan_satellite_data_bytes[24h]))'),
        ("Load", 'max by (elpan_satellite_id) (last_over_time(elpan_satellite_load[1h]))'),
        ("Under-voltage, 24h", 'max by (elpan_satellite_id) (max_over_time(elpan_satellite_undervoltage[24h]))'),
        ("Up to date", SATELLITE_UP_TO_DATE),
    ], "elpan_satellite_id", "Satellite", keep=["kind", "site", "host", "availability", "elpan_satellite_version"],
        hide=["Registered"], labels={"elpan_satellite_version": "Version"},
        desc="Expected online comes from availability in satellites.yaml (auto learns it from three weeks of "
             "history). Offline is the time its own line was down, reported when it came back. Version is "
             "what it ran in its last hour; up to date compares it with the newest published (the image on "
             "ghcr.io for containers and Pis, latest.json for the Android app).",
        overrides=[col("Last round", unit="dateTimeFromNow"),
                   col("Up to date", mappings=[{"type": "value", "options": {
                       "0": {"text": "OUTDATED", "color": "orange"}, "1": {"text": "yes", "color": "green"}}}],
                       cell="color-text"),
                   col("Expected online", mappings=[{"type": "value", "options": {"0": {"text": "no"}, "1": {"text": "yes"}}}]),
                   col("Control ok, 1h", unit="percentunit", decimals=0), col("Offline, 24h", unit="s"),
                   col("Data, 24h", unit="bytes"), col("Load", decimals=2),
                   col("Under-voltage, 24h", mappings=[{"type": "value", "options": {
                       "0": {"text": "ok", "color": "green"}, "1": {"text": "UNDER-VOLTAGE", "color": "red"}}}],
                       cell="color-text")]), 24, 8)
    # A satellite reporting from two ISPs within two minutes: a failover, a
    # new SIM, another Wi-Fi (plan §3.8)
    b.annotations.append({
        "name": "Satellite changed ISP", "datasource": DS, "enable": True, "hide": False, "iconColor": "blue",
        "expr": 'count by (elpan_satellite_id) (max by (elpan_satellite_id, elpan_net_isp) '
                '(count_over_time(elpan_satellite_control_success{elpan_net_isp!~"unattributed|"}[2m]))) > 1',
        "titleFormat": "ISP change", "textFormat": "{{elpan_satellite_id}}", "useValueForTime": False, "step": "1m",
    })
    b.add({"type": "state-timeline", "title": "Which ISP each satellite reported from",
           "description": "One lane per satellite and ISP: failovers, SIM changes and office hours at a glance. "
                          "A gap is a satellite away (switched off, offline, or out of coverage).",
           "targets": [q('max by (elpan_satellite_id, elpan_net_isp) (max_over_time(elpan_satellite_control_success[5m]) >= 0) * 0 + 1',
                         "{{elpan_satellite_id}} · {{elpan_net_isp}}")],
           "fieldConfig": {"defaults": {"color": {"mode": "fixed", "fixedColor": "green"},
                                        "mappings": [{"type": "value", "options": {"1": {"text": "reporting"}}}]}, "overrides": []},
           "options": {"showValue": "never", "mergeValues": True, "rowHeight": 0.8, "legend": {"showLegend": False}}},
          24, 8)
    b.add(keyed_table("Watched ISPs: coverage", [
        ("Watched", 'max by (elpan_net_isp, elpan_net_asn, page) (elpan_isp_watched)'),
        ("Satellites, last hour", 'count by (elpan_net_isp) (max by (elpan_satellite_id, elpan_net_isp) '
                                  '(max_over_time(elpan_satellite_control_success[1h])))'),
        ("Satellites, last 7 days", 'count by (elpan_net_isp) (max by (elpan_satellite_id, elpan_net_isp) '
                                    '(max_over_time(elpan_satellite_control_success[7d])))'),
    ], "elpan_net_isp", "ISP", keep=["elpan_net_asn", "page"], hide=["Watched"], strings=["elpan_net_asn"],
        labels={"elpan_net_asn": "ASN", "page": "Pages"},
        desc="The ISPs satellite/isps.yaml (and local/satellite/isps.yaml) marks watch: true, and how many "
             "satellites reported from each. Pages: an outage from that ISP pages instead of opening a ticket.",
        overrides=[col("Pages", mappings=[{"type": "value", "options": {"0": {"text": "no"}, "1": {"text": "yes"}}}])]),
          12, 8, alerts="IspUncovered")
    b.add(table("Waiting for approval", [q('elpan_satellite_pending * 1000', instant=True, table=True)],
                desc="./obsctl satellite pending; approve with ./obsctl satellite approve <device or pairing code>.",
                transformations=[{"id": "organize", "options": {
                    "excludeByName": {"Time": True, "__name__": True, "job": True, "instance": True},
                    "renameByName": {"device": "Device", "kind": "Kind", "isp": "ISP", "pairing": "Pairing",
                                     "conflict": "Conflict", "Value": "First seen"}}}],
                overrides=[col("First seen", unit="dateTimeFromNow"),
                           col("Conflict", mappings=[{"type": "value", "options": {
                               "0": {"text": ""}, "1": {"text": "TWO BOXES", "color": "red"}}}], cell="color-text")]), 12, 8)
    return b


# --------------------------------------------------------- DNS cluster
STATE_COLORS = {"serving": "green", "joining": "blue", "stale": "orange", "lost": "red", "unchecked": "purple"}


def dns_cluster() -> Board:
    b = Board("elpan-dns-cluster", "DNS cluster",
              "A DNS cluster, as its primary reports it: the secondaries that answer the world, the members whose "
              "zones they serve, and the primary itself.",
              server_down=False, registry="elpan_dns_cluster_registered", var_label="Cluster")
    # One series per secondary, by its name; a reporter's or PowerDNS' own
    # series carry the same two labels (the gateway hands them out).
    by = "by (secondary, name)"

    def last(metric: str, sel: str = "", window: str = "5m") -> str:
        return f"last_over_time({metric}{{{S}{',' + sel if sel else ''}}}[{window}])"

    answers = f"max {by} ({last('elpan_dnsc_canary_answering')})"
    b.add(stat("Primary reporting", f'max(last_over_time(up{{job="dns-cluster-gateway",{S}}}[5m])) or vector(0)',
               mappings=UPDOWN, thresholds=GREEN_RED), 4, 4, alerts="DnsClusterPrimaryNotReporting")
    b.add(stat("PowerDNS", f"min({last('elpan_dnsc_powerdns_up')})", mappings=UPDOWN, thresholds=GREEN_RED,
               desc="The primary's, which takes the members' changes."), 4, 4)
    b.add(stat("PostgreSQL", f"min({last('elpan_dnsc_postgresql_up')})", mappings=UPDOWN, thresholds=GREEN_RED,
               desc="The primary's, which the secondaries copy."), 4, 4)
    b.add(stat("Secondaries answering", f"count({answers} == 1) or vector(0)",
               thresholds=[{"color": "red", "value": None}, {"color": "green", "value": 1}]), 4, 4)
    b.add(stat("Not serving", f"count({last('elpan_dnsc_secondary_state', 'state!=\"serving\"')} == 1) or vector(0)",
               desc="Secondaries joining, stale or lost, or unchecked: the primary has no route to their addresses.",
               thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]), 4, 4)
    b.add(stat("Zones", f"sum({last('elpan_dnsc_member_zones')})", color_mode="none"), 4, 4)

    b.row("Secondaries")
    b.add(keyed_table("Secondaries", [
        ("State", f"max by (secondary, name, state) ({last('elpan_dnsc_secondary_state')} == 1)"),
        ("Answers", answers),
        ("Canary age", f"max {by} ({last('elpan_dnsc_canary_age_seconds')})"),
        ("Replay lag", f"max {by} ({last('elpan_dnsc_replay_lag_seconds')})"),
        ("WAL kept", f"max {by} ({last('elpan_dnsc_slot_wal_kept_bytes')})"),
        ("Of the limit", f"max {by} ({last('elpan_dnsc_slot_wal_kept_bytes')} / ({last('elpan_dnsc_slot_wal_kept_bytes')} "
                         f"+ {last('elpan_dnsc_slot_wal_left_bytes')}))"),
        ("Handshake age", f"max {by} ({last('elpan_dnsc_tunnel_handshake_age_seconds')})"),
        ("Queries/s", f'sum {by} (rate({{__name__=~"pdns_auth_(udp|tcp)_queries_total",job="dns-cluster-secondary-powerdns",{S}}}[5m]))'),
    ], "secondary", "Id", keep=["name 1", "state"], hide=["State"], labels={"name 1": "Secondary", "state": "State"},
        desc="Canary age: how old the record is that the primary writes every minute, as the secondary's public "
             "address serves it; over 180 seconds it is stale. Of the limit: how much of the WAL the primary will keep "
             "for it is used; at 100 % it is copied anew.",
        overrides=[
            col("State", cell="color-text", mappings=[{"type": "value", "options": {
                s: {"text": s, "color": c} for s, c in STATE_COLORS.items()}}]),
            col("Answers", mappings=[{"type": "value", "options": {"0": {"text": "no", "color": "red"},
                                                                  "1": {"text": "yes", "color": "green"}}}], cell="color-text"),
            col("Canary age", unit="s", decimals=0, cell="color-text",
                thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 180}]),
            col("Replay lag", unit="s"), col("WAL kept", unit="bytes"),
            col("Of the limit", unit="percentunit", decimals=0, cell="color-text",
                thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 0.7}]),
            col("Handshake age", unit="s", decimals=0, cell="color-text",
                thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 180}]),
            col("Queries/s", unit="qps")]), 24, 6)
    codes = {name: i + 1 for i, name in enumerate(STATE_COLORS)}
    b.add({"type": "state-timeline", "title": "State", "description": "What the primary finds each secondary to be.",
           "targets": [q("sum by (name) (" + " or ".join(f'{i} * elpan_dnsc_secondary_state{{state="{name}",{S}}}'
                                                      for name, i in codes.items()) + ")", "{{name}}")],
           "fieldConfig": {"defaults": {"mappings": [{"type": "value", "options": {
               str(i): {"text": name, "color": STATE_COLORS[name]} for name, i in codes.items()}}]}, "overrides": []},
           "options": {"showValue": "auto", "mergeValues": True, "rowHeight": 0.8, "legend": {"showLegend": False}}},
          24, 5, alerts="DnsClusterSecondaryDown|DnsClusterSecondaryStale|DnsClusterAllSecondariesDown")
    b.add(ts("Canary age", [q(f"max by (name, address) (elpan_dnsc_canary_age_seconds{{{S}}})", "{{name}} {{address}}")], unit="s",
             desc="End to end: written on the primary, replicated, and served at the public address."), 8, 8,
          alerts="DnsClusterSecondaryDown|DnsClusterSecondaryStale|DnsClusterAllSecondariesDown")
    b.add(ts("Replay lag", [q(f"max by (name) (elpan_dnsc_replay_lag_seconds{{{S}}})", "{{name}}")], unit="s",
             desc="PostgreSQL's own measure; none while the secondary is not connected."), 8, 8)
    b.add(ts("Tunnel: since the last handshake",
             [q(f"max by (name) (elpan_dnsc_tunnel_handshake_age_seconds{{{S}}})", "{{name}}")], unit="s",
             desc="WireGuard shakes hands every two minutes while the tunnel is up."), 8, 8)
    b.add(ts("WAL kept", [q(f"max by (name) (elpan_dnsc_slot_wal_kept_bytes{{{S}}})", "{{name}}"),
                          q(f"max(elpan_dnsc_slot_wal_kept_bytes{{{S}}} + elpan_dnsc_slot_wal_left_bytes{{{S}}})", "limit", "B")],
             unit="bytes", desc="What the primary keeps for a secondary that is behind. Past the limit it is dropped, and "
                                "the secondary has to copy the whole database again."), 8, 8, alerts="DnsClusterWalNearLimit")
    sec = f'job="dns-cluster-secondary-powerdns",{S}'
    b.add(ts("Queries", [q(f'sum by (name) (rate({{__name__=~"pdns_auth_(udp|tcp)_queries_total",{sec}}}[5m]))', "{{name}}")],
             unit="qps"), 8, 8)
    b.add(ts("SERVFAIL and REFUSED", [
        q(f"sum by (name) (rate(pdns_auth_servfail_packets_total{{{sec}}}[5m]))", "{{name}} SERVFAIL"),
        q(f"sum by (name) (rate(pdns_auth_unauth_packets_total{{{sec}}}[5m]))", "{{name}} REFUSED", "B")], unit="qps",
             desc="REFUSED: queries for zones the cluster does not have. SERVFAIL: PowerDNS could not read its database."), 8, 8)

    b.row("Members")
    # requests and refusals name the member by its id
    named = f"* on (member) group_left (name) (max by (member, name) (elpan_dnsc_member_zones{{{S}}}) * 0 + 1)"
    b.add(keyed_table("Members", [
        ("Zones", f"max by (member, name) ({last('elpan_dnsc_member_zones')})"),
        ("Requests, 24h", f"sum by (member) (increase(elpan_dnsc_requests_total{{{S}}}[24h]))"),
        ("Failed, 24h", f'sum by (member) (increase(elpan_dnsc_requests_total{{{S},status=~"5.."}}[24h]))'),
        ("Refused, 24h", f"sum by (member) (increase(elpan_dnsc_refusals_total{{{S}}}[24h]))"),
    ], "member", "Id", keep=["name"], labels={"name": "Member"},
        desc="Id none: requests with no valid key.",
        overrides=[col("Requests, 24h", decimals=0), col("Failed, 24h", decimals=0),
                   col("Refused, 24h", decimals=0, thresholds=[{"color": "text", "value": None}, {"color": "orange", "value": 1}],
                       cell="color-text")]), 24, 6)
    b.add(ts("Requests", [q(f"sum by (name) (rate(elpan_dnsc_requests_total{{{S}}}[5m]) {named})", "{{name}}")], unit="reqps"), 12, 8)
    b.add(ts("Refusals, per hour", [q(f"sum by (name, reason) (increase(elpan_dnsc_refusals_total{{{S}}}[1h]) {named})", "{{name}} {{reason}}")],
             desc="owned: the zone is another member's. overlap: it is above or below one of another member's."), 12, 8,
          alerts="DnsClusterRefusalsRising")

    b.row("The primary")
    b.add(ts("Its parts", [
        q(f"min(elpan_dnsc_powerdns_up{{{S}}})", "PowerDNS"), q(f"min(elpan_dnsc_postgresql_up{{{S}}})", "PostgreSQL", "B"),
        q(f'min(up{{job="dns-cluster-gateway",{S}}})', "gateway", "C")], max_=1, desc="1 is up."), 8, 8,
          alerts="DnsClusterPrimaryPartDown|DnsClusterPrimaryNotReporting")
    b.add(ts("Canary written", [q(f"time() - max(elpan_dnsc_canary_written_timestamp_seconds{{{S}}})", "age")], unit="s",
             desc="Since the primary last wrote it: every minute."), 8, 8)
    b.add(ts("PowerDNS: API and database errors", [
        q(f'sum(rate(pdns_auth_servfail_packets_total{{job="dns-cluster-powerdns",{S}}}[5m]))', "SERVFAIL"),
        q(f'sum(rate(elpan_dnsc_requests_total{{{S},status=~"5.."}}[5m]))', "member API 5xx", "B")], unit="ops"), 8, 8)
    return b


BOARDS = {"fleet": fleet, "server": server, "panel-internals": panel_internals,
          "backups-certificates": backups_certs, "versions": versions, "mail": mail, "dnsbl": dnsbl,
          "web-edge": edge, "dns": dns, "dns-cluster": dns_cluster, "reachability": reachability}


def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    for name, build in BOARDS.items():
        with open(os.path.join(OUT, f"{name}.json"), "w") as f:
            json.dump(build().json(), f, indent=2)
            f.write("\n")
    print(f"wrote {len(BOARDS)} dashboards to {OUT}")


if __name__ == "__main__":
    main()
