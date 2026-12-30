# elpan-observability

The central side of Elpan telemetry: a compose stack that receives what
Elpan servers push (OTLP/HTTP), stores it in VictoriaMetrics, alerts on it,
and probes every server from outside. A reference implementation users fork
and extend; README.md is its documentation and must stay true.

The contract it consumes is elpan-issues `plans/telemetry.md` (§5: names, labels, jobs); the design
is elpan-issues `plans/observability-central.md`. Metric and label names in
the rules and dashboards come from there. When a name here and a name a
server actually sends disagree, find out which side is wrong; do not paper
over it with a regex.

## Layout

| Path | What |
|---|---|
| `compose.yaml` | the stack; images pinned |
| `obsctl` | the operator's CLI (init, up, render, enroll, revoke, check) |
| `tools/obstools/` | `cli.py` (registry → `generated/`, enrolment), `registry.py`, `dnsbl.py` (the DNSBL exporter), `satellite.py` (satellite-api), `satellites.py` (their registry, ISP lookup, schedules), `satcli.py` (`obsctl satellite`); built into one image |
| `examples/generic-host/` | the generic agent for a host that is not an Elpan server (node_exporter + otelcol-contrib, podman health, freshness rules); README "Monitoring a host that is not an Elpan server" |
| `docs/satellite-protocol.md` | the wire contract with the reachability satellites (repo elpan-observability-satellite); change both sides together |
| `satellite/isps.yaml` | ASN → ISP name and line type |
| `caddy/`, `otelcol/`, `vmagent/`, `vmalert/rules/`, `alertmanager/`, `blackbox/`, `unbound/`, `dnsbl/` | each service's configuration |
| `grafana/build.py` | writes `grafana/dashboards/*.json`; edit the Python, run it, commit both |
| `tests/smoke.sh`, `tests/satellite-smoke.sh` | end to end through the public endpoint: a server's push; a satellite's registration, approval, config and push |
| `fleet.yaml`, `satellites.yaml`, `.env`, `state/`, `generated/`, `local/`, `compose.override.yaml` | the operator's, not committed |

## In the elpan-dev lab

The lab runs this clone in the `obs` instance (`/opt/elpan-observability`,
podman + docker-compose), at `https://obs.lab.test`; VictoriaMetrics' API is
`http://obs.lab.test:8428` from the host. The lab's `.env`, `fleet.yaml`,
`local/` and `compose.override.yaml` are written by elpan-dev's
`provision/obs.sh`. From the elpan-dev root:

```
./elpan-dev instance exec obs --root -- bash -c 'cd /opt/elpan-observability && OBSCTL_COMPOSE="podman compose" ./obsctl up'
./elpan-dev instance exec obs --root -- bash -c 'cd /opt/elpan-observability && OBSCTL_COMPOSE="podman compose" ./obsctl logs otelcol'
```

## Rules

- Every change keeps `./obsctl check` passing; a change to a rule or a
  dashboard query is checked against the lab's VictoriaMetrics (the query
  must parse and, where the data exists, return series).
- Never commit `.env`, `state/` or a credential.
- No per-tenant label is ever stored: the gateway's filter is the second line
  of that rule, after the contract.
