# The satellite protocol

What a reachability satellite and this central server say to each other.
This page is the wire contract both sides are written against. The
reference satellite is [elpan-observability-satellite](https://github.com/elpan-panel/elpan-observability-satellite).

Everything is under `https://DOMAIN/satellite/v1/`, JSON in and out unless
stated, UTF-8. A satellite verifies the server's certificate (against the
system roots plus, optionally, a CA file of its own).

## Identity

| Item | Form |
|---|---|
| device id | `rpi-<serial>-<mac>`, `oci-<26 base32>`, `android-<26 base32>`: lowercase, `^(rpi\|oci\|android)-[a-z0-9-]{4,80}$`. Stable for the hardware (Pi) or the state volume / app data |
| secret | 32 random bytes, base64url without padding (43 characters). Made by the satellite on first start, kept beside the device id, never sent except as the basic-auth password |
| credential hash | bcrypt of the secret's 43 characters, cost 10 (`$2a$`, `$2b$` or `$2y$`). Made once by the satellite and sent at registration; it is what Caddy checks |
| pairing code | the first 8 characters of base32 (RFC 4648, uppercase, no padding) of SHA-256 of the secret's 43 characters, shown as `XXXX-XXXX` |
| satellite id | given at approval (`^[a-z0-9][a-z0-9-]{0,62}$`): the basic-auth username and `elpan.satellite.id` |

## `POST /satellite/v1/register`, no authentication

```json
{"device": "rpi-10000000a3b4c5d6-dca632a1b2c3", "kind": "rpi",
 "credential_hash": "$2b$10$…", "pairing": "ABCD-EFGH",
 "hardware": "Raspberry Pi Model B Plus Rev 1.2", "version": "0.1.0"}
```

`kind` is `rpi`, `oci`, `android`, or `center` for the stack's own
satellite (an `oci-` device id; approved with `./obsctl satellite approve
--center`). `hardware` and `version` are free text, at most 128 characters
each. The body is at most 4 KiB.

| Status | Body | Meaning |
|---|---|---|
| 200 | `{"state": "pending", "poll": 60}` | listed, waiting for the operator; ask again in `poll` seconds |
| 200 | `{"state": "approved", "id": "sin-home-01"}` | use `id` and the secret as basic auth from now on |
| 200 | `{"state": "rejected", "poll": 3600}` | refused for now; ask again much later |
| 400 | `{"error": "…"}` | malformed; fix and retry |
| 403 | `{"state": "closed"}` | registration is off here, or this device is not pre-approved; ask again in an hour |
| 429 | `Retry-After` header | too many requests from this address or device |

`approved` is answered only when `credential_hash` is the one approved for
that device. A satellite that gets a 401 on any authenticated call goes
back to registering, with the same device id and secret.

## `GET /satellite/v1/config`, basic auth

At start, on every local network change, and hourly.

```json
{
  "satellite": {"id": "sin-home-01", "kind": "rpi", "interval": 60, "interval_metered": 900,
                "metered_budget_bytes": 524288000},
  "network": {"address_seen": true, "prefix": "198.51.100.0/24", "asn": 64496,
              "org": "Example Fiber Ltd", "isp": "Example Fiber", "type": "fixed"},
  "control": {"url": "https://obs.example.net/.well-known/elpan/ping"},
  "targets": [
    {"server": "srv1", "name": "control.srv1.example",
     "addresses": ["203.0.113.10", "2001:db8::10"],
     "checks": ["dns", "http", "https", "site"],
     "sites": ["https://www.example.com/"]}
  ]
}
```

- `interval` is seconds between rounds on an unmetered network,
  `interval_metered` on a metered one (the platform says so, or the ISP's
  `type` is `mobile`).
- `metered_budget_bytes` is what the satellite may move in a calendar month
  (UTC) while metered; 0 is no limit. A metered satellite spreads the
  targets over rounds to stay under it: the control every round, each
  target's checks in turn, so every target is still checked, less often. It
  counts the bytes of its own connections (probes and the central server)
  and reports them as `elpan.satellite.data`; when the month's budget is
  spent it checks only the control until the month turns.
- `network` is the request's source address looked up (§ network below);
  the address itself is not returned.
- `control` answers the same ping as a server (below), from the central
  server: the satellite's own line, not ours to judge.
- `updates` (optional) says where this operator publishes satellite
  software: `android` is the URL of the app's `latest.json`
  (`{"versionCode", "versionName", "url", "sha256"}`). The app checks it at
  most daily on an unmetered network and offers the update; nothing is
  built into the app.
- `checks` is a subset of `dns`, `http`, `https`, `site`, `h3`, `icmp`,
  `tcp:<port>`; a satellite skips the ones it does not implement, and the
  ones its platform does not allow (`icmp` without unprivileged ICMP
  sockets) without reporting them.
  - `h3`: HTTP/3 over QUIC to each address, SNI the name, the ping with a
    nonce. Its phases are `connect` (the QUIC and TLS handshake together),
    `ttfb` and `total`.
  - `icmp`: one echo request to each address. Its phases are `total` only.

## `POST /satellite/v1/network`, basic auth

```json
{"addresses": ["198.51.100.2", "2001:db8:a:1::5"]}
```

At most 64 addresses. Answer, in the same order:

```json
{"networks": [
  {"address": "198.51.100.2", "prefix": "198.51.100.0/24", "asn": 64496,
   "org": "Example Fiber Ltd", "isp": "Example Fiber", "type": "fixed"},
  {"address": "2001:db8:a:1::5", "prefix": "2001:db8:a::/48", "asn": 64496, "…": "…"}
]}
```

An address the database does not know comes back with `"asn": 0`, `"isp":
"unknown"`, `"type": "unknown"` and the address itself as a /32 or /128
prefix. The satellite caches answers by prefix for 24 hours. Nothing is
logged or kept.

`type` is `fixed`, `mobile` or `unknown`. `isp` is a short name from the
operator's `isps.yaml`, or `AS<n> <org>` for an ASN it does not list.

## `POST /satellite/v1/metrics`, basic auth

OTLP/HTTP (`application/x-protobuf` or `application/json`, `Content-Encoding:
gzip` allowed), as the OpenTelemetry specification defines it. 200 is
accepted; 400 is a bad payload (drop it); 401 means register again; 413 means
split it; 429 and 5xx are retried with backoff.

One request per round (or per flushed batch). One `ResourceMetrics` per ISP
the round's probes left from, with these resource attributes (strings):

| Attribute | Value |
|---|---|
| `elpan.satellite.id` | the satellite id (must equal the basic-auth user, or the datapoints are dropped) |
| `elpan.satellite.kind` | `rpi`, `oci`, `android`, `center` |
| `elpan.satellite.version` | the software version |
| `elpan.net.asn`, `elpan.net.isp`, `elpan.net.type` | from the network lookup; `0`/`unattributed`/`unknown` for failures that cannot be attributed |
| `network.connection.type` | `wired`, `wifi`, `cell` (when known) |
| `network.connection.subtype`, `network.carrier.name`, `network.carrier.mcc`, `network.carrier.mnc` | phones |

Which ISP a datapoint is filed under:

- a successful ping, under the ISP of its `you`;
- anything without a `you` (a failure; a `dns`, `tcp:<port>` or `icmp`
  check; a site that is not a ping), under the ISP of the same round's
  successful pings in its address family;
- a `no_family` result, when its family saw no ISP (as it does not: the
  vantage network has no route in it), under the other family's ISP if that
  family saw exactly one;
- `unattributed` when its family saw no ISP, or two (a failover during the
  round, or a router balancing two lines), and for `no_family` when the
  other family did too.

Gauges only, every datapoint stamped with the time of its round. No other
metric names pass the gateway. The VictoriaMetrics name is in brackets.

| Metric | Unit | Datapoint attributes | Value |
|---|---|---|---|
| `elpan.reach.success` [`elpan_reach_success`] | | `elpan.server.id`, `target`, `address`, `family`, `check` | 0/1 |
| `elpan.reach.result` [`elpan_reach_result`] | | same + `result` | 1 |
| `elpan.reach.duration` [`elpan_reach_duration_seconds`] | `s` | same + `phase` (`dns`, `connect`, `tls`, `ttfb`, `total`) | seconds |
| `elpan.satellite.control.success` [`elpan_satellite_control_success`] | | `family` | 0/1 |
| `elpan.satellite.round.duration` [`elpan_satellite_round_duration_seconds`] | `s` | | the round's wall time |
| `elpan.satellite.data` [`elpan_satellite_data_bytes`] | `By` | | bytes the round moved |
| `elpan.satellite.load` [`elpan_satellite_load`] | | | the 1-minute load average |
| `elpan.satellite.undervoltage` [`elpan_satellite_undervoltage`] | | | 0/1, Pi only |
| `elpan.satellite.offline` [`elpan_satellite_offline_seconds`] | `s` | `reason` (`no_link`, `no_address`, `no_route`, `uplink`) | length of an offline span, stamped at its end |

- `target` is the name probed; `address` the IP dialled (empty for `dns`
  and `site`); `family` `ipv4` or `ipv6`; `check` one of the checks above.
- `result` is one of `ok`, `dns_nxdomain`, `dns_servfail`, `dns_timeout`,
  `dns_mismatch`, `net_unreachable`, `tcp_timeout`, `tcp_refused`,
  `tcp_reset`, `tls_timeout`, `tls_reset`, `tls_untrusted`,
  `tls_name_mismatch`, `http_timeout`, `http_refused`, `http_status`,
  `http_body`, `quic_timeout` (no QUIC handshake: UDP blocked or dropped),
  `quic_error`, `icmp_timeout`, `no_family`, `error`.
- A `no_family` result has `success` 1: no IPv6 at the vantage is not a
  failure of ours. It reports no durations.
- **Busy rounds report no durations.** When the satellite's own CPU is busy
  (the 1-minute load average above 1.5 per core), its handshakes take
  longer than the network does. Such a round still reports `success` and
  `result` for every check, and `elpan.satellite.load`, but no
  `elpan.reach.duration`.
- **No rounds on an unsynchronised clock.** A satellite does not probe
  until its clock is synchronised (the kernel says so, or it agrees within
  two minutes with the `Date` of the central server's answer): certificate
  checks and timestamps depend on it. It keeps registering and fetching its
  config meanwhile.

## `POST /satellite/v1/flushed`, basic auth

No body; 204. Sent after a batch of late rounds has been accepted, so the
central server resets VictoriaMetrics' query cache and the late samples show.

## The ping

`GET https://<name or address>/.well-known/elpan/ping?n=<nonce>` (and
`http://` on 80): every Elpan server's edge answers it (the telemetry
contract, elpan-issues `plans/telemetry.md` §5.5), and so
does this central server, as the satellites' control:

```json
{"elpan":"ping","n":"<nonce>","addr":"<local address>","you":"<client address>","t":1761300000.123}
```

`n` is optional, `[A-Za-z0-9_-]{1,64}`, echoed; anything else is a 400. A
200 whose body does not parse or does not echo the nonce is `http_body`
(something else answered). `you` is the public address the probe left from,
the input to the network lookup. On the central server `addr` may be empty.
