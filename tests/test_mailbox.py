import concurrent.futures
import json
import os
import runpy
import selectors
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "skills/cli-agents/scripts/mailbox.py"
FORMAT_EVENT = runpy.run_path(str(SCRIPT))["format_event"]


class MailboxTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.mailbox = self.root / "task.mailbox.jsonl"
        self.run_cli(
            "init",
            "--task-id",
            "test-task",
            "--goal",
            "Shared task",
            "--cwd",
            str(self.root),
        )
        self.run_cli(
            "join", "--agent", "codex", "--harness", "codex", "--session-id", "cx-1"
        )
        card = self.root / "kimi-card.json"
        card.write_text(json.dumps({"groups": ["reviewers"]}))
        self.run_cli(
            "join",
            "--agent",
            "kimi",
            "--harness",
            "kimi",
            "--session-id",
            "ki-1",
            "--card",
            str(card),
        )
        self.body = self.root / "body.md"
        self.body.write_text(
            "Проверить контракт; literal $(touch forbidden) and `command`.\n"
        )

    def run_cli(self, *arguments, ok=True):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--file", str(self.mailbox), *arguments],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0 if ok else 2, result.stderr)
        return json.loads(result.stdout if ok else result.stderr)

    def send(self, *arguments, ok=True):
        return self.run_cli(
            "send",
            "--agent",
            "codex",
            "--to",
            "kimi",
            "--kind",
            "ask",
            "--body-file",
            str(self.body),
            *arguments,
            ok=ok,
        )

    def test_reusing_mailbox_does_not_repeat_follow_command_or_change_history(self):
        before = self.mailbox.read_bytes()
        result = self.run_cli(
            "init", "--task-id", "test-task", "--goal", "Shared task",
            "--cwd", str(self.root),
        )
        self.assertNotIn("follow_command", result)
        self.assertEqual(self.mailbox.read_bytes(), before)
        self.assertNotIn("follow_command", self.run_cli("status")["task"])

    def test_follow_command_streams_events_from_path_with_shell_characters(self):
        self.mailbox = self.root / "логи ' $(touch forbidden) `command`.jsonl"
        result = self.run_cli(
            "init", "--task-id", "stream-task", "--goal", "Watch events",
            "--cwd", str(self.root),
        )
        command = shlex.split(result["follow_command"])
        self.assertEqual(command[command.index("--file") + 1], str(self.mailbox.resolve()))
        self.assertEqual(command[-1], "follow")
        self.run_cli("join", "--agent", "observer", "--harness", "test")
        self.run_cli("join", "--agent", "reader", "--harness", "test")
        self.body.write_text("Initial viewer message")
        send = ("send", "--agent", "observer", "--to", "reader", "--kind", "ask", "--body-file", str(self.body))
        self.run_cli(*send)
        with subprocess.Popen(
            ["/bin/sh", "-c", "exec " + result["follow_command"]],
            cwd=self.root,
            stdout=subprocess.PIPE,
        ) as process:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    def read_until(phrase):
                        output = b""
                        deadline = time.monotonic() + 5
                        while phrase.encode() not in output and time.monotonic() < deadline:
                            if selector.select(timeout=max(0, deadline - time.monotonic())):
                                chunk = os.read(process.stdout.fileno(), 65536)
                                if not chunk:
                                    break
                                output += chunk
                        self.assertIn(phrase, output.decode())
                        return output.decode()

                    first = read_until("Initial viewer message")
                    self.assertIn("observer → reader", first)
                    self.assertNotIn("[join]", first)
                    self.body.write_text("New viewer message")
                    self.run_cli(*send)
                    read_until("New viewer message")
                    partial = json.dumps({"event": "message", "agent": "observer", "to": ["reader"], "kind": "update", "id": "partial-test", "thread": "stream", "body": "Привет из новой записи"}, ensure_ascii=False).encode() + b"\n"
                    split = partial.index("П".encode()) + 1
                    with self.mailbox.open("ab") as stream:
                        stream.write(partial[:split])
                        stream.flush()
                        time.sleep(0.3)
                        stream.write(partial[split:])
                    read_until("Привет из новой записи")
            finally:
                process.terminate()
                process.wait(timeout=5)
        self.assertFalse((self.root / "forbidden").exists())
        self.assertEqual(len(self.mailbox.read_text().splitlines()), 6)

    def test_follow_can_include_registration_events(self):
        command = [sys.executable, str(SCRIPT), "--file", str(self.mailbox), "follow", "--all-events"]
        with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
            try:
                output = b""
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    deadline = time.monotonic() + 5
                    while b"[join]" not in output and time.monotonic() < deadline:
                        if selector.select(timeout=max(0, deadline - time.monotonic())):
                            chunk = os.read(process.stdout.fileno(), 65536)
                            if not chunk:
                                break
                            output += chunk
                self.assertIn("[join]", output.decode())
                self.assertIn("codex", output.decode())
            finally:
                process.terminate()
                process.wait(timeout=5)

    def test_readable_messages_preserve_addresses_and_multiline_text(self):
        output = FORMAT_EVENT({"event": "message", "agent": "codex", "to": ["kimi"], "kind": "reply", "thread": "api", "reply_to": "12345678-abc", "body": "Первая строка\nВторая строка"})
        for expected in ("codex → kimi", "[reply]", "api", "↩ 12345678", "Первая строка", "Вторая строка"):
            self.assertIn(expected, output)

    def test_readable_preview_has_full_mode_and_escapes_terminal_controls(self):
        event = {"event": "message", "agent": "codex", "body": "x" * 2100 + "END\x1b[2J"}
        preview = FORMAT_EVENT(event)
        full = FORMAT_EVENT(event, full=True)
        self.assertIn("--full", preview)
        self.assertNotIn("END", preview)
        self.assertIn("END", full)
        self.assertNotIn("\x1b", full)
        self.assertIn("\\x1b", full)

    def test_follow_rejects_invalid_mailbox_before_display(self):
        self.mailbox.write_text("{broken\n")
        self.run_cli("follow", ok=False)

    def test_follow_reports_invalid_actor_with_line_number(self):
        with self.mailbox.open("a") as stream:
            stream.write(json.dumps({"event": "join", "agent": []}) + "\n")
        error = self.run_cli("follow", ok=False)["error"]
        self.assertIn("line 4", error)
        self.assertIn("agent", error)

    def test_follow_reports_new_event_without_type_instead_of_skipping_it(self):
        command = [sys.executable, str(SCRIPT), "--file", str(self.mailbox), "follow"]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                self.assertIn("Переписка:", process.stdout.readline())
                with self.mailbox.open("a") as stream:
                    stream.write(json.dumps({"agent": "codex", "body": "missing type"}) + "\n")
                _, error = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 2)
                self.assertIn("line 4", json.loads(error)["error"])
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)

    def test_reuses_native_session_and_rejects_silent_rebinding(self):
        joined = self.run_cli(
            "join", "--agent", "new-name", "--harness", "kimi", "--session-id", "ki-1"
        )
        self.assertEqual(joined["agent"], "kimi")
        self.assertTrue(joined["reused"])
        self.assertEqual(len(self.run_cli("status")["participants"]), 2)
        self.run_cli(
            "join",
            "--agent",
            "kimi",
            "--harness",
            "kimi",
            "--session-id",
            "ki-2",
            ok=False,
        )
        self.assertEqual(
            self.run_cli("status")["participants"]["kimi"]["session_id"], "ki-1"
        )

    def test_late_session_id_and_card_refresh_preserve_registration(self):
        self.run_cli("join", "--agent", "agy", "--harness", "agy")
        self.run_cli(
            "join", "--agent", "agy", "--harness", "agy", "--session-id", "agy-1"
        )
        self.assertEqual(
            self.run_cli("status")["participants"]["agy"]["session_id"], "agy-1"
        )

    def test_group_question_reply_and_ack_have_separate_meanings(self):
        question = self.send("--to", "group:reviewers")
        self.assertEqual(question["to"], ["kimi"])
        inbox = self.run_cli("inbox", "--agent", "kimi")["messages"]
        self.assertEqual(inbox[0]["body"], self.body.read_text())
        self.run_cli("ack", "--agent", "kimi", question["id"])
        self.assertEqual(self.run_cli("inbox", "--agent", "kimi")["messages"], [])
        reply = self.run_cli(
            "send",
            "--agent",
            "kimi",
            "--to",
            "codex",
            "--kind",
            "reply",
            "--reply-to",
            question["id"],
            "--body-file",
            str(self.body),
        )
        self.assertEqual(
            self.run_cli("inbox", "--agent", "codex")["messages"][0]["id"], reply["id"]
        )
        self.assertEqual(
            len(self.run_cli("inbox", "--agent", "kimi", "--all")["messages"]), 1
        )
        self.assertFalse((self.root / "forbidden").exists())

    def test_reply_cannot_reference_another_recipient_question(self):
        self.run_cli("join", "--agent", "agy", "--harness", "agy")
        question = self.send()
        self.run_cli(
            "send",
            "--agent",
            "agy",
            "--to",
            "codex",
            "--kind",
            "reply",
            "--reply-to",
            question["id"],
            "--body-file",
            str(self.body),
            ok=False,
        )

    def test_retry_with_same_message_id_does_not_duplicate_log(self):
        first = self.send("--message-id", "stable-request")
        before = self.mailbox.read_bytes()
        second = self.send("--message-id", "stable-request")
        self.assertEqual(first, second)
        self.assertEqual(before, self.mailbox.read_bytes())
        self.body.write_text("Different question")
        self.send("--message-id", "stable-request", ok=False)
        self.assertEqual(before, self.mailbox.read_bytes())

    def test_claim_bundle_is_all_or_nothing_and_release_checks_holder(self):
        self.run_cli("claim", "--agent", "codex", "task:shared")
        self.run_cli("claim", "--agent", "kimi", "task:free", "task:shared", ok=False)
        self.assertNotIn("task:free", self.run_cli("status")["claims"])
        self.run_cli("release", "--agent", "kimi", "task:shared", ok=False)
        self.run_cli("release", "--agent", "codex", "task:shared")
        self.run_cli("claim", "--agent", "kimi", "task:shared")

    def test_plan_changes_need_plan_claim_and_remain_in_common_log(self):
        self.send("--kind", "decision", "--thread", "plan", ok=False)
        self.run_cli("claim", "--agent", "codex", "plan")
        plan = self.send(
            "--kind", "decision", "--thread", "plan", "--base-plan", "none"
        )
        self.assertEqual(
            self.run_cli("history", "--thread", "plan")["events"][0]["id"], plan["id"]
        )
        self.run_cli("release", "--agent", "codex", "plan")
        self.send()
        self.assertEqual(
            len(self.run_cli("history", "--after", plan["id"])["events"]), 2
        )

    def test_existing_task_mismatch_and_partial_tail_preserve_file(self):
        before = self.mailbox.read_bytes()
        self.run_cli(
            "init",
            "--task-id",
            "other",
            "--goal",
            "Shared task",
            "--cwd",
            str(self.root),
            ok=False,
        )
        self.assertEqual(before, self.mailbox.read_bytes())
        with self.mailbox.open("a") as stream:
            stream.write('{"event":')
        damaged = self.mailbox.read_bytes()
        self.send(ok=False)
        self.assertEqual(damaged, self.mailbox.read_bytes())

    def test_unicode_separators_remain_inside_one_json_record(self):
        self.body.write_text("A\u0085B\u2028C\u2029D", encoding="utf-8")
        sent = self.send()
        self.assertEqual(
            self.run_cli("inbox", "--agent", "kimi")["messages"][0]["body"],
            sent["body"],
        )
        self.run_cli("status")

    def test_retry_preserves_original_group_and_released_plan(self):
        original = self.send("--to", "group:reviewers", "--message-id", "group-1")
        card = self.root / "new-card.json"
        card.write_text(json.dumps({"groups": ["reviewers"]}))
        self.run_cli("join", "--agent", "agy", "--harness", "agy", "--card", str(card))
        retried = self.send("--to", "group:reviewers", "--message-id", "group-1")
        self.assertEqual(original, retried)
        self.run_cli("claim", "--agent", "codex", "plan")
        plan = self.send(
            "--kind",
            "decision",
            "--thread",
            "plan",
            "--base-plan",
            "none",
            "--message-id",
            "plan-1",
        )
        self.run_cli("release", "--agent", "codex", "plan")
        self.assertEqual(
            plan,
            self.send(
                "--kind",
                "decision",
                "--thread",
                "plan",
                "--base-plan",
                "none",
                "--message-id",
                "plan-1",
            ),
        )

    def test_stale_plan_is_rejected_and_session_claim_is_not_reentrant(self):
        self.run_cli("claim", "--agent", "codex", "plan")
        plan = self.send(
            "--kind", "decision", "--thread", "plan", "--base-plan", "none"
        )
        self.send(
            "--kind", "decision", "--thread", "plan", "--base-plan", "none", ok=False
        )
        self.send("--kind", "decision", "--thread", "plan", "--base-plan", plan["id"])
        first = self.run_cli("claim", "--agent", "codex", "session:kimi:ki-1")
        self.run_cli("claim", "--agent", "codex", "session:kimi:ki-1", ok=False)
        self.run_cli(
            "release",
            "--agent",
            "codex",
            "session:kimi:ki-1",
            "--claim-id",
            first["id"],
        )
        current = self.run_cli("claim", "--agent", "codex", "session:kimi:ki-1")
        self.run_cli(
            "release",
            "--agent",
            "codex",
            "session:kimi:ki-1",
            "--claim-id",
            first["id"],
            ok=False,
        )
        self.assertEqual(
            self.run_cli("status")["claims"]["session:kimi:ki-1"]["id"], current["id"]
        )

    def test_read_commands_work_without_write_permission(self):
        self.send()
        self.mailbox.chmod(0o400)
        try:
            self.run_cli("status")
            self.run_cli("history")
            self.run_cli("inbox", "--agent", "kimi")
            self.send(ok=False)
        finally:
            self.mailbox.chmod(0o600)

    def test_transfer_recovery_attribution_and_retirement(self):
        self.run_cli("claim", "--agent", "codex", "task:be", "slot:1")
        self.run_cli(
            "transfer", "--agent", "codex", "--to", "kimi", "task:be", "slot:1"
        )
        self.assertEqual(self.run_cli("status")["claims"]["slot:1"]["agent"], "kimi")
        reason = self.root / "recovery.md"
        reason.write_text("Process stopped and artifacts checked")
        release = self.run_cli(
            "release",
            "--agent",
            "codex",
            "--holder",
            "kimi",
            "--reason-file",
            str(reason),
            "task:be",
            "slot:1",
        )
        self.assertEqual((release["agent"], release["holder"]), ("codex", "kimi"))
        self.run_cli("release", "--agent", "codex", "task:typo", ok=False)
        self.run_cli(
            "retire",
            "--agent",
            "codex",
            "--target",
            "kimi",
            "--reason-file",
            str(reason),
        )
        self.assertEqual(self.send("--to", "all")["to"], [])

    def test_registration_conflicts_do_not_overwrite_other_card(self):
        self.run_cli("join", "--agent", "pending", "--harness", "kimi")
        before = self.mailbox.read_bytes()
        self.run_cli(
            "join",
            "--agent",
            "pending",
            "--harness",
            "kimi",
            "--session-id",
            "ki-1",
            ok=False,
        )
        self.run_cli("join", "--agent", "kimi", "--harness", "kimi", ok=False)
        self.assertEqual(before, self.mailbox.read_bytes())

    def test_history_cutoff_and_late_group_reply(self):
        question = self.send("--to", "all")
        self.send()
        captured = self.run_cli("history", "--until", question["id"])["events"]
        self.assertEqual(captured[-1]["id"], question["id"])
        self.run_cli("join", "--agent", "agy", "--harness", "agy")
        self.run_cli(
            "send",
            "--agent",
            "agy",
            "--to",
            "codex",
            "--kind",
            "reply",
            "--reply-to",
            question["id"],
            "--body-file",
            str(self.body),
        )
        self.send("--to", "codex", ok=False)

    def test_retirement_does_not_change_past_history_or_reactivate_implicitly(self):
        cutoff = self.send()["id"]
        before = self.run_cli("history", "--until", cutoff)
        reason = self.root / "retire.md"
        reason.write_text("Confirmed stopped")
        self.run_cli(
            "retire",
            "--agent",
            "codex",
            "--target",
            "kimi",
            "--reason-file",
            str(reason),
        )
        self.assertEqual(before, self.run_cli("history", "--until", cutoff))
        self.run_cli(
            "join",
            "--agent",
            "kimi",
            "--harness",
            "kimi",
            "--session-id",
            "ki-1",
            ok=False,
        )
        self.run_cli(
            "join",
            "--agent",
            "kimi",
            "--harness",
            "kimi",
            "--session-id",
            "ki-1",
            "--reactivate",
        )
        self.assertFalse(self.run_cli("status")["participants"]["kimi"].get("retired"))

    def test_native_session_claim_guards_retire_and_transfer_uses_new_token(self):
        reason = self.root / "retire.md"
        reason.write_text("Confirmed stopped")
        self.run_cli("claim", "--agent", "codex", "session:kimi:typo", ok=False)
        held = self.run_cli("claim", "--agent", "codex", "session:kimi:ki-1")
        self.run_cli(
            "retire",
            "--agent",
            "codex",
            "--target",
            "kimi",
            "--reason-file",
            str(reason),
            ok=False,
        )
        transferred = self.run_cli(
            "transfer",
            "--agent",
            "codex",
            "--to",
            "kimi",
            "session:kimi:ki-1",
            "--claim-id",
            held["id"],
        )
        self.run_cli(
            "release",
            "--agent",
            "kimi",
            "session:kimi:ki-1",
            "--claim-id",
            held["id"],
            ok=False,
        )
        self.run_cli(
            "release",
            "--agent",
            "kimi",
            "session:kimi:ki-1",
            "--claim-id",
            transferred["id"],
        )
        self.run_cli(
            "retire",
            "--agent",
            "codex",
            "--target",
            "kimi",
            "--reason-file",
            str(reason),
        )
        self.run_cli("claim", "--agent", "codex", "session:kimi:ki-1", ok=False)
        self.run_cli("claim", "--agent", "codex", "slot:1")
        self.run_cli("transfer", "--agent", "codex", "--to", "kimi", "slot:1", ok=False)

    def test_retired_sender_can_retrieve_a_recorded_retry_without_new_effects(self):
        sent = self.send("--message-id", "before-retirement")
        reason = self.root / "retire.md"
        reason.write_text("Confirmed stopped")
        self.run_cli(
            "retire",
            "--agent",
            "kimi",
            "--target",
            "codex",
            "--reason-file",
            str(reason),
        )
        before = self.mailbox.read_bytes()
        self.assertEqual(sent, self.send("--message-id", "before-retirement"))
        self.assertEqual(before, self.mailbox.read_bytes())
        self.send(ok=False)

    def test_concurrent_writers_keep_every_message_and_one_claim_wins(self):
        def post(index):
            return self.send("--message-id", f"parallel-{index}")["id"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            identifiers = list(pool.map(post, range(24)))
        self.assertEqual(len(set(identifiers)), 24)
        self.assertEqual(len(self.run_cli("inbox", "--agent", "kimi")["messages"]), 24)

        def claim(actor):
            return subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--file",
                    str(self.mailbox),
                    "claim",
                    "--agent",
                    actor,
                    "task:race",
                ],
                capture_output=True,
                text=True,
                check=False,
            ).returncode

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(claim, ["codex", "kimi"]))
        self.assertEqual(sorted(outcomes), [0, 2])
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            session_results = list(
                pool.map(
                    lambda _: (
                        subprocess.run(
                            [
                                sys.executable,
                                str(SCRIPT),
                                "--file",
                                str(self.mailbox),
                                "claim",
                                "--agent",
                                "codex",
                                "session:kimi:ki-1",
                            ],
                            capture_output=True,
                            text=True,
                            check=False,
                        ).returncode
                    ),
                    range(2),
                )
            )
        self.assertEqual(sorted(session_results), [0, 2])
        self.assertEqual(len(list(self.root.glob("*.jsonl"))), 1)


if __name__ == "__main__":
    unittest.main()
