"""Exercise Git snapshots against a real checkout."""

import contextlib
from unittest.mock import patch

from support import Sandbox

from relay import workspace
from relay.model import EMPTY, Stop


class Checkout(Sandbox):
    def setUp(self):
        super().setUp()
        self.enterContext(contextlib.chdir(self.repo))
        self.enterContext(patch.dict("os.environ", self.env, clear=True))
        self.base = workspace.starting_point()

    def snapshot(self):
        return workspace.snapshot(self.repo / ".git", self.base)

    def test_only_unstaged_text_is_reviewable(self):
        self.assertEqual(self.snapshot(), (EMPTY, ""))
        target = self.repo / "mean.py"
        target.write_text("new content\n")
        key, diff = self.snapshot()
        self.assertNotEqual(key, EMPTY)
        self.assertIn("+new content", diff)
        target.write_bytes(b"\0binary")
        with self.assertRaisesRegex(Stop, "Binary change"):
            self.snapshot()

    def test_new_and_deleted_paths_preserve_the_real_index(self):
        (self.repo / "new\n? file").write_text("fresh\n")
        (self.repo / "obsolete").unlink()
        key, diff = self.snapshot()
        self.assertIn("+fresh", diff)
        self.assertIn("deleted file mode", diff)
        self.assertFalse(self.git("diff", "--cached", "--name-only"))
        self.assertEqual(key, self.snapshot()[0])

    def test_unborn_and_detached_head(self):
        self.git("switch", "--detach", "-q")
        self.base = workspace.starting_point()
        self.assertEqual(self.snapshot(), (EMPTY, ""))
        self.git("switch", "--orphan", "new", "-q")
        with self.assertRaisesRegex(Stop, "existing commit"):
            workspace.starting_point()

    def test_staging_is_rejected_even_if_the_worktree_is_restored(self):
        target = self.repo / "mean.py"
        before = target.read_bytes()
        target.write_text("staged\n")
        self.git("add", "mean.py")
        target.write_bytes(before)
        with self.assertRaisesRegex(Stop, "staging"):
            self.snapshot()
