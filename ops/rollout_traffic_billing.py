#!/usr/bin/env python3
"""Stage, verify and promote the standalone host collector, never a web slot.

Run from a verified, root-owned copy of the released ops package. Preparation
leaves the running timer alone. Activation takes the existing collector lock
only for tail catch-up, fresh backups and atomic replacements.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from . import traffic_billing_collector as collector


CST = timezone(timedelta(hours=8))
PROGRAM = Path("/usr/local/sbin/goldbach-traffic-billing-collector.py")
RECEIPTS = Path("/var/lib/goldbach-traffic-archive/receipts")
TIMER = "goldbach-traffic-billing.timer"
SOURCE = Path(collector.__file__).resolve()
LIVE = {"state": collector.DEFAULT_STATE_FILE, "snapshot": collector.DEFAULT_OUTPUT_FILE, "program": PROGRAM}


def _read(path):
    return json.loads(path.read_bytes())


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _check_days(state, since, until, receipts):
    totals = {}
    for bucket in state["hours"].values():
        day = datetime.fromtimestamp(bucket["ts"], CST).date()
        if since <= day <= until and bucket.get("vi_unpriced", 0):
            raise ValueError(f"Missing CDN size history for {day}")
        if since <= day < until:
            totals.setdefault(day, Counter()).update(
                requests=bucket["requests"], body_bytes=bucket["nginx_bytes"],
            )
    report = {}
    day = since
    while day < until:
        receipt = _read(receipts / f"{day}.json")
        actual = totals.get(day)
        if not actual or any(actual[k] != receipt[k] for k in ("requests", "body_bytes")):
            raise ValueError(f"Log replay does not match receipt for {day}")
        report[str(day)] = dict(actual)
        day += timedelta(days=1)
    return report


def _merge_counters(staged, live):
    """Network data is not reconstructible from the Nginx logs."""
    if not live.get("nic") or not staged.get("nic"):
        raise ValueError("Missing NIC baseline")
    if live["nic"]["ts"] < staged["nic"]["ts"] or live["nic"]["mode"] != staged["nic"]["mode"]:
        raise ValueError("NIC baseline changed during replay")
    staged["nic"] = live["nic"]
    for key, src in live["hours"].items():
        if not src.get("ecs_samples"):
            continue
        dest = collector._get_hour(staged["hours"], int(key))
        dest.update({k: v for k, v in src.items() if k.startswith("ecs_")})


def _publish(source, target):
    """Preserve the service's installed permissions, including snapshot ownership."""
    st = target.stat()
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as inp:
            shutil.copyfileobj(inp, out)
            os.fchown(out.fileno(), st.st_uid, st.st_gid)
            os.fchmod(out.fileno(), st.st_mode & 0o777)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def _locked():
    with collector.DEFAULT_LOCK_FILE.open("a") as lock:
        collector.fcntl.flock(lock.fileno(), collector.fcntl.LOCK_EX)
        yield


def _backup(path):
    path.mkdir(mode=0o700)
    checksums = {}
    for name, src in LIVE.items():
        shutil.copyfile(src, path / name)
        checksums[name] = _sha(path / name)
        if checksums[name] != _sha(src):
            raise OSError(f"Backup mismatch: {name}")
    collector._atomic_write_json(path / "checksums.json", checksums, mode=0o600)


def _refresh(work, since=None, tail_history=None):
    # No NIC reads, baseline changes or firewall operations during replay.
    history = tail_history or work / "sizes.json"
    collector.collect_once(
        state_file=work / "state", output_file=work / "snapshot",
        vi_history=history if history.is_file() else None, rebuild_since=since,
        iface=_read(work / "state")["nic"]["iface"],
        proc_net_dev=Path("/dev/null"),
    )


def prepare(work, since, history):
    today = datetime.now(CST).date()
    if not since or since >= today:
        raise ValueError("Select a retained, completed Beijing calendar day")
    work.mkdir(mode=0o700)
    with _locked():
        _backup(work / "initial")
    shutil.copyfile(work / "initial" / "state", work / "state")
    if history:
        shutil.copyfile(history, work / "sizes.json")
    _refresh(work, int(datetime.combine(since, datetime.min.time(), tzinfo=CST).timestamp()))
    staged = _read(work / "state")
    verified = _check_days(staged, since, today, RECEIPTS)
    manifest = dict(date=str(today), since=str(since), verified=verified, state=_sha(work / "state"),
                    history=_sha(work / "sizes.json") if history else None,
                    source=_sha(SOURCE), previous=_sha(work / "initial" / "program"))
    collector._atomic_write_json(work / "verified.json", manifest, mode=0o600)
    return verified


def _restore(work):
    path = work / "before-switch"
    if {name: _sha(path / name) for name in LIVE} != _read(path / "checksums.json"):
        raise ValueError("Invalid backup")
    for name, target in LIVE.items():
        _publish(path / name, target)


def _activate(work, tail_history=None):
    manifest = _read(work / "verified.json")
    today = datetime.now(CST).date()
    history = work / "sizes.json"
    if (manifest["date"] != str(today) or manifest["state"] != _sha(work / "state")
            or manifest["history"] != (_sha(history) if history.is_file() else None)
            or manifest["previous"] != _sha(PROGRAM) or manifest["source"] != _sha(SOURCE)):
        raise ValueError("Prepared files or rollout day changed, prepare a fresh replay")
    _backup(work / "before-switch")
    live = _read(LIVE["state"])
    staged = _read(work / "state")
    _merge_counters(staged, live)
    collector._atomic_write_json(work / "state", staged, mode=0o600)
    _refresh(work, tail_history=tail_history)
    staged = _read(work / "state")
    verified = _check_days(staged, date.fromisoformat(manifest["since"]), today, RECEIPTS)
    if verified != manifest["verified"] or staged["nic"] != live["nic"]:
        raise ValueError("Replay changed during catch-up")
    for key, src in live["hours"].items():
        if datetime.fromtimestamp(int(key), CST).date() == today:
            dest = staged["hours"].get(key, {})
            if any(dest.get(k, 0) < src.get(k, 0) for k in ("requests", "nginx_bytes")):
                raise ValueError("Active log tail incomplete")
    try:
        for name, target in LIVE.items():
            _publish(SOURCE if name == "program" else work / name, target)
    except BaseException:
        _restore(work)
        raise
    return verified


def switch(work, rollback, tail_history=None):
    if not (work / "verified.json").is_file():
        raise ValueError("No verified replay")
    if rollback and (_sha(PROGRAM) != _read(work / "verified.json")["source"]
                     or time.time() - (work / "before-switch").stat().st_mtime > 1800):
        raise ValueError("Rollback requires the matching release and a recent counter backup")
    if not rollback:
        subprocess.run(["systemctl", "is-active", "--quiet", TIMER], check=True)
    subprocess.run(["systemctl", "stop", TIMER], check=True)
    try:
        with _locked():
            return _restore(work) if rollback else _activate(work, tail_history)
    finally:
        subprocess.run(["systemctl", "start", TIMER], check=True)
        subprocess.run(["systemctl", "is-active", "--quiet", TIMER], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "activate", "rollback"))
    parser.add_argument("work", type=Path, help="new private rollout directory under the collector state directory")
    parser.add_argument("--since", type=date.fromisoformat, help="first day to replay, YYYY-MM-DD in Beijing time")
    parser.add_argument("--vi-history", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    work = args.work
    if os.geteuid() != 0 or work.parent.resolve() != collector.DEFAULT_STATE_FILE.parent or work.is_symlink():
        parser.error("Run as root with a private directory under the collector state directory")
    if args.action == "prepare":
        result = prepare(work, args.since, args.vi_history)
    else:
        if work.stat().st_uid != 0 or work.stat().st_mode & 0o077:
            parser.error("The replay directory must be owned by root and private")
        result = switch(work, args.action == "rollback", args.vi_history)
    print(json.dumps(dict(action=args.action, verified=result)))


if __name__ == "__main__":
    main()
