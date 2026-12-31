# elpan-observability

A central server for a fleet of [Elpan](https://github.com/elpan-panel)
servers: it receives what every server emits, stores it, alerts on it,
and checks every server from outside. One `compose.yaml`, one small VPS. It
watches hosts that are not Elpan servers too (*Monitoring a host that is
not an Elpan server*).

It is a **reference implementation**, not part of the Elpan platform. An
Elpan server speaks open protocols outward and promises a stable set of
names (the *telemetry contract*); anything that accepts OTLP can consume
it: Grafana Cloud, SigNoz, Elastic, a plain Prometheus. This repository is
one way to do it, the one we run, written to be forked and extended.

```
  Elpan server ×N ── OTLP/HTTP, one credential per server ──┐
                                                             ▼
  caddy        TLS for one public name; basic auth per server on /v1/metrics
    │          (rendered from the registry); Grafana on everything else
    ▼
  otelcol      the gateway: a server reports under its own name only, and
    │          no per-tenant label gets in. Servers talk to this, never to a
    ▼          store, so the store can be replaced without touching a server
  victoriametrics ◄── vmagent ◄── blackbox (probes), dnsbl (+ unbound),
    ▲   ▲                         this box's node exporter
    │   └── vmalert ──► alertmanager ──► email / Telegram / webhook
    └────── grafana
```

| Piece | What it does here |
|---|---|
| **Caddy** | The only published ports (80, 443). Automatic TLS. `/v1/metrics` takes OTLP/HTTP behind per-server basic auth; everything else is Grafana. |
| **OpenTelemetry Collector** (`contrib`) | The gateway. Drops a datapoint whose `elpan.server.id` is not the credential's name, and any datapoint with an `account`, `domain`, `mailbox` or `uid` label, and counts both. |
| **VictoriaMetrics** (single node) | Takes OTLP natively, with Prometheus-style names (`system.filesystem.usage` → `system_filesystem_usage_bytes`, `elpan.server.id` → `elpan_server_id`). 13 months' retention by default. PromQL-compatible. |
| **vmagent** | The only pull: the probes, the DNSBL checks, this box's own health. |
| **vmalert → Alertmanager** | The alert catalog (`vmalert/rules/`), routed by severity: `page`, `ticket`, `info`. |
| **Grafana** | Dashboards (`grafana/dashboards/`), and alerts and silences through the Alertmanager data source. |
| **blackbox_exporter** | Every server's public ports from outside: the panel over HTTPS, SMTP with STARTTLS, IMAPS, POP3S, ManageSieve, the SOA of its zone, SSH, ping. |
| **dnsbl exporter + unbound** | Every server's addresses and names against the blocklists of `dnsbl/lists.yaml`, through a recursive resolver of its own. |

## Requirements

- A Linux host with 2 vCPU and 4 GB of RAM for up to ~30 servers, and a
  data disk sized for retention: about 7 GB per server-year (measure after
  the first month). A 1–2 GB swap file is a good idea. Put it with a provider
  none of the monitored servers share.
- Docker Engine with Compose v2, or Podman 5 with `docker-compose` (which
  `podman compose` uses). Run as root, or as a user who may run containers
  that bind ports 80 and 443 and use ICMP.
- A DNS name for it, and ports 80 and 443 reachable from the internet (the
  certificate) and from the servers.
- IPv6: Docker publishes the ports on IPv6 by itself; Podman does so only
  from a network that has IPv6, so with Podman add to
  `compose.override.yaml`:

  ```yaml
  networks:
      obs:
          enable_ipv6: true
  ```

  Satellites check this server over every address family they have (it is
  their control), so it should answer on IPv6 if it has an address.

## Quick start

```sh
git clone https://github.com/elpan-panel/elpan-observability /opt/elpan-observability
cd /opt/elpan-observability
./obsctl init          # writes .env (random Grafana password) and fleet.yaml, builds two small images
$EDITOR .env           # DOMAIN, ACME_EMAIL
$EDITOR fleet.yaml     # your servers
./obsctl up
```

Grafana is at `https://DOMAIN/` (user `admin`, the password from `.env`).
The *Fleet* dashboard is its home page.

## Enrolling a server

1. Add it to `fleet.yaml` (the format is in `fleet.example.yaml`): its id,
   the panel's name, its public addresses, its zone and the names it sends
   mail as. On the server, `elpan-telemetry-fleet-entry` (elpan-telemetry
   >= 1.0-10, as root) prints its entry from the panel's own records, ready
   to paste; `--id` names it (default: the host name's first label, or the
   id it is already enrolled with), `--tier` and `--site` add those. It
   reports on stderr any probe whose port nothing listens on there.
2. `./obsctl enroll <id>`: generates the server's credential, stores only
   its hash (`state/credentials`), reloads Caddy, and prints the command
   to run on the server:

   ```sh
   elpanctl server telemetry enroll --endpoint=https://DOMAIN --server-id=<id> --credential='...'
   ```

3. Within a minute the server appears on the *Fleet* dashboard.

`./obsctl enroll <id> --rotate` replaces a credential; `./obsctl revoke <id>`
withdraws it (the server's pushes are refused from then on). `./obsctl list`
shows who is enrolled. A server in `fleet.yaml` is probed and DNSBL-checked
whether or not it is enrolled.

## Watching a DNS cluster

A DNS cluster (package elpan-dns-cluster) is an entry of its own, whatever
its primary runs on; only the primary pushes, for the whole cluster:

1. In `fleet.yaml`: `- id: tambora-dns` with `dns_cluster: true`.
2. `./obsctl enroll tambora-dns` prints the command for the primary:

   ```sh
   elpan-dnsc telemetry enroll --endpoint=https://DOMAIN --server-id=tambora-dns --credential='...'
   ```

3. Within a minute the cluster is on the *DNS cluster* dashboard. Secondaries
   that join or leave follow by themselves.

A primary on an Elpan server is two entries with two credentials: the
server's (`elpanctl server telemetry enroll`) and the cluster's.

## Monitoring a host that is not an Elpan server

The same stack watches any Linux host: a release server, a mirror, a box
running a few containers. What it needs is an entry without `panel` in
`fleet.yaml`, and the generic agent on the host.

**The entry.** Without `panel` there is no panel probe, no mail probe
(unless `mail:` names the host to probe), and no reachability-satellite
target: the satellites check a server through the Elpan edge's ping, which
such a host does not answer, so `reach_*` are refused there. Ping,
`ssh_port`, `zone`, `names` (DNSBL) and `sites` are as for any server; give
the sites the host serves as mappings that say what success is (*Probes and
DNSBL checks*), so that a dead application behind a live proxy fails its
check:

```yaml
- id: rigel
  ips: [203.0.113.20]
  ssh_port: 22
  names: [rigel.example.net]
  sites:
    - url: https://api.example.net/v1/health
      status: [200]
      body: '"status":\s*"ok"'
    - url: https://downloads.example.net/repodata/repomd.xml
      status: [200]
  tier: production
```

**The agent.** [`examples/generic-host/`](examples/generic-host/) is a
compose file for the host: node_exporter (systemd units, the textfile
collector, pressure, OOM kills, network) and upstream otelcol-contrib, which
adds the host metrics under the OpenTelemetry names the rules read and
pushes both over OTLP/HTTP with the host's credential, as an Elpan server's
elpan-telemetry does. node_exporter is scraped as job `node`, so
`up{job="node"}` is the host's heartbeat as it is a server's.

1. `./obsctl enroll rigel` here prints the endpoint, the id and the
   credential as lines for the agent's `.env`.
2. On the host, as root, with Docker Compose, or Podman and
   `docker-compose`:

   ```sh
   cp -r examples/generic-host /opt/elpan-agent && cd /opt/elpan-agent
   cp .env.example .env && chmod 0600 .env
   $EDITOR .env      # the lines enroll printed, and HOST_NAME
   mkdir -p /var/lib/node_exporter/textfile_collector
   docker compose up -d          # or: podman compose up -d
   ```

3. Within a minute the host is on the *Fleet* dashboard.

Its series carry `service_name="generic-host"` and no `service_version`
(an Elpan server's are `elpan` and its panel version): the version panels
and **VersionSkew** leave such hosts out. The gateway takes the agent's
pushes on the same terms as a server's (`otelcol/config.yaml`: its own id
only, no per-tenant label); `examples/generic-host/otelcol.yaml` says how it
meets them.

**Containers.** `podman-health.sh`, run every minute by its systemd timer,
writes podman's view of the host's containers for the textfile collector:
`elpan_podman_container_healthy` (a running container with a health check,
the family an Elpan server sends), so **ContainerUnhealthy** applies, and
`elpan_podman_container_running` for every container whose restart policy
says it should always run (compose's `restart: always`), which
**ContainerNotRunning** alerts on. Both carry `container` and `owner` (root,
or the user whose rootless podman runs it: name such users after the
script, see `podman-health.service`).

**Which rules apply.** **ServerGone**, **AgentSilent** (the agent's otelcol
logs say why), **ServerNotEnrolled**, **ProbeFailed**,
**CertificateExpiringSoon** (every HTTPS site), **DnsblListed** and
**DnsblCheckBroken**, **UnitFailed** (any unit the agent reports: every
service unless `SYSTEMD_UNIT_INCLUDE` and `SYSTEMD_UNIT_EXCLUDE` in its
`.env` narrow it; podman's health-check units are left out),
**DiskFillingUp**, **DiskAlmostFull**, **OomKills**, **PressureHigh**,
**ContainerUnhealthy**, **ContainerNotRunning**, and **ExporterDown** for a
scrape job you add to the agent. The panel's, mail's, databases',
journal's and OS updates' rules stay silent (their series come from Elpan's
own exporters), and so do the satellites'.

**Your application's freshness.** A job on the host (a publisher, a mirror
sync, a backup) says when it last succeeded by writing, at the end of every
successful run, a file of its own in the textfile directory, whole (a
temporary file, then `mv`):

```sh
d=/var/lib/node_exporter/textfile_collector
cat > "$d/.mirror.prom.$$" <<END
# TYPE task_last_success_timestamp_seconds gauge
task_last_success_timestamp_seconds{task="mirror"} $(date +%s)
# TYPE task_max_age_seconds gauge
task_max_age_seconds{task="mirror"} 7200
END
mv "$d/.mirror.prom.$$" "$d/task-mirror.prom"
```

`task_max_age_seconds` is how old the last success may get (two or three
of the job's intervals). [`examples/generic-host/local-vmalert/freshness.yaml`](examples/generic-host/local-vmalert/freshness.yaml),
copied to `local/vmalert/` here, alerts on any task of any host: late
(**TaskStale**), its file gone (**TaskMetricsGone**), `podman.prom` no
longer rewritten (**TextfileStale**), a file node_exporter cannot parse
(**TextfileBroken**). A date the application publishes itself (a
`generated_at` in a manifest) fits the same pattern: the job that checks it
writes the timestamp it read.

## What arrives, and how it is named

Everything an Elpan server pushes carries `elpan_server_id` (the label to
group by), `service_version` (its panel version), `host_name` and
`elpan_server_tier`. Host metrics use the OpenTelemetry semantic-convention
names (`system_cpu_time_seconds_total`, `system_memory_usage_bytes`,
`system_filesystem_usage_bytes`, ...); the service exporters keep their
upstream names (`node_systemd_*`, `pg_*`, `redis_*`, `rspamd_*`, ...) with a
`job` label per exporter; the panel's own state is `elpan_*`. `up{job="node"}`
is a server's heartbeat. What this stack adds: `probe_*` (labels `probe`,
`module`, `port`), `dnsbl_*`, `elpan_dns_cluster_registered` and `elpan_fleet_registered` (the registry,
one series per server, `enrolled="0|1"`).

VictoriaMetrics also stores each series' instrumentation scope
(`scope_name`, `scope_version`). The gateway does not strip them; do it in
`otelcol/config.yaml` if you would rather not keep them.

## Alerts

`vmalert/rules/` holds the catalog. Each rule has a `severity`:

| Severity | Meaning | Route (alertmanager/alertmanager.yaml) |
|---|---|---|
| `page` | act now | receiver `page` |
| `ticket` | next working day | receiver `ticket`, a digest |
| `info` | dashboard only | nowhere |

Highlights: **ServerGone** (no metrics and no ping: every other alert for
that server is held back), **AgentSilent** (pings but pushes nothing),
**ContainerUnhealthy** and **ContainerNotRunning**,
**ProbeFailed**, **CertificateExpiringSoon**, **UnitFailed** and
**ConfigAssemblerFailed** (a failed oneshot is the only trace of a bad
config fragment), **DiskFillingUp**, **MessengerFailed**, **WorkerStale**,
**PanelFdsNearSelectLimit** (past 1024 the panel cannot read its privhelpers),
**BackupStale** and **BackupOverdue**, **SchedulerTaskLate**,
**ConfgenRunFailed**, **ConfgenBehind** and **ConfgenReportMissing** (a
configuration transformer failed, did not apply what the panel wrote, or
has no report; **ConfgenRefusals**, the objects one refused, is info),
**ExporterDown** and **ReceiverSilent** (a database, Valkey, nginx or httpd
the collector reads stopped answering), **UserdbConnectionsRefused** (a
tenants' database instance turns connections away: page),
**UserdbConnectionsHigh**, **UserdbLongQuery** and **UserdbLockWaiters**
(one tenant's statements holding a shared instance), **EdgeVhostsFailing** (3 or more
sites more than at the lowest of the last 6 hours answer mostly 5xx, as
after an upgrade that breaks some sites; the server sends only the count),
**DnsblListed** and
**DnsblCheckBroken**; of a DNS cluster, **DnsClusterAllSecondariesDown**
(page), **DnsClusterSecondaryDown**, **DnsClusterSecondaryStale**,
**DnsClusterWalNearLimit**, **DnsClusterPrimaryNotReporting**,
**DnsClusterPrimaryPartDown** and **DnsClusterRefusalsRising**; from the
satellites, **ReachabilityLostFromIsp** (page for the ISPs `isps.yaml` marks
`page: true`), **ReachabilityLostWidely**, **DnsAnswerMismatch**,
**EdgeRefusesIsp**, **SatelliteSilent**, **IspUncovered** and
**SatellitePending**.
Certificate thresholds are per server (`cert_days` in `fleet.yaml`, 14 and
3 days by default): lower them for a server on short-lived certificates. A condition with
two severities (a ticket after 15 minutes, a page after an hour) is two rules
with the same name; the page holds back the ticket.

As shipped, the `page` and `ticket` receivers have no integrations: alerts
show in Grafana (Alerting) and go nowhere else. To send them:

```sh
cp alertmanager/alertmanager.yaml local/alertmanager.yaml
$EDITOR local/alertmanager.yaml   # email, Telegram, a webhook: examples inside
echo ALERTMANAGER_CONFIG=./local/alertmanager.yaml >> .env
./obsctl up
```

Secrets (an SMTP password, a bot token) go in `local/alertmanager/` and are
named with Alertmanager's `*_file` settings. The always-firing **Watchdog**
alert is there to be routed to an outside dead man's switch, so that the
central server's own silence is noticed.

## Probes and DNSBL checks

Everything a server pushes is its own account of itself. The probes are the
check that does not trust the server: a hung daemon that systemd still calls
active, a firewall rule that dropped port 25, a certificate the panel believes
it renewed. Every 60 s, for every server in `fleet.yaml`, from here: the
panel over HTTPS, SMTP on 25 and 587 through STARTTLS, 465, 993, 995 and
4190, the SOA of its zone straight from its name server, its SSH port and
ping. The mail probes connect by name (`mail:` in `fleet.yaml`, else the first
of `names`), so the certificate is checked against the name clients use.
`skip:` turns a probe off for one server; modules are in
`blackbox/blackbox.yaml`, and `local/blackbox.yaml` adds your own.

`sites:` adds web checks of a server's hosted sites or APIs. A URL alone
passes on any answer (`http_any`: 200, a redirect, 401, 403, 404), which
says the web server is up, not that what is behind it works: a dead
application behind a live proxy answering 404 passes. A mapping says what
success is:

```yaml
sites:
  - https://www.example.com/                  # any answer
  - url: https://api.example.com/v1/health    # only this
    status: [200]                             # default: any 2xx
    body: '"status":\s*"ok"'                  # a regex (RE2) the body must match
    follow_redirects: false                   # default: a redirect is judged by its own status
```

Each kind of mapping gets a module of its own in
`generated/blackbox/blackbox.yaml` (`http_200`, `http_200_body_<hash>`,
`http_2xx_follow`, ...; `_plain` for an `http://` URL), rendered like the
SOA modules. A site that fails is **ProbeFailed** (`probe="site"`, a
ticket), and its certificate is watched by **CertificateExpiringSoon** like
any other probe's.

The DNSBL checks query every address and every name of every server against
the lists in `dnsbl/lists.yaml` every 30 minutes, the addresses and HELO
names a server's outgoing mail has moved to included (the panel reports them
as `elpan_mail_egress_address`, read back from VictoriaMetrics, so a moved
address is watched without touching `fleet.yaml`): Spamhaus ZEN and DBL,
Barracuda, SpamCop, Mailspike, PSBL, and UCEPROTECT level 1 as information.
Each list's answer codes are mapped to a listing and a severity, and its
error codes are errors, never listings. Each round also checks the list's own
test entry, so a list that has stopped answering us shows as broken
(**DnsblCheckBroken**), not as "nothing listed". Tenant domains are never
checked. The lists do not say when they listed an address, so the *DNSBL*
dashboard's *Since* is when our checks first saw the listing after last
seeing the target clear (from the stored history, to within 10 minutes); a
round in which the list answered with an error starts it again.

The resolver matters. Blocklists refuse queries that arrive through public
or shared resolvers (a VPS provider's included) and answer with an error
code instead, so the `unbound` service recurses by itself and forwards to
nobody. Two more things to do once:

- **Barracuda** answers only resolvers whose address is registered (free):
  register this host's public address at barracudacentral.org.
- **Spamhaus**' free public mirrors are for low-volume, non-commercial use.
  If you fall outside their terms, get a free Data Query Service key and set
  `SPAMHAUS_DQS_KEY` in `.env`; the lists switch to the DQS zones.

If something between this host and the internet intercepts DNS, add
`local/unbound/<name>.conf` (`server: tcp-upstream: yes`, or a forward zone
as a last resort, accepting that some lists will then answer with errors).

## Reachability satellites

The probes above see every server from one place, a data centre. A
**satellite** sees it from where the customers are: a Raspberry Pi on a home
router, a container on any Linux box, a phone on a mobile carrier
([elpan-observability-satellite](https://github.com/elpan-panel/elpan-observability-satellite)).
Each one fetches the target list from here, checks every server through
`/.well-known/elpan/ping` (the endpoint every Elpan server's edge answers),
and pushes the results back, tagged with the ISP its probes left from. The
*Reachability* dashboard is the server × ISP matrix; the alerts tell a
server unreachable from one ISP from a satellite whose own line is down. The
wire protocol is [docs/satellite-protocol.md](docs/satellite-protocol.md).
Per server, `fleet.yaml` can narrow what the satellites do: `reach_ips`
(the addresses of `ips` they probe, when some serve no web), `reach_skip`
(checks not to run) and `reach_sites` (hosted sites to check by name).

**Registration.** Nothing is configured per device. A satellite names itself
(a Pi from its serial number and MAC, a container from a random id kept in
its volume), makes its own secret, sends only the secret's bcrypt hash, and
waits:

```sh
./obsctl satellite pending       # who is waiting: device, kind, pairing code, ISP
./obsctl satellite approve ABCD-EFGH --id sin-home-01 --site "Singapore" --host "Alice"
./obsctl satellite reject <device> [--block]
./obsctl satellite revoke <id>
./obsctl satellite rename <id> <new-id> [--site S] [--host H]
./obsctl satellite list
```

`rename` gives an approved satellite a readable id (approving without
`--id` names it after its device). Editing `id` in `satellites.yaml` alone
is not enough: the credential is filed under the id. The satellite picks up
its new id by itself within a minute; its history so far stays under the old
one. The *Reachability* dashboard's satellite table shows each one's version
and whether it is the newest published (satellite-api checks ghcr.io and
the Android app's `latest.json` every 10 minutes); **SatelliteOutdated** (info) fires
after two days behind.

Approving writes the entry in `satellites.yaml` (the format is in
`satellites.example.yaml`; site, host, interval, checks and availability may
be edited there) and takes effect at the satellite's next poll, without a
reload. The pairing code is also shown on the device (`elpan-satellite id`,
the app's screen), for when you want to be sure the entry is the box in
front of you. For a box you are about to post, `./obsctl satellite approve
<device> --preapprove --kind rpi --id ...` lets its first registration in on
arrival. The pending list flags a re-flashed card (same device, new
credential: approving keeps its id and history), a card moved to another
board, and two boxes claiming one identity (refused without `--force`).
`SATELLITE_REGISTRATION` in `.env` is `open` (anything may ask; nothing
gets in unapproved), `preapproved`, or `off`.

**Which ISP.** A satellite's ISP is whatever carried its probes in that
round, looked up from the address the server saw: a router that fails over,
a new provider, a phone on another SIM are all followed with nothing to
edit. The lookup needs an ASN database: `./obsctl geoip` fetches DB-IP's
[IP to ASN Lite](https://db-ip.com/db/lite.php) (free, CC BY 4.0; run it
monthly) into `local/geoip/asn.mmdb`; MaxMind's GeoLite2-ASN works too.
`local/satellite/isps.yaml` gives the networks of your customers short names
and a line type (`mobile` puts a satellite on its metered interval), and says
which to keep covered and which page; the format is in `satellite/isps.yaml`,
which ships empty. `local/satellite/networks.yaml` maps ranges the database
does not know (a lab, a correction). Without a database every satellite is
its own column.

**Satellites that are not always on.** `availability` in `satellites.yaml`
says when a satellite is expected to report: `auto` (the default) learns it
from three weeks of its own history, `schedule` takes the hours a contract
gives (`{tz: Asia/Singapore, hours: ["mon-fri 08:00-17:00"]}`), `always`,
`none`. **SatelliteSilent**, **SatelliteBlind** and **IspUncovered** only
fire while a satellite is expected online. A satellite queues rounds it
could not deliver (24 h) and sends them late; VictoriaMetrics takes them,
and the satellite's `flushed` call resets the query cache so they show.

**The stack's own satellite.** With `COMPOSE_PROFILES=satellite` in `.env`,
`satellite-center` runs the satellite image here, on this box's network, as
the reference row of the matrix. Approve it once with `./obsctl satellite
approve --center`.

**Privacy.** A satellite's public address is looked up and dropped, never
stored as a label; what is kept is the ASN and the ISP's name. Caddy's
access log (container stdout) does hold connection addresses, as it does for
every request.

`tests/satellite-smoke.sh [ca-bundle]` runs the protocol end to end with a
throwaway satellite.

## Dashboards

*Fleet* (one row per server, worst first; the page that stays open on a
screen), *Server* (everything about one), *Panel internals*, *Mail*
(queues, rspamd, Postfix, Dovecot, the blocklist matrices: addresses
against the IP lists, names against the domain lists), *DNSBL* (every
server against the blocklists: the listings now and since when, servers ×
lists, every address and name, whether each list still answers us, and the
history), *Web edge*
(edge status classes, nginx, HAProxy, Apache per instance, TCP),
*DNS* (PowerDNS, the resolver, publication state, the SOA probe),
*DNS cluster* (a cluster's secondaries, members and primary),
*Backups & certificates*, *Versions*, *Reachability* (the satellites:
server × ISP, failures by result, latency by ISP, the ISPs' DNS answers,
the satellites and who is waiting for approval). *Panel internals*, *Mail*,
*DNSBL*, *Web edge* and *DNS* take several servers, or All (their
default): every panel then merges them, counts and rates summed, latencies,
ages and states the worst, and the blocklist matrices show every server's
rows. They are written by
`grafana/build.py` (plain Python, no dependencies): edit it, run
`python3 grafana/build.py`, commit the JSON. Dashboards of your own go in
`local/grafana/dashboards/` (a *Local* folder in Grafana, editable there);
community dashboards for PostgreSQL, Redis/Valkey, rspamd, PowerDNS, nginx
and HAProxy work against the exporters' upstream names: import them there.

## Extending

Nothing in the repository needs editing to extend it. `./obsctl init`
creates `local/`, which is not committed, and every service reads its part:

| Path | Read by | For |
|---|---|---|
| `.env` | everything | the settings in `.env.example` |
| `fleet.yaml` | `./obsctl render` | the registry |
| `local/caddy/global/*.caddy` | Caddy | global options (an ACME CA of your own) |
| `local/caddy/sites/*.caddy` | Caddy | more sites (a log endpoint later, say) |
| `local/vmagent/*.yaml` | vmagent | scrape configs of your own, each file a YAML list of them |
| `local/vmalert/*.yaml` | vmalert | rule groups of your own |
| `local/alertmanager.yaml`, `local/alertmanager/` | Alertmanager | your receivers and their secrets |
| `local/blackbox.yaml` | `./obsctl render` | more probe modules |
| `local/unbound/*.conf` | unbound | resolver settings |
| `satellites.yaml` | satellite-api | the satellite registry (written by `./obsctl satellite approve`) |
| `local/satellite/isps.yaml`, `local/satellite/networks.yaml` | satellite-api | ISP names and line types; address ranges the ASN database does not know |
| `local/geoip/asn.mmdb` | satellite-api | the ASN database (`./obsctl geoip`) |
| `local/grafana/dashboards/` | Grafana | your dashboards |
| `compose.override.yaml` | Compose | anything else: another service, a mount, a limit |

Examples of what fits the design:

- **A server in pull mode** (`MODE=pull` on the server): a scrape config in
  `local/vmagent/` against its TLS endpoint, with the `elpan_server_id`
  label set in `static_configs`.
- **Logs**: add VictoriaLogs (or Loki) in `compose.override.yaml`, a
  `logs` pipeline in the gateway with its own exporter, and allow `/v1/logs`
  in Caddy. Servers turn logs on with `--logs` at enrolment. Size it first:
  servers report `elpan_log_bytes_total{stream}`.
- **Another store side by side**: a second exporter in the gateway; no
  server changes.

## Signing in to Grafana with an Elpan identity provider

Grafana can let your operators sign in with their domain-user account on
one of your Elpan servers: the identity provider of a domain is an
OpenID Connect provider, and Grafana is one more application on it. They
then sign in with whatever that provider's policy asks for (two-factor, a
passkey), and leaving the domain takes their Grafana access with it.

[`examples/grafana-elpan-oidc.yaml`](examples/grafana-elpan-oidc.yaml) is
the whole configuration, with the steps at its top:

1. Register an application on the identity provider (panel: the provider,
   **Applications**) with the redirect URI `https://DOMAIN/login/generic_oauth`,
   generate a client secret, and set the `elpan:groups` scope to
   **Mandatory** in its scope policy.
2. The secret goes in `local/grafana/oauth-client-secret`; the issuer and
   the client id in `.env` (`GRAFANA_OIDC_ISSUER`, `GRAFANA_OIDC_CLIENT_ID`).
3. Roles come from the user's Elpan **groups** (the `elpan:groups`
   claim): one group per Grafana role, `grafana-admins@`, `grafana-editors@`
   and `grafana-viewers@` in the file. Put your operators in them in the
   panel; anybody in none of them is refused, so being a user of the
   provider is not enough to get in. Membership is read at every sign-in.
4. Copy the file to `compose.override.yaml` (or merge its `grafana`
   section into yours) and `./obsctl up`.

The local admin keeps the login form as the break-glass for when the
provider is down; the file shows how to hide the form once OIDC works.

## Operations

- `./obsctl ps`, `./obsctl logs [service]`, `./obsctl compose <anything>`.
- **Upgrades**: bump the image tags in `compose.yaml` (they are pinned), then
  `./obsctl up`. VictoriaMetrics v1.158.0 and later write a different index:
  an upgrade from v1.133.0 or later keeps all data searchable, but going back
  afterwards hides what the newer version wrote, so take a snapshot (*Backups*)
  before it; from a version older than v1.133.0, run v1.148.0 once in
  between. **Updating this repository** (`git pull`):
  `./obsctl compose --profile tools build`, then `./obsctl up`, then
  `./obsctl compose restart caddy otelcol vmagent vmalert alertmanager`.
  Their configurations are mounted as single files, and `git pull` replaces
  a file rather than rewriting it, so a running container keeps reading the
  old one (a `caddy reload` reloads the old Caddyfile) until it is restarted.
- **A changed alert rule** (`vmalert/rules/`, `local/vmalert/`) or an
  Alertmanager configuration edited in place: `./obsctl up` asks vmalert
  and Alertmanager to reload, and fails if one refuses (a rule that does not
  parse: `./obsctl check`); the running one keeps its old rules.
- **Backups**: the `vm-data` volume (take a VictoriaMetrics snapshot first:
  `curl -X POST http://127.0.0.1:8428/snapshot/create`), `grafana-data`, `state/`,
  `fleet.yaml`, `satellites.yaml`, `.env` and `local/`.
- **Admin UIs**: VictoriaMetrics (`:8428/vmui`), vmalert (`:8880`) and
  Alertmanager (`:9093`) publish on `ADMIN_BIND` (127.0.0.1 by default);
  reach them with `ssh -L`. Grafana shows alerts and silences without them.
- **Memory**: each container has a `mem_limit` around its expected peak, so
  one runaway is killed alone. VictoriaMetrics' caches are capped at
  `VM_MEMORY_ALLOWED`.
- `./obsctl check` validates `fleet.yaml`, the DNSBL lists and the alert
  rules; `tests/smoke.sh <id> <credential>` pushes a minute of metrics as an
  enrolled server and checks the whole path, including that an imposter and
  a wrong password are refused.

Not here, on purpose: downsampling (VictoriaMetrics' is in its enterprise
edition; 13 months of raw samples is affordable at fleet scale), a log store
(above), mTLS between servers and the gateway (the hardening step if the
fleet outgrows a password map; it changes Caddy only).

## License

Apache License 2.0: the [LICENSE](LICENSE) and [NOTICE](NOTICE) files. It covers
the code, not the Elpan name and logos, which are trademarks of PT Elpan
Solusi Digital.
