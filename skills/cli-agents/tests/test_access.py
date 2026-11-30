"""Regression checks for the external Claude read-only execution boundary."""
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("cli_caller", Path(__file__).parents[1] / "cli_caller.py")
caller = importlib.util.module_from_spec(spec)
spec.loader.exec_module(caller)


class ClaudeAccessTests(unittest.TestCase):
    def test_read_only_profiles_expose_only_reading_tools(self):
        for profile, config in caller.MODEL_COMMANDS.items():
            if config["family"] != "claude":
                continue
            for stream in (False, True):
                with self.subTest(profile=profile, stream=stream):
                    command = caller.build_command(profile, access="read-only", stream=stream)
                    tool_options = [arg for arg in command if arg.startswith("--tools=")]
                    self.assertEqual(tool_options, ["--tools=Read,Grep,Glob"])
                    self.assertIn("--safe-mode", command)
                    self.assertEqual(command[command.index("--permission-mode") + 1], "plan")
                    self.assertIn("--disallowedTools=Edit,Write,NotebookEdit", command)
                    self.assertNotIn("--dangerously-skip-permissions", command)

    def test_write_and_inherit_do_not_receive_read_only_tool_boundary(self):
        for access in ("workspace-write", "inherit"):
            command = caller.build_command("claude-opus", access=access)
            self.assertFalse(any(arg.startswith("--tools=") for arg in command))
            self.assertNotIn("--safe-mode", command)

    def test_resume_keeps_read_only_boundary(self):
        command = caller.build_command("claude-opus", session="last", access="read-only")
        self.assertIn("--tools=Read,Grep,Glob", command)
        self.assertIn("--safe-mode", command)


if __name__ == "__main__":
    unittest.main()
