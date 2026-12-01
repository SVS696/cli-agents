#!/usr/bin/env python3
"""One task, one append-only JSONL mailbox; local macOS/Linux, standard library only.

flock serializes read/check/append on the same file. Agent IDs are cooperative
identities within one OS account. Nothing executes message bodies or starts agents.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

KINDS = (
    "ask",
    "reply",
    "update",
    "proposal",
    "decision",
    "review_request",
    "review",
    "handoff",
    "tool_request",
    "tool_result",
)


def replay(events):
    if any(not isinstance(event, dict) for event in events):
        raise ValueError("mailbox events must be JSON objects")
    if not events or events[0].get("event") != "task" or events[0].get("version") != 1:
        raise ValueError("not a supported task mailbox")
    participants, claims, messages, seen = {}, {}, [], {}
    for event in events[1:]:
        actor = event["agent"]
        if event["event"] == "join":
            participants[actor] = dict(event)
        elif event["event"] == "message":
            messages.append(event)
        elif event["event"] == "ack":
            seen.setdefault(actor, set()).update(event["messages"])
        elif event["event"] == "retire":
            participants[event["target"]]["retired"] = True
            participants[event["target"]]["replaced_by"] = event.get("replaced_by")
        elif event["event"] in ("claim", "transfer"):
            holder = event.get("to", actor)
            claims.update(
                {
                    name: {"agent": holder, "id": event["id"]}
                    for name in event["resources"]
                }
            )
        elif event["event"] == "release":
            for resource in event["resources"]:
                claims.pop(resource, None)
        else:
            raise ValueError("unknown mailbox event")
    return participants, claims, messages, seen


def incoming(message, actor):
    return actor in message["to"]


def operate(args, events):
    if args.command == "init":
        workspace = str(args.cwd.expanduser().resolve())
        if not args.goal.strip() or not Path(workspace).is_dir():
            raise ValueError("a nonempty goal and an existing workspace are required")
        if events:
            replay(events)
            header = events[0]
            if (
                header["workspace"] != workspace
                or header["goal"] != args.goal
                or (args.task_id and header["task_id"] != args.task_id)
            ):
                raise ValueError("mailbox belongs to another task or workspace")
            return None, header
        event = {
            "event": "task",
            "version": 1,
            "task_id": args.task_id or uuid.uuid4().hex,
            "goal": args.goal,
            "workspace": workspace,
        }
        return event, event

    participants, claims, messages, seen = replay(events)
    plan_id = next(
        (
            m["id"]
            for m in reversed(messages)
            if m["kind"] == "decision" and m["thread"] == "plan"
        ),
        "none",
    )
    if args.command == "status":
        return None, {
            "task": events[0],
            "participants": participants,
            "claims": claims,
            "messages": len(messages),
            "current_plan": plan_id,
        }
    if args.command == "history":
        selected = events
        if args.after:
            index = next(
                (i for i, event in enumerate(events) if event["id"] == args.after), None
            )
            if index is None:
                raise ValueError("unknown --after event ID")
            selected = events[index + 1 :]
        if args.until:
            index = next(
                (i for i, event in enumerate(selected) if event["id"] == args.until),
                None,
            )
            if index is None:
                raise ValueError("unknown --until event ID in the selected history")
            selected = selected[: index + 1]
        if args.thread:
            selected = [
                event for event in selected if event.get("thread") == args.thread
            ]
        return None, {"events": selected}

    actor = args.agent
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", actor) or actor == "all":
        raise ValueError("use a unique agent ID; 'all' is reserved")
    if args.command == "join":
        if not args.harness.strip() or args.harness != args.harness.strip():
            raise ValueError("harness must be nonempty without surrounding whitespace")
        card = json.loads(args.card.read_text(encoding="utf-8")) if args.card else None
        if card is not None and not isinstance(card, dict):
            raise ValueError("participant card must be a JSON object")
        if args.session_id:
            match = next(
                (
                    name
                    for name, item in participants.items()
                    if item["harness"] == args.harness
                    and item["session_id"] == args.session_id
                ),
                None,
            )
            if match is not None:
                if match != actor and actor in participants:
                    raise ValueError(
                        "native session already belongs to another registered agent; reconcile the provisional registration explicitly"
                    )
                actor = match
        old = participants.get(actor, {})
        if old.get("retired") and not args.reactivate:
            raise ValueError("retired participant requires explicit --reactivate")
        if old.get("session_id") and not args.session_id:
            raise ValueError(
                "refreshing a known session requires its explicit --session-id"
            )
        if old and (
            old["harness"] != args.harness
            or (
                old["session_id"]
                and args.session_id
                and old["session_id"] != args.session_id
            )
        ):
            raise ValueError(
                "agent ID belongs to another session; use a new ID for a successor"
            )
        card = card if card is not None else old.get("card", {})
        if not isinstance(card.get("groups", []), list) or any(
            not isinstance(group, str) for group in card.get("groups", [])
        ):
            raise ValueError("card.groups must be a list of group names")
        event = {
            "event": "join",
            "agent": actor,
            "harness": args.harness,
            "session_id": args.session_id or old.get("session_id"),
            "card": card,
        }
        return event, {
            "agent": actor,
            "session_id": event["session_id"],
            "reused": bool(old),
        }
    if actor not in participants:
        raise ValueError("join the mailbox before using this agent ID")
    if participants[actor].get("retired") and args.command not in ("inbox", "send"):
        raise ValueError(
            "participant is retired; explicitly rejoin the agreed session before acting"
        )
    if args.command == "retire":
        target = args.target or actor
        if target not in participants or any(
            item["agent"] == target for item in claims.values()
        ):
            raise ValueError(
                "retire requires a registered participant with no held resources"
            )
        native = participants[target]
        if (
            native["session_id"]
            and f"session:{native['harness']}:{native['session_id']}" in claims
        ):
            raise ValueError(
                "native session is reserved by a caller; confirm stop and release it first"
            )
        if not args.reason or (
            args.replaced_by
            and (
                args.replaced_by not in participants
                or args.replaced_by == target
                or participants[args.replaced_by].get("retired")
            )
        ):
            raise ValueError(
                "retire requires a reason and a registered replacement if named"
            )
        event = {
            "event": "retire",
            "agent": actor,
            "target": target,
            "replaced_by": args.replaced_by,
            "reason": args.reason,
        }
        return event, event

    if args.command == "inbox":
        return None, {
            "messages": [
                message
                for message in messages
                if incoming(message, actor)
                and (args.all or message["id"] not in seen.get(actor, set()))
            ]
        }
    if args.command == "send":
        event = {
            "event": "message",
            "agent": actor,
            "kind": args.kind,
            "thread": args.thread,
            "reply_to": args.reply_to,
            "body": args.body,
            "requested_to": sorted(set(args.to)),
            "base_plan": args.base_plan,
        }
        if args.message_id:
            existing = next((e for e in events if e["id"] == args.message_id), None)
            if existing:
                if any(existing.get(key) != value for key, value in event.items()):
                    raise ValueError("message ID already has different request content")
                return None, existing
            event["id"] = args.message_id
        if participants[actor].get("retired"):
            raise ValueError(
                "retired participant may only retrieve an already recorded message"
            )
        recipients = set()
        for target in args.to:
            if target == "all":
                recipients.update(
                    name
                    for name, item in participants.items()
                    if not item.get("retired")
                )
            elif target.startswith("group:"):
                group = target.removeprefix("group:")
                members = {
                    name
                    for name, item in participants.items()
                    if group in item["card"].get("groups", [])
                    and not item.get("retired")
                }
                if not members:
                    raise ValueError(f"unknown or empty group: {group}")
                recipients.update(members)
            elif target in participants and not participants[target].get("retired"):
                recipients.add(target)
            else:
                raise ValueError(f"recipient has not joined: {target}")
        recipients.discard(actor)
        if not recipients and "all" not in args.to:
            raise ValueError("addressed message has no other active recipients")
        if args.kind == "reply" and not args.reply_to:
            raise ValueError("a reply requires --reply-to")
        if args.reply_to:
            original = next((m for m in messages if m["id"] == args.reply_to), None)
            allowed = original is not None and (
                incoming(original, actor)
                or "all" in original.get("requested_to", [])
                or any(
                    f"group:{group}" in original.get("requested_to", [])
                    for group in participants[actor]["card"].get("groups", [])
                )
            )
            if original is None or not allowed or original["agent"] not in recipients:
                raise ValueError(
                    "a correlated reply must answer incoming mail and include its sender"
                )
        if args.kind == "decision" and args.thread == "plan":
            if claims.get("plan", {}).get("agent") != actor:
                raise ValueError("claim 'plan' before changing the shared plan")
            if args.base_plan != plan_id:
                raise ValueError(
                    f"stale or missing --base-plan; current plan is {plan_id}"
                )
        event["to"] = sorted(recipients)
        return event, event
    if args.command == "ack":
        eligible = {message["id"] for message in messages if incoming(message, actor)}
        if not set(args.ids) <= eligible:
            raise ValueError("ack must name incoming messages")
        event = {"event": "ack", "agent": actor, "messages": args.ids}
        return event, event

    resources = list(dict.fromkeys(args.resources))
    if any(not name.strip() or name != name.strip() for name in resources):
        raise ValueError(
            "resource names must be nonempty without surrounding whitespace"
        )
    if args.command == "claim":
        active_sessions = {
            f"session:{item['harness']}:{item['session_id']}"
            for item in participants.values()
            if item["session_id"] and not item.get("retired")
        }
        if any(
            name.startswith("session:") and name not in active_sessions
            for name in resources
        ):
            raise ValueError(
                "session resource must match an active registered harness and native session ID"
            )
    holder = getattr(args, "holder", None) or actor
    if holder != actor and not args.reason:
        raise ValueError("acting for another holder requires --reason-file")
    conflicts = {
        name: claims[name]
        for name in resources
        if name in claims
        and (
            claims[name]["agent"] != holder
            or (
                args.command == "claim"
                and (name == "plan" or name.startswith("session:"))
            )
        )
    }
    if conflicts:
        raise ValueError(f"resources already reserved: {conflicts}")
    event = {"event": args.command, "agent": actor, "resources": resources}
    if args.command != "claim":
        if any(name not in claims for name in resources):
            raise ValueError(
                "resource is not held; inspect status before retrying release/transfer"
            )
        for name in resources:
            if (name.startswith("session:") or args.claim_id is not None) and (
                name not in claims or args.claim_id != claims[name]["id"]
            ):
                raise ValueError(
                    "session release/transfer requires its current --claim-id"
                )
        if args.command == "transfer":
            if (
                args.to not in participants
                or participants[args.to].get("retired")
                or any(name not in claims for name in resources)
            ):
                raise ValueError(
                    "transfer requires a registered recipient and held resources"
                )
            event["to"] = args.to
        event["holder"] = holder
        event["reason"] = args.reason
    return event, event


def visible_text(value):
    return re.sub(
        r"[\x00-\x08\x0b-\x1f\x7f-\x9f]",
        lambda match: match[0].encode("unicode_escape").decode("ascii"),
        str(value),
    )


def format_event(event, full=False):
    if not isinstance(event, dict):
        raise ValueError("mailbox events must be JSON objects")
    try:
        stamp = datetime.fromisoformat(str(event.get("at", "")).replace("Z", "+00:00"))
        stamp = stamp.astimezone().strftime("%H:%M:%S")
    except ValueError:
        stamp = "--:--:--"
    category = event.get("event", "event")
    actor = event.get("agent") or event.get("task_id") or "mailbox"
    target = event.get("to", [])
    if isinstance(target, list):
        target = ", ".join(str(item) for item in target)
    address = f"{actor} → {target}" if target else str(actor)
    header = f"{stamp}  {address}  [{event.get('kind', category)}]"
    if event.get("thread"):
        header += f" · {event['thread']}"
    if event.get("reply_to"):
        header += f"  ↩ {str(event['reply_to'])[:8]}"
    header = visible_text(header).replace("\n", "\\n").replace("\t", "\\t")
    if category == "message":
        body = event.get("body", "")
    elif category == "task":
        body = event.get("goal", "")
    elif category == "join":
        body = f"{event.get('harness', '?')} · session {event.get('session_id') or '?'}"
    elif "resources" in event:
        resources = event["resources"]
        body = ", ".join(str(item) for item in resources) if isinstance(resources, list) else str(resources)
    else:
        body = json.dumps(event, ensure_ascii=False)
    body = visible_text(body)
    if not full and len(body) > 2000:
        remaining = len(body) - 2000
        body = body[:2000] + f"\n… ещё {remaining} символов; --full — полный текст"
    return header + "\n" + "\n".join("  " + line for line in body.splitlines()) + "\n"


def viewer_event(line, number):
    try:
        event = json.loads(line)
        if not isinstance(event, dict) or event.get("event") not in (
            "task", "join", "message", "ack", "claim", "release", "transfer", "retire"
        ):
            raise ValueError("missing or unknown event type")
        if event["event"] != "task" and (
            not isinstance(event.get("agent"), str) or not event["agent"]
        ):
            raise ValueError("agent must be a nonempty string")
        return event
    except (ValueError, TypeError) as error:
        raise ValueError(f"invalid mailbox event at line {number}: {error}") from None


def follow_mailbox(path, *, full=False, all_events=False):
    def show(event):
        if not isinstance(event, dict):
            raise ValueError("mailbox events must be JSON objects")
        if all_events or event.get("event") == "message":
            print(format_event(event, full=full), flush=True)

    with path.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        raw = stream.read()
        if raw and not raw.endswith(b"\n"):
            raise ValueError("incomplete mailbox tail; repair it before viewing")
        events = [viewer_event(line, number) for number, line in enumerate(raw.split(b"\n"), 1) if line]
        replay(events[:1])
        number = raw.count(b"\n")
        identity = os.fstat(stream.fileno())
        fcntl.flock(stream, fcntl.LOCK_UN)
        print(f"Переписка: {visible_text(path)}\nCtrl+C — остановить просмотр\n", flush=True)
        try:
            for event in events[-50:]:
                show(event)
            pending = b""
            while True:
                chunk = stream.read(65536)
                if chunk:
                    lines = (pending + chunk).split(b"\n")
                    pending = lines.pop()
                    for line in lines:
                        number += 1
                        if line:
                            show(viewer_event(line, number))
                else:
                    current = path.stat()
                    if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
                        raise ValueError("mailbox was replaced; restart follow for the current file")
                    if current.st_size < stream.tell():
                        raise ValueError("mailbox was truncated; repair it and restart follow")
                    time.sleep(0.2)
        except KeyboardInterrupt:
            return 130


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument(
        "--file", type=Path, required=True, help="Shared task mailbox JSONL"
    )
    commands = result.add_subparsers(dest="command", required=True)
    initialize = commands.add_parser("init", help="Create or reuse one task mailbox")
    initialize.add_argument("--task-id")
    initialize.add_argument("--goal", required=True)
    initialize.add_argument("--cwd", type=Path, required=True)
    join = commands.add_parser("join", help="Register a native harness session")
    join.add_argument("--agent", required=True)
    join.add_argument("--harness", required=True)
    join.add_argument("--session-id")
    join.add_argument("--card", type=Path)
    join.add_argument(
        "--reactivate",
        action="store_true",
        help="Explicitly rejoin a retired participant",
    )
    send = commands.add_parser("send", help="Log a message without executing it")
    send.add_argument("--agent", required=True)
    send.add_argument("--to", nargs="+", required=True)
    send.add_argument("--kind", choices=KINDS, required=True)
    send.add_argument("--body-file", required=True, help="UTF-8 file, or - for stdin")
    send.add_argument("--thread")
    send.add_argument("--reply-to")
    send.add_argument("--message-id", help="Stable ID for retrying the same message")
    send.add_argument(
        "--base-plan", help="Current plan ID, or none for the initial plan"
    )
    inbox = commands.add_parser(
        "inbox", help="Read incoming mail without acknowledging"
    )
    inbox.add_argument("--agent", required=True)
    inbox.add_argument("--all", action="store_true", help="Include acknowledged mail")
    ack = commands.add_parser("ack", help="Acknowledge receipt, not completion")
    ack.add_argument("--agent", required=True)
    ack.add_argument("ids", nargs="+")
    for name in ("claim", "release", "transfer"):
        resource = commands.add_parser(
            name, help=f"{name.title()} resources atomically"
        )
        resource.add_argument("--agent", required=True)
        resource.add_argument("resources", nargs="+")
        if name != "claim":
            resource.add_argument(
                "--holder", help="Previous owner, if recovering another agent's claim"
            )
            resource.add_argument("--reason-file", type=Path)
            resource.add_argument(
                "--claim-id", help="Required current claim ID for a native session"
            )
        if name == "transfer":
            resource.add_argument("--to", required=True)
    commands.add_parser("status", help="Show task, participants and claims")
    retire = commands.add_parser(
        "retire", help="Retire a stopped participant without deleting history"
    )
    retire.add_argument("--agent", required=True)
    retire.add_argument("--target")
    retire.add_argument("--replaced-by")
    retire.add_argument("--reason-file", type=Path, required=True)
    history = commands.add_parser("history", help="Read the common action log")
    history.add_argument("--after", help="Return entries after this event ID")
    history.add_argument("--until", help="Include entries only through this event ID")
    history.add_argument("--thread")
    follow = commands.add_parser("follow", help="Follow the conversation in readable text")
    follow.add_argument("--full", action="store_true", help="Show complete message bodies")
    follow.add_argument("--all-events", action="store_true", help="Include registration and resource events")
    return result


def main():
    args = parser().parse_args()
    try:
        for name in ("session_id", "message_id", "claim_id"):
            value = getattr(args, name, None)
            if value is not None and (not value.strip() or value != value.strip()):
                raise ValueError(
                    f"{name} must be nonempty without surrounding whitespace"
                )
        if args.command == "send":
            args.body = (
                sys.stdin.read()
                if args.body_file == "-"
                else Path(args.body_file).read_text(encoding="utf-8")
            )
            if not args.body.strip():
                raise ValueError("message body is empty")
        if args.command in ("release", "transfer", "retire"):
            args.reason = (
                args.reason_file.read_text(encoding="utf-8").strip()
                if args.reason_file
                else None
            )
        path = args.file.expanduser().resolve()
        if args.command == "follow":
            return follow_mailbox(path, full=args.full, all_events=args.all_events)
        if args.command == "init":
            if (
                not args.goal.strip()
                or not args.cwd.expanduser().resolve().is_dir()
                or (
                    args.task_id is not None
                    and (
                        not args.task_id.strip() or args.task_id != args.task_id.strip()
                    )
                )
            ):
                raise ValueError(
                    "valid goal, workspace and optional task ID are required"
                )
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        read_only = args.command in ("status", "history", "inbox")
        flags = (
            os.O_RDONLY
            if read_only
            else os.O_RDWR | os.O_APPEND | (os.O_CREAT if args.command == "init" else 0)
        )
        with os.fdopen(
            os.open(path, flags, 0o600),
            "r" if read_only else "r+",
            encoding="utf-8",
            newline="\n",
        ) as stream:
            fcntl.flock(stream, fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
            raw = stream.read()
            if raw and not raw.endswith("\n"):
                raise ValueError(
                    "incomplete mailbox tail; preserve the file and repair it before writing"
                )
            events = [json.loads(line) for line in raw.split("\n") if line]
            event, output = operate(args, events)
            if event is not None:
                event.setdefault("id", uuid.uuid4().hex)
                event["at"] = datetime.now(timezone.utc).isoformat()
                stream.write(json.dumps(event, ensure_ascii=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            if args.command == "init" and event is not None:
                output = {
                    **output,
                    "follow_command": shlex.join(
                        [sys.executable, str(Path(__file__).resolve()), "--file", str(path), "follow"]
                    ),
                }
            print(json.dumps(output, ensure_ascii=False))
    except (ValueError, OSError, KeyError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
