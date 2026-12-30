# This file is part of Elpan software.
#
# (c) PT Elpan Solusi Digital <https://elpan.io>
#
# For the full copyright and license information, please view the LICENSE file
# that was distributed with this source code.

"""obstool satellite: the operator's side of satellite registration
(reachability plan §2.2, docs/satellite-protocol.md).

    satellite pending                   who is waiting for approval
    satellite approve <device|pairing> [--id ID] [--site S] [--host H] [--force]
    satellite approve --center          the stack's own satellite (kind center)
    satellite approve <device> --preapprove --kind K --id ID ...
                                        before it registers: its first credential wins
    satellite reject <device|pairing> [--block]
    satellite revoke <id>               withdraw an approved satellite
    satellite rename <id> <new-id> [--site S] [--host H]
                                        give an approved satellite another id
    satellite list                      the registry
    satellite qr                        the endpoint as a QR code, for the app
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
import urllib.request

from . import satellites as sr

API = "http://satellite-api:8080"


def add_parser(sub) -> None:
    p = sub.add_parser("satellite", help="the reachability satellites")
    ss = p.add_subparsers(dest="satcmd", required=True)
    ss.add_parser("pending")
    a = ss.add_parser("approve")
    a.add_argument("device", nargs="?")
    a.add_argument("--id")
    a.add_argument("--site", default="")
    a.add_argument("--host", default="")
    a.add_argument("--kind", choices=sr.KINDS)
    a.add_argument("--center", action="store_true")
    a.add_argument("--preapprove", action="store_true")
    a.add_argument("--force", action="store_true")
    r = ss.add_parser("reject")
    r.add_argument("device")
    r.add_argument("--block", action="store_true")
    v = ss.add_parser("revoke")
    v.add_argument("id")
    n = ss.add_parser("rename")
    n.add_argument("id")
    n.add_argument("new_id")
    n.add_argument("--site")
    n.add_argument("--host")
    ss.add_parser("list")
    ss.add_parser("qr")


def pending() -> dict:
    """satellite-api's view (approved and rejected devices left out); the raw
    file when the stack is not running."""
    try:
        with urllib.request.urlopen(API + "/pending", timeout=5) as r:
            return json.load(r)
    except OSError:
        return sr.read_json(sr.PENDING, {})


def ago(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


def show_pending() -> None:
    p = pending()
    if not p:
        print("nobody is waiting")
        return
    print(f"{'DEVICE':<44} {'KIND':<8} {'PAIRING':<10} {'ISP':<24} {'FIRST SEEN (UTC)':<17} NOTE")
    for d, e in sorted(p.items(), key=lambda kv: kv[1].get("first_seen", 0)):
        print(f"{d:<44} {e.get('kind', ''):<8} {e.get('pairing', ''):<10} {e.get('isp', '')[:24]:<24} "
              f"{ago(e.get('first_seen', 0)):<17} {e.get('note', '')}")
        if e.get("hardware") or e.get("version"):
            print(f"{'':<44} {e.get('hardware', '')} {e.get('version', '')}".rstrip())


def find_pending(p: dict, key: str) -> tuple[str, dict]:
    if key in p:
        return key, p[key]
    hits = [(d, e) for d, e in p.items() if e.get("pairing", "").upper() == key.upper()]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        sys.exit(f"pairing code {key} matches {len(hits)} devices; use the device id")
    sys.exit(f"{key}: no pending device or pairing code by that name (./obsctl satellite pending)")


def approve(args) -> None:
    sats = sr.load()
    creds = sr.read_credentials()
    today = dt.date.today().isoformat()

    if args.preapprove:
        if not args.device or not sr.DEVICE_ID.match(args.device):
            sys.exit(f"--preapprove needs the device id ({sr.DEVICE_ID.pattern})")
        if not args.kind or not args.id:
            sys.exit("--preapprove needs --kind and --id")
        if any(s.device == args.device for s in sats):
            sys.exit(f"{args.device} is already in satellites.yaml")
        if any(s.id == args.id for s in sats):
            sys.exit(f"satellite id {args.id} is taken")
        if not sr.SATELLITE_ID.match(args.id):
            sys.exit(f"--id must match {sr.SATELLITE_ID.pattern}")
        sats.append(sr.Satellite(id=args.id, device=args.device, kind=args.kind, site=args.site,
                                 host=args.host, approved=today, preapproved=True))
        sr.save(sats)
        print(f"preapproved {args.device} as {args.id}: its first registration is approved on arrival")
        return

    p = pending()
    if args.center:
        centers = [(d, e) for d, e in p.items() if e.get("kind") == "center"]
        if len(centers) != 1:
            sys.exit(f"{len(centers)} pending satellites of kind center; approve one by its device id")
        device, e = centers[0]
        sid = args.id or "center"
    else:
        if not args.device:
            sys.exit("approve: give a device id or pairing code (or --center)")
        device, e = find_pending(p, args.device)
        sid = args.id
    note = str(e.get("note", ""))
    if note.startswith("conflict") and not args.force:
        sys.exit(f"{device}: {note}. If you are sure, --force")

    existing = next((s for s in sats if s.device == device), None)
    moved_from = None
    if note.startswith("card from "):
        moved_from = next((s for s in sats if s.id == note[len("card from "):]), None)
    keep = existing or moved_from
    if keep is not None:
        # same satellite, new credential or new hardware: keep its id and history
        if sid and sid != keep.id:
            sys.exit(f"{device} is {keep.id}; approving keeps that id (revoke it first to start over)")
        sid = keep.id
        keep.device = device
        keep.preapproved = False
    else:
        sid = sid or device
        if not sr.SATELLITE_ID.match(sid):
            sys.exit(f"--id must match {sr.SATELLITE_ID.pattern}")
        if any(s.id == sid for s in sats):
            sys.exit(f"satellite id {sid} is taken")
        sats.append(sr.Satellite(id=sid, device=device, kind=str(e.get("kind")), site=args.site,
                                 host=args.host, approved=today))
    if keep is not None and (args.site or args.host):
        keep.site = args.site or keep.site
        keep.host = args.host or keep.host
    creds[sid] = e["credential_hash"]
    sr.write_credentials(creds)
    sr.save(sats)
    tofu = sr.read_json(sr.TOFU, {})
    print(f"approved {device} as {sid}" + (f" ({note})" if note else "") +
          "; it is let in at its next poll" + (" (tofu entry left in place)" if device in tofu else ""))


def reject(args) -> None:
    p = pending()
    if args.block and args.device not in p and sr.DEVICE_ID.match(args.device):
        device, e = args.device, {}       # block a device that is not asking right now
    else:
        device, e = find_pending(p, args.device)
    rejected = sr.read_json(sr.REJECTED, {})
    if args.block:
        rejected[device] = {"block": True, "at": int(time.time())}
    else:
        if not e:
            sys.exit(f"{device} is not pending")
        rejected[device] = {"credential_hash": e["credential_hash"], "until": int(time.time()) + 86400}
    sr.write_json(sr.REJECTED, rejected)
    print(f"{'blocked' if args.block else 'rejected'} {device}" +
          ("" if args.block else ": hidden for a day, or until it comes back with a new credential"))


def rename(args) -> None:
    """The id is the satellite's basic-auth user and the label on its series,
    and the credential is filed under it: both move together. The satellite
    learns its new id on its own: its next request under the old one is
    refused, it registers again, and registration answers approved with the
    new id (the same device, the same credential)."""
    sats = sr.load()
    s = next((x for x in sats if x.id == args.id), None)
    if s is None:
        sys.exit(f"{args.id}: no such satellite")
    new = args.new_id
    if new != s.id:
        if not sr.SATELLITE_ID.match(new):
            sys.exit(f"the new id must match {sr.SATELLITE_ID.pattern}")
        if any(x.id == new for x in sats):
            sys.exit(f"satellite id {new} is taken")
        creds = sr.read_credentials()
        if s.id in creds:
            creds[new] = creds.pop(s.id)
            sr.write_credentials(creds)
        s.raw.pop("id", None)
        s.id = new
    if args.site is not None:
        s.site = args.site
    if args.host is not None:
        s.host = args.host
    sr.save(sats)
    if new != args.id:
        print(f"renamed {args.id} to {new}: it switches at its next request (within a minute or so); "
              f"its history so far stays under {args.id}")
    else:
        print(f"updated {new}")


def revoke(sid: str) -> None:
    sats = sr.load()
    s = next((x for x in sats if x.id == sid), None)
    if s is None:
        sys.exit(f"{sid}: no such satellite")
    creds = sr.read_credentials()
    creds.pop(sid, None)
    sr.write_credentials(creds)
    sr.save([x for x in sats if x.id != sid])
    tofu = sr.read_json(sr.TOFU, {})
    if tofu.pop(s.device, None) is not None:
        sr.write_json(sr.TOFU, tofu, 0o600)
    print(f"revoked {sid} ({s.device}): refused from now on; if it is still running it registers again "
          f"and shows in ./obsctl satellite pending (reject --block keeps it out)")


def list_sats() -> None:
    sats = sr.load()
    creds = sr.effective_credentials(sats)
    print(f"{'ID':<20} {'KIND':<8} {'AVAILABILITY':<12} {'APPROVED':<11} {'CRED':<5} {'SITE':<20} HOST")
    for s in sats:
        print(f"{s.id:<20} {s.kind:<8} {s.availability:<12} {s.approved:<11} "
              f"{'yes' if s.id in creds else 'no':<5} {s.site[:20]:<20} {s.host}")


def qr() -> None:
    domain = os.environ.get("DOMAIN") or "<DOMAIN from .env>"
    url = f"https://{domain}"
    try:
        import segno
    except ImportError:
        print(url)
        return
    print(f"The endpoint, for the app's \"scan\" button (nothing secret in it): {url}\n")
    segno.make(url, error="m").terminal(compact=True)


def run(args) -> None:
    if args.satcmd == "pending":
        show_pending()
    elif args.satcmd == "approve":
        approve(args)
    elif args.satcmd == "reject":
        reject(args)
    elif args.satcmd == "rename":
        rename(args)
    elif args.satcmd == "revoke":
        revoke(args.id)
    elif args.satcmd == "list":
        list_sats()
    elif args.satcmd == "qr":
        qr()
