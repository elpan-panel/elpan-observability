#!/bin/sh

# This file is part of Elpan software.
#
# (c) PT Elpan Solusi Digital <https://elpan.io>
#
# For the full copyright and license information, please view the LICENSE file
# that was distributed with this source code.

# tests/smoke.sh <server-id> <credential> [ca-bundle]: end to end, on the
# central box. Pushes a minute of metrics through the public endpoint the way
# an Elpan server does (a Collector with the contract's resource attributes
# and a scrape job), then checks in VictoriaMetrics that:
#
#   1. they arrived under elpan_server_id=<server-id>, with job="node" on up;
#   2. a push whose elpan.server.id is not the credential's name was dropped;
#   3. a push with a wrong credential was refused (401).
#
# The test's series (service_version="smoke-test") are deleted afterwards.
#
# <server-id> must be enrolled (./obsctl enroll). Uses docker or podman.
set -eu

cd "$(dirname "$0")/.."
id=${1:?usage: tests/smoke.sh <server-id> <credential> [ca-bundle]}
cred=${2:?usage: tests/smoke.sh <server-id> <credential> [ca-bundle]}
ca=${3:-/etc/ssl/certs/ca-certificates.crt}
[ -f "$ca" ] || ca=/etc/pki/tls/certs/ca-bundle.crt
domain=$(sed -n 's/^DOMAIN=//p' .env | tail -n1)
vm=http://127.0.0.1:8428
image=$(sed -n 's|^ *image: \(.*opentelemetry-collector-contrib.*\)|\1|p' compose.yaml | head -n1)
engine=$(command -v docker || command -v podman)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
imposter=smoke-imposter-$$

# A Collector shaped like an Elpan server's agent (telemetry plan §4.2, §5):
# hostmetrics, a scrape job whose name becomes the job attribute, the
# contract's resource attributes, OTLP/HTTP with basic auth
config() { # <reported id> <password> <own metrics port>
    cat <<EOF
extensions:
  basicauth/client:
    client_auth: {username: "$id", password: "$2"}
receivers:
  host_metrics:
    collection_interval: 5s
    scrapers: {cpu: {}, memory: {}, load: {}}
  prometheus:
    config:
      scrape_configs:
        - job_name: node
          scrape_interval: 5s
          static_configs: [{targets: ["127.0.0.1:$3"]}]
processors:
  transform/job:
    metric_statements:
      - context: datapoint
        statements:
          # On a server the scrape job's name is in service.name; this test
          # scrapes a Collector, whose target_info overrides it, so say it
          - set(datapoint.attributes["job"], "node") where resource.attributes["service.name"] != nil
  resource:
    attributes:
      - {key: service.name, value: elpan, action: upsert}
      - {key: service.version, value: smoke-test, action: upsert}
      - {key: host.name, value: smoke-test, action: upsert}
      - {key: elpan.server.id, value: "$1", action: upsert}
      - {key: elpan.server.tier, value: smoke, action: upsert}
      - {key: elpan.telemetry.version, value: "1", action: upsert}
      - {key: service.instance.id, action: delete}
      - {key: server.address, action: delete}
      - {key: server.port, action: delete}
      - {key: url.scheme, action: delete}
exporters:
  otlp_http:
    endpoint: https://$domain
    auth: {authenticator: basicauth/client}
    tls: {ca_file: /ca.pem}
service:
  extensions: [basicauth/client]
  telemetry:
    metrics:
      readers:
        - pull: {exporter: {prometheus: {host: 127.0.0.1, port: $3}}}
  pipelines:
    metrics:
      receivers: [host_metrics, prometheus]
      processors: [transform/job, resource]
      exporters: [otlp_http]
EOF
}

push() { # <name> <reported id> <password> <seconds> <own metrics port>
    config "$2" "$3" "$5" > "$tmp/$1.yaml"
    "$engine" run -d --rm --name "smoke-$1-$$" --network host \
        -v "$tmp/$1.yaml:/etc/otelcol/config.yaml:ro,z" -v "$ca:/ca.pem:ro,z" \
        "$image" --config=/etc/otelcol/config.yaml >/dev/null
    sleep "$4"
    "$engine" logs "smoke-$1-$$" > "$tmp/$1.log" 2>&1 || true
    "$engine" stop -t 2 "smoke-$1-$$" >/dev/null 2>&1 || true
}

count() { # <promql>: the number of series
    curl -sG "$vm/api/v1/query" --data-urlencode "query=$1" | python3 -c 'import sys,json; print(len(json.load(sys.stdin)["data"]["result"]))'
}

fail=0
check() { # <what> <got> <want>
    if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1 (got $2, want $3)"; fail=1; fi
}

echo "pushing as $id, as $imposter with $id's credential, and with a wrong password..."
push good "$id" "$cred" 40 18881 &
push imposter "$imposter" "$cred" 40 18882 &
push badpw "$id" not-the-password 20 18883 &
wait
sleep 5

check "host metrics arrived as $id" "$(count "system_cpu_time_seconds_total{elpan_server_id=\"$id\"}" | awk '{print ($1 > 0)}')" 1
check "up{job=\"node\"} arrived as $id" "$(count "up{job=\"node\",elpan_server_id=\"$id\",service_version=\"smoke-test\"}")" 1
check "nothing arrived as $imposter" "$(count "{elpan_server_id=\"$imposter\"}")" 0
check "the wrong password was refused" "$(grep -c '401' "$tmp/badpw.log" | awk '{print ($1 > 0)}')" 1
if [ $fail = 1 ]; then
    echo "--- what arrived as $id:"
    curl -sG "$vm/api/v1/series" --data-urlencode "match[]={elpan_server_id=\"$id\",service_version=\"smoke-test\",__name__=~\"up|system_cpu.*\"}" | python3 -c 'import sys,json; [print(s) for s in json.load(sys.stdin)["data"][:5]]'
    for f in good imposter badpw; do echo "--- $f"; grep -iE "error|warn" "$tmp/$f.log" | tail -n 5 | cut -c1-300; done
fi
curl -s "$vm/api/v1/admin/tsdb/delete_series" --data-urlencode 'match[]={service_version="smoke-test"}' >/dev/null
exit $fail
