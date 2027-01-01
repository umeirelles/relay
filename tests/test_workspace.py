"""Exercise Git snapshots against a real checkout."""

import contextlib
from unittest.mock import patch

from support import Sandbox

from relay import workspace
from relay.model import EMPTY, Stop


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
