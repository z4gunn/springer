"""What a unit worktree carries that git does not."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from harness_support import git_project

from springer_harness.scheduler.worktrees import Worktrees  # noqa: E402

ENV = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *ENV, *args], capture_output=True, text=True)


class LocalStateTest(unittest.TestCase):
    """The reference run's units found no .venv/bin/python and no .impeccable/ in their trees."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.project = git_project(root / "acme")
        (self.project / ".gitignore").write_text(".venv/\n.impeccable/\n")
        git(self.project, "add", "-A")
        git(self.project, "commit", "-qm", "ignores")
        self.trees = Worktrees(root / "home", "acme", self.project, "acme-1")
        harness_python = root / "home" / "worktrees" / "acme" / ".venv" / "bin" / "python"
        harness_python.parent.mkdir(parents=True)
        harness_python.write_text("#!/bin/sh\n")

    def test_a_unit_tree_has_the_venv_and_a_copy_of_the_ignored_design_notes(self):
        notes = self.project / ".impeccable" / "surfaces" / "site-index-html.md"
        notes.parent.mkdir(parents=True)
        notes.write_text("surface\n")
        tree, _ = self.trees.claim("U-0001", "main")
        self.assertTrue((tree / ".venv" / "bin" / "python").exists())
        self.assertEqual((tree / ".impeccable" / "surfaces" / "site-index-html.md").read_text(), "surface\n")
        self.assertFalse((tree / ".impeccable").is_symlink(), "a copy, so the unit cannot change the person's")
        self.assertEqual(git(tree, "status", "--porcelain", "-uall").stdout, "", "nothing a unit could commit")
        self.assertEqual(git(self.project, "status", "--porcelain", "-uall").stdout, "")
        tree, _ = self.trees.claim("U-0001", "main")
        self.assertTrue((tree / ".venv").is_symlink(), "a retry keeps the same tree")
        self.assertIsNone(self.trees.release("U-0001"), "what the harness carried never keeps a worktree")
        self.assertFalse(tree.exists())
        self.assertTrue((self.project / ".impeccable" / "surfaces" / "site-index-html.md").exists())

    def test_a_tracked_path_is_never_copied_over(self):
        (self.project / ".gitignore").write_text(".venv/\n")
        (self.project / ".impeccable").mkdir()
        (self.project / ".impeccable" / "x.md").write_text("tracked\n")
        git(self.project, "add", "-A")
        git(self.project, "commit", "-qm", "track it")
        tree, _ = self.trees.claim("U-0001", "main")
        self.assertEqual((tree / ".impeccable" / "x.md").read_text(), "tracked\n")
        self.assertEqual(git(tree, "status", "--porcelain", "-uall").stdout, "")


class CarriedIgnoredTest(unittest.TestCase):
    """A monorepo instance's units would have run with no .env, no package node_modules,
    and none of the person's local fixtures, so tests and product checks fail in the tree
    and on the base alike."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.project = git_project(root / "acme")
        self.extra = []
        (self.project / ".gitignore").write_text(
            ".env\nnode_modules/\n.worktrees/\ntests/fixtures/local/*\n!tests/fixtures/local/.gitkeep\n")
        (self.project / "package-lock.json").write_text('{"v": 1}\n')
        for package in ("web", "worker"):
            (self.project / "packages" / package).mkdir(parents=True)
            (self.project / "packages" / package / "package.json").write_text("{}\n")
        (self.project / "tests" / "fixtures" / "local").mkdir(parents=True)
        (self.project / "tests" / "fixtures" / "local" / ".gitkeep").write_text("")
        git(self.project, "add", "-A")
        git(self.project, "commit", "-qm", "monorepo")
        self.trees = Worktrees(root / "home", "acme", self.project, "acme-1", carried=lambda: self.extra)

    def modules(self, rel):
        folder = self.project / rel / ".bin"
        folder.mkdir(parents=True)
        (folder / "tool").write_text("#!/bin/sh\n")

    def test_each_package_gets_its_own_node_modules(self):
        self.modules("node_modules")
        self.modules("packages/web/node_modules")
        self.modules("packages/gone/node_modules")
        self.modules(".worktrees/feat-x/node_modules")
        tree, _ = self.trees.claim("U-0001", "main")
        self.assertTrue((tree / "node_modules" / ".bin" / "tool").is_file())
        self.assertTrue((tree / "packages" / "web" / "node_modules" / ".bin" / "tool").is_file())
        self.assertFalse((tree / "packages" / "worker" / "node_modules").exists(), "the person has none there")
        self.assertFalse((tree / "packages" / "gone").exists(), "a package the branch does not have")
        self.assertFalse((tree / ".worktrees").exists(), "a hidden folder is never a package")
        self.assertEqual(git(tree, "status", "--porcelain", "-uall").stdout, "")

    def test_a_checkout_behind_main_falls_back_to_the_daemon_clone_s_modules(self):
        """The person's checkout was 205 commits behind with an older lockfile, so no
        node_modules reached a unit cut from main, and its product checks failed on
        missing modules. The daemon's clone matched."""
        self.modules("node_modules")
        behind = git_project(self.project.parent / "person")
        (behind / "package-lock.json").write_text('{"v": 0}\n')
        (behind / "node_modules").mkdir()
        trees = Worktrees(self.project.parent / "home2", "acme", self.project, "acme-1", local=behind)
        tree, _ = trees.claim("U-0001", "main")
        self.assertTrue((tree / "node_modules" / ".bin" / "tool").is_file())

    def test_a_retry_adds_a_package_folder_the_first_claim_missed(self):
        self.modules("node_modules")
        tree, _ = self.trees.claim("U-0001", "main")
        self.modules("packages/worker/node_modules")
        self.trees.claim("U-0001", "main")
        self.assertTrue((tree / "packages" / "worker" / "node_modules" / ".bin" / "tool").is_file())

    def test_the_env_file_and_the_project_s_fixtures_are_copied_and_never_committed(self):
        (self.project / ".env").write_text("DATABASE_URL=postgres://local\n")
        (self.project / "tests" / "fixtures" / "local" / "sample.pdf").write_text("pdf\n")
        tree, _ = self.trees.claim("U-0001", "main")
        self.assertEqual((tree / ".env").read_text(), "DATABASE_URL=postgres://local\n")
        self.assertFalse((tree / "tests" / "fixtures" / "local" / "sample.pdf").exists(), "not carried until named")
        self.extra = ["tests/fixtures/local/", "/etc", "../outside"]
        self.assertEqual(self.trees.carried_paths()[-1], "tests/fixtures/local/")
        self.assertNotIn("/etc", self.trees.carried_paths())
        self.assertNotIn("../outside", self.trees.carried_paths())
        (tree / ".env").write_text("changed by the unit\n")
        self.trees.claim("U-0001", "main")
        self.assertEqual((tree / "tests" / "fixtures" / "local" / "sample.pdf").read_text(), "pdf\n",
                         "a half-tracked folder still gets its ignored files")
        self.assertEqual((tree / ".env").read_text(), "changed by the unit\n", "a retry keeps the unit's copy")
        self.assertEqual(git(tree, "status", "--porcelain", "-uall").stdout, "", "nothing a unit could commit")
        self.assertEqual((self.project / ".env").read_text(), "DATABASE_URL=postgres://local\n")

    def test_a_base_scratch_tree_has_the_same_files_the_unit_had(self):
        self.modules("node_modules")
        self.modules("packages/web/node_modules")
        (self.project / ".env").write_text("A=1\n")
        sha = git(self.project, "rev-parse", "HEAD").stdout.strip()
        scratch = self.trees.scratch_at(sha)
        self.addCleanup(self.trees.drop_scratch, scratch)
        self.assertTrue((scratch / "packages" / "web" / "node_modules" / ".bin" / "tool").is_file())
        self.assertEqual((scratch / ".env").read_text(), "A=1\n")


    def test_a_base_scratch_tree_takes_node_modules_from_the_unit_when_the_person_lags(self):
        """The person's checkout had an older lockfile than main, so every base tree in
        the run went without node_modules. The unit's own tree tracks main."""
        self.modules("node_modules")
        (self.project / "package-lock.json").write_text('{"v": 2}\n')
        git(self.project, "commit", "-qam", "lock moves on main")
        sha = git(self.project, "rev-parse", "HEAD").stdout.strip()
        (self.project / "package-lock.json").write_text('{"v": 1}\n')  # the person's copy lags
        unit = self.project.parent / "unit-tree"
        (unit / "node_modules" / ".bin").mkdir(parents=True)
        (unit / "node_modules" / ".bin" / "unit-tool").write_text("#!/bin/sh\n")
        (unit / "package-lock.json").write_text('{"v": 2}\n')
        scratch = self.trees.scratch_at(sha, also=(unit,))
        self.addCleanup(self.trees.drop_scratch, scratch)
        self.assertTrue((scratch / "node_modules" / ".bin" / "unit-tool").is_file())
        self.assertFalse((scratch / "node_modules" / ".bin" / "tool").exists(), "not the lagging copy")

if __name__ == "__main__":
    unittest.main()


class OwnChangeTest(unittest.TestCase):
    """A stacked unit recorded at L0 gated at L2 for the auth files its parent changed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.project = git_project(root / "acme")
        self.trees = Worktrees(root / "home", "acme", self.project, "acme-1")

    def commit(self, tree, name, text="x\n"):
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)
        git(tree, "add", "-A")
        git(tree, "commit", "-qm", name)

    def test_a_stacked_unit_is_scored_on_its_own_commits_after_its_parent_lands_as_a_squash(self):
        parent, parent_branch = self.trees.claim("U-0001", "main")
        self.commit(parent, "src/auth/session.ts")
        child, _ = self.trees.claim("U-0002", parent_branch)
        self.commit(child, "docs/notes.md")
        self.assertEqual(self.trees.changed_paths("U-0002", parent_branch), ["docs/notes.md"])
        # The parent lands on main as a squash, so main holds its change under a new commit
        # and the child's branch still carries the parent's own.
        git(self.project, "merge", "--squash", parent_branch)
        git(self.project, "commit", "-qm", "squash U-0001")
        self.commit(self.project, "src/auth/session.ts", "moved on\n")
        self.assertEqual(self.trees.changed_paths("U-0002", "main"), ["docs/notes.md"])

    def test_a_unit_s_own_change_to_a_flagged_path_still_counts(self):
        parent, parent_branch = self.trees.claim("U-0001", "main")
        self.commit(parent, "src/ok.ts")
        child, _ = self.trees.claim("U-0002", parent_branch)
        self.commit(child, "src/auth/session.ts")
        self.assertEqual(self.trees.changed_paths("U-0002", "main"), ["src/auth/session.ts"])
        self.assertEqual(self.trees.changed_paths("U-0001", "main"), ["src/ok.ts"])


class JoinTest(OwnChangeTest):
    """A feature's units land on one branch, the one its pull request is open from."""

    def head(self, branch):
        return git(self.project, "rev-parse", branch).stdout.strip()

    def test_a_unit_lands_on_the_branch_it_joins_and_a_second_merges_what_moved(self):
        lead, lead_branch = self.trees.claim("U-0001", "main")
        self.commit(lead, "api/roles.ts")
        self.trees.release("U-0001")
        first, first_branch = self.trees.claim("U-0002", lead_branch)
        second, second_branch = self.trees.claim("U-0003", lead_branch)
        self.commit(first, "web/Roles.tsx")
        self.commit(second, "web/Team.tsx")
        self.assertIsNone(self.trees.join("U-0002", "U-0001"))
        self.assertEqual(self.head(lead_branch), self.head(first_branch), "a fast-forward")
        self.assertIsNone(self.trees.join("U-0003", "U-0001"), "the branch moved, so it is merged in first")
        self.assertEqual(self.head(lead_branch), self.head(second_branch))
        files = git(self.project, "ls-tree", "-r", "--name-only", lead_branch).stdout.split()
        self.assertLessEqual({"api/roles.ts", "web/Roles.tsx", "web/Team.tsx"}, set(files))
        self.assertEqual(self.trees.changed_paths("U-0001", "main"), ["api/roles.ts", "web/Roles.tsx", "web/Team.tsx"])

    def test_a_conflict_with_the_branch_it_joins_is_sent_back_to_the_unit_and_lands_nothing(self):
        lead, lead_branch = self.trees.claim("U-0001", "main")
        self.commit(lead, "api/roles.ts")
        self.trees.release("U-0001")
        first, _ = self.trees.claim("U-0002", lead_branch)
        second, _ = self.trees.claim("U-0003", lead_branch)
        self.commit(first, "web/shared.ts", "one\n")
        self.commit(second, "web/shared.ts", "two\n")
        self.assertIsNone(self.trees.join("U-0002", "U-0001"))
        before = self.head(lead_branch)
        problem = self.trees.join("U-0003", "U-0001")
        self.assertIn("resolve the conflicts", problem)
        self.assertEqual(self.head(lead_branch), before)
        self.assertEqual(git(second, "status", "--porcelain").stdout, "", "the failed merge is undone")
