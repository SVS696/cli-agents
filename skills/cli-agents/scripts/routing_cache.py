#!/usr/bin/env python3
"""Shared local routing evidence cache. This helper never contacts the network."""

import argparse
import fcntl
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

TTLS = {
    "benchmark": 604800,
    "user_review": 604800,
    "local_observation": 604800,
    "catalog": 86400,
    "availability": 300,
    "quota": 60,
}
GENERAL_KINDS = {"catalog", "availability", "quota"}


def load(path):
    if not path.exists():
        return {"version": 1, "records": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("records"), list)
    ):
        raise ValueError("unsupported routing cache")
    if any(not isinstance(item, dict) for item in data["records"]):
        raise ValueError("routing cache records must be objects")
    return data


def write(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, encoding="utf-8", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run(args):
    path = args.file.expanduser().resolve()
    now = datetime.now(timezone.utc)
    if args.command == "get":
        data = load(path)
        fresh, stale = [], []
        for item in data["records"]:
            if args.kind and item.get("kind") != args.kind:
                continue
            if args.task_type and not (
                item.get("task_type") == args.task_type
                or (
                    item.get("task_type") == "any" and item.get("kind") in GENERAL_KINDS
                )
            ):
                continue
            expires = datetime.fromisoformat(item["expires_at"].replace("Z", "+00:00"))
            if expires.tzinfo is None:
                raise ValueError("cache expiry must include a timezone")
            active = expires > now
            (fresh if active else stale).append(
                {**item, "cache_state": "fresh" if active else "stale"}
            )
        status = (
            "partial"
            if fresh and stale
            else "hit"
            if fresh
            else "stale"
            if stale
            else "miss"
        )
        return {
            "cache_file": str(path),
            "status": status,
            "records": fresh + (stale if args.include_stale else []),
            "stale_keys": [item["key"] for item in stale],
            "network_used": False,
        }

    record = json.loads(args.record_file.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or any(
        not isinstance(record.get(key), str) or not record[key].strip()
        for key in ("key", "kind", "source", "task_type")
    ):
        raise ValueError(
            "record requires nonempty key, kind, source and task_type strings"
        )
    if record["kind"] not in TTLS:
        raise ValueError("unknown cache record kind")
    if record["source"].strip().lower() in {"unknown", "none", "null"}:
        raise ValueError("cache evidence needs an actual source")
    if record["task_type"] == "any" and record["kind"] not in GENERAL_KINDS:
        raise ValueError("quality evidence requires a specific task_type, not any")
    if record["kind"] not in GENERAL_KINDS and any(
        not isinstance(record.get(key), str)
        or not record[key].strip()
        or record[key].strip().lower() in {"unknown", "none", "null"}
        for key in ("model", "finding")
    ):
        raise ValueError(
            "quality evidence requires an identified model and an actual finding"
        )
    ttl = args.ttl if args.ttl is not None else TTLS[record["kind"]]
    if ttl <= 0 or (
        record["kind"] in ("quota", "availability") and ttl > TTLS[record["kind"]]
    ):
        raise ValueError("invalid TTL; quota max 60s, availability max 300s")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(
        os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600), "a"
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load(path)
        now = datetime.now(timezone.utc)
        measured = now
        if record["kind"] in ("quota", "availability"):
            observed = record.get("observed_at")
            if not isinstance(observed, str):
                raise ValueError("short-lived measurements require observed_at")
            measured = datetime.fromisoformat(observed.replace("Z", "+00:00"))
            if measured.tzinfo is None or measured > now:
                raise ValueError(
                    "observed_at must have a timezone and must not be in the future"
                )
            previous = next(
                (item for item in data["records"] if item["key"] == record["key"]), None
            )
            if previous is not None:
                previous_observed = previous.get("observed_at")
                try:
                    previous_time = (
                        datetime.fromisoformat(previous_observed.replace("Z", "+00:00"))
                        if isinstance(previous_observed, str)
                        else None
                    )
                except ValueError:
                    previous_time = None
                if (
                    previous_time is not None
                    and previous_time.tzinfo is not None
                    and previous_time > measured
                ):
                    return {
                        "key": previous["key"],
                        "expires_at": previous.get("expires_at"),
                        "stored": False,
                        "reason": "older_observation",
                        "network_used": False,
                    }
        record = {
            **record,
            "cached_at": now.isoformat(),
            "expires_at": (measured + timedelta(seconds=ttl)).isoformat(),
        }
        data["records"] = [
            item for item in data["records"] if item["key"] != record["key"]
        ] + [record]
        data["updated_at"] = now.isoformat()
        write(path, data)
    return {
        "key": record["key"],
        "expires_at": record["expires_at"],
        "network_used": False,
        "stored": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--file",
        type=Path,
        default=Path.home() / ".cache/cli-agents/model-routing.json",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    get = commands.add_parser("get")
    get.add_argument("--kind", choices=TTLS)
    get.add_argument("--task-type")
    get.add_argument("--include-stale", action="store_true")
    put = commands.add_parser("put")
    put.add_argument("--record-file", type=Path, required=True)
    put.add_argument("--ttl", type=int)
    try:
        print(json.dumps(run(parser.parse_args()), ensure_ascii=False))
    except (ValueError, KeyError, OSError, OverflowError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
