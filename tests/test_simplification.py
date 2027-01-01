"""Exercise the boundaries where unnecessary coordination used to block work."""

import contextlib
import json
import shlex
import sys
from unittest.mock import patch

from support import TASK, Sandbox

from relay.core.model import EMPTY, Stop
from relay.workspace import git as workspace


def check(code):
    return shlex.join([sys.executable, "-I", "-c", code])


class Handoffs(Sandbox):
    def test_same_passing_check_runs_once_while_agents_discuss(self):
        cmd = check("open('.git/check-calls','a').write('x');print('verified once')")
        self.relay("codex", TASK, "--check", cmd, case="debate")
        self.assertEqual((self.repo / ".git/check-calls").read_text(), "x")
        self.assertEqual(len(self.calls()), 6)
        self.assertEqual(self.state()["phase"], "done")

    def test_failing_check_permits_discussion_and_prevents_approval(self):
        out = self.relay(
            "claude",
            TASK,
            "--check",
            check("raise SystemExit(3)"),
            "--rounds",
            "2",
            case="valid",
            code=2,
        )
        self.assertIn("Approval withheld", out)
        self.assertEqual(
            self.calls(), ["claude execute 1", "codex review 1", "claude execute 2", "codex review 2"]
        )
        self.assertEqual(self.state()["phase"], "execute")
        self.assertNotIn("APPROVED", self.relay("chat"))
        prompts = [
            json.loads(line)["text"] for line in (self.repo / ".git/prompts").read_text().splitlines()
        ]
        self.assertTrue(all("User check exited 3" in prompt for prompt in prompts[1:]))

    def test_changed_patch_invalidates_a_pass(self):
        cmd = check("open('.git/check-calls','a').write('x')")
        self.relay("claude", TASK, "--check", cmd, case="normal")
        self.assertEqual((self.repo / ".git/check-calls").read_text(), "xx")

    def test_no_diagnostic_copies_on_the_handoff_path(self):
        self.relay("codex", TASK)
        self.assertFalse(any(p.suffix in (".json", ".md", ".diff") for p in self.job().rglob("*")))
        self.assertIn("empty list", self.relay("chat"))

    def test_blocked_or_aborted_review_does_not_hide_user_changes(self):
        self.relay("codex", TASK, case="blocked_review", code=2)
        (self.repo / "mean.py").write_text("new changes")
        self.assertIn("outside", self.relay("resume", "--answer", "Continue", code=2))
        self.assertEqual(self.state()["phase"], "blocked")
        self.assertEqual(len(self.calls()), 2)


class Checkout(Sandbox):
    def test_tracked_only_avoids_index_reconstruction(self):
        with contextlib.chdir(self.repo), patch.dict("os.environ", self.env):
            base = workspace.starting_point()
            self.assertEqual(workspace.snapshot(self.repo / ".git", base), (EMPTY, ""))
            (self.repo / "mean.py").write_text("new content\n")
            with patch.object(workspace, "git", wraps=workspace.git) as command:
                key, diff = workspace.snapshot(self.repo / ".git", base)
            self.assertNotEqual(key, EMPTY)
            self.assertIn("+new content", diff)
            self.assertLessEqual(command.call_count, 2)

    def test_new_and_deleted_paths_preserve_the_real_index(self):
        with contextlib.chdir(self.repo), patch.dict("os.environ", self.env):
            base = workspace.starting_point()
            (self.repo / "new\n? file").write_text("fresh\n")
            (self.repo / "obsolete").unlink()
            key, diff = workspace.snapshot(self.repo / ".git", base)
            self.assertIn("+fresh", diff)
            self.assertIn("deleted file mode", diff)
            self.assertFalse(self.git("diff", "--cached", "--name-only"))
            self.assertEqual(key, workspace.snapshot(self.repo / ".git", base)[0])

    def test_unborn_and_detached_head(self):
        self.git("switch", "--detach", "-q")
        with contextlib.chdir(self.repo), patch.dict("os.environ", self.env):
            base = workspace.starting_point()
            self.assertEqual(workspace.snapshot(self.repo / ".git", base), (EMPTY, ""))
            self.git("switch", "--orphan", "new", "-q")
            with self.assertRaisesRegex(Stop, "existing commit"):
                workspace.starting_point()

    def test_staging_is_rejected_even_if_the_worktree_is_restored(self):
        with contextlib.chdir(self.repo), patch.dict("os.environ", self.env):
            base = workspace.starting_point()
            target = self.repo / "mean.py"
            before = target.read_bytes()
            target.write_text("staged\n")
            self.git("add", "mean.py")
            target.write_bytes(before)
            with self.assertRaisesRegex(Stop, "staging"):
                workspace.snapshot(self.repo / ".git", base)
