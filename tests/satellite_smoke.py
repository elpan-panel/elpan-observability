# This file is part of Elpan software.
#
# (c) PT Elpan Solusi Digital <https://elpan.io>
#
# For the full copyright and license information, please view the LICENSE file
# that was distributed with this source code.

"""tests/satellite-smoke.sh runs this in the tools container (repository at
/work, on the stack's network): the satellite protocol end to end through the
public endpoint (docs/satellite-protocol.md). A throwaway satellite

  1. pings the central server (the control) and gets its own address back;
  2. registers and is pending; a wrong body is a 400;
  3. is approved (obstool satellite approve, as the operator would) and is
     then "approved" on its next registration;
  4. gets its config, and a network lookup;
  5. pushes a round over OTLP: it arrives in VictoriaMetrics under its id,
     while a datapoint claiming another satellite's id and a metric outside
     the reachability families are dropped, and a wrong password is a 401;
  6. is revoked, after which its credential is refused.

Its series (elpan_satellite_version="smoke-test") are deleted afterwards.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import ssl
import subprocess
import sys
import time
import types
import urllib.error
import urllib.parse
import urllib.request

import bcrypt

ENDPOINT = sys.argv[1]
CA = sys.argv[2] if len(sys.argv) > 2 else None
VM = os.environ.get("VM_URL", "http://victoriametrics:8428")
SID = f"smoke-{os.getpid()}"
ctx = ssl.create_default_context(cafile=CA) if CA else ssl.create_default_context()
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
failed = 0


def check(ok: bool, what: str) -> None:
    global failed
    print(("ok    " if ok else "FAIL  ") + what)
    failed += not ok


def call(method: str, path: str, body=None, user: str | None = None, password: str | None = None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(ENDPOINT + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if user:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode())
    try:
        with opener.open(req, timeout=20) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw.strip().startswith(("{", "[")) else raw)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def vm(query: str) -> list:
    url = VM + "/api/v1/series?" + urllib.parse.urlencode({"match[]": query, "start": int(time.time()) - 600})
    with urllib.request.urlopen(url, timeout=20) as r:
        return json.load(r)["data"]


def obstool(*args: str) -> str:
    return subprocess.run(["python3", "-m", "obstools.cli", *args], capture_output=True, text=True, check=True).stdout


secret = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
digest = base64.b32encode(hashlib.sha256(secret.encode()).digest()).decode()
pairing = digest[:4] + "-" + digest[4:8]
device = "oci-" + base64.b32encode(os.urandom(16)).decode().lower().rstrip("=")[:26]
reg = {"device": device, "kind": "oci", "credential_hash": bcrypt.hashpw(secret.encode(), bcrypt.gensalt(10)).decode(),
       "pairing": pairing, "hardware": "smoke test", "version": "smoke-test"}

code, body = call("GET", "/.well-known/elpan/ping?n=smoke1")
check(code == 200 and isinstance(body, dict) and body.get("n") == "smoke1" and body.get("you"),
      f"the control ping echoes the nonce and the caller's address ({code})")
code, _ = call("GET", "/.well-known/elpan/ping?n=%3Cx%3E")
check(code == 400, f"a bad nonce is a 400 ({code})")

code, _ = call("POST", "/satellite/v1/register", dict(reg, credential_hash="x"))
check(code == 400, f"a malformed registration is a 400 ({code})")
code, body = call("POST", "/satellite/v1/register", reg)
check(code == 200 and body.get("state") == "pending", f"registration is pending ({code} {body})")
code, _ = call("GET", "/satellite/v1/config", user=SID, password=secret)
check(code == 401, f"not approved yet: the config is refused ({code})")

out = obstool("satellite", "approve", pairing, "--id", SID, "--site", "smoke test")
check(SID in out, "approved by pairing code")
code, body = call("POST", "/satellite/v1/register", reg)
check(code == 200 and body == {"state": "approved", "id": SID}, f"registration now answers approved ({body})")

code, body = call("GET", "/satellite/v1/config", user=SID, password=secret)
check(code == 200 and body["satellite"]["id"] == SID and "targets" in body and body["control"]["url"].endswith("/.well-known/elpan/ping"),
      f"config ({code})")
code, body = call("POST", "/satellite/v1/network", {"addresses": ["192.0.2.1"]}, user=SID, password=secret)
check(code == 200 and body["networks"][0]["address"] == "192.0.2.1", f"network lookup ({code})")
code, _ = call("GET", "/satellite/v1/config", user=SID, password="wrong")
check(code == 401, f"a wrong password is a 401 ({code})")
code, _ = call("GET", "/satellite/v1/config", user="center", password=secret)
check(code == 401, f"another satellite's name is a 401 ({code})")


def attrs(d: dict) -> list:
    return [{"key": k, "value": {"stringValue": v}} for k, v in d.items()]


def push(claim: str) -> int:
    now = str(int(time.time() * 1e9))
    dp = lambda v, a: {"timeUnixNano": now, "asDouble": v, "attributes": attrs(a)}  # noqa: E731
    base = {"elpan.server.id": "smoke", "target": "smoke.invalid", "address": "192.0.2.1", "family": "ipv4", "check": "https"}
    payload = {"resourceMetrics": [{
        "resource": {"attributes": attrs({"elpan.satellite.id": claim, "elpan.satellite.kind": "oci",
                                          "elpan.satellite.version": "smoke-test", "elpan.net.isp": "smoke"})},
        "scopeMetrics": [{"scope": {"name": "elpan-satellite"}, "metrics": [
            {"name": "elpan.reach.success", "gauge": {"dataPoints": [dp(1, base)]}},
            {"name": "elpan.reach.duration", "unit": "s", "gauge": {"dataPoints": [dp(0.01, dict(base, phase="ttfb"))]}},
            {"name": "elpan.satellite.control.success", "gauge": {"dataPoints": [dp(1, {"family": "ipv4"})]}},
            {"name": "system.cpu.time", "unit": "s", "gauge": {"dataPoints": [dp(1, {})]}},
        ]}]}]}
    code, _ = call("POST", "/satellite/v1/metrics", payload, user=SID, password=secret)
    return code


check(push(SID) == 200, "a round is accepted")
check(push("center") == 200, "a round claiming another satellite is accepted at the door (and dropped behind it)")
time.sleep(10)
mine = vm('{elpan_satellite_version="smoke-test"}')
names = {s["__name__"] for s in mine}
check({"elpan_reach_success", "elpan_reach_duration_seconds", "elpan_satellite_control_success"} <= names,
      f"the round is in VictoriaMetrics under the expected names ({sorted(names)})")
check(all(s.get("elpan_satellite_id") == SID for s in mine), "only under its own id (the claimed one was dropped)")
check(not any(n.startswith("system_") for n in names), "a metric outside the reachability families was dropped")

out = obstool("satellite", "revoke", SID)
check("revoked" in out, "revoked")
code, _ = call("GET", "/satellite/v1/config", user=SID, password=secret)
check(code == 401, f"after revoke the credential is refused ({code})")

urllib.request.urlopen(urllib.request.Request(
    VM + "/api/v1/admin/tsdb/delete_series?" + urllib.parse.urlencode({"match[]": '{elpan_satellite_version="smoke-test"}'}),
    method="POST"), timeout=20).read()
print("failed:", failed)
sys.exit(1 if failed else 0)
