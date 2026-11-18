"""The run branch: a run's proposed docs collect on run/<run-id>, a review gate links to
them there, and they land on the default branch only once code is built on them or the
run ends. A run once pushed its PRD and architecture options to main before anyone had
reviewed them, and the person could read them only in the daemon's clone."""

import subprocess
import unittest

from harness_support import RUN, EngineCase

from springer_harness.notify.slack import gate_blocks
from springer_harness.providers.mock import MockSourceHost
from springer_harness.scheduler.engine import RunEngine
from springer_harness.scheduler.plan import CannedPlanner, PlanBatch, UnitDraft
from springer_harness.scheduler.worktrees import Worktrees
from springer_harness.state.usage import UsageWindow

GIT = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
REVIEW_OPTIONS = [{"option": "approve", "consequence": "the build starts"}]


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True).stdout.strip()


class ReviewHost(MockSourceHost):
    def __init__(self):
        super().__init__()
        self.published, self.reviews = [], []

    def publish(self, project, branch):
        self.published.append(branch)

    def review_pr(self, project, branch, base, title, body):
        self.reviews.append((branch, base, title))
        return "https://example.invalid/pull/7"


class RunBranchCase(EngineCase):
    def setUp(self):
        super().setUp()
        self.host = ReviewHost()

    def engine(self, batches=(), provider=None, owner="daemon:test:1", maximum=2):
        provider = provider or self.provider
        return RunEngine("app", self.project, RUN, provider, CannedPlanner(batches), self.host,
                         Worktrees(self.home, "app", self.project, RUN),
                         UsageWindow(self.home, provider.name, self.clock, maximum), owner, self.clock)

    def propose(self, worktrees, name="docs/prd.md", text="the PRD\n"):
        """A unit's commit on its branch, integrated the way Check integrates an artifact."""
        worktrees.review_base()
        path, _ = worktrees.claim("U-0001", worktrees.integration_target())
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
        git(path, "add", "-A")
        git(path, *GIT, "commit", "-qm", f"docs: {name}")
        self.assertIsNone(worktrees.integrate("U-0001"))
        worktrees.release("U-0001")

    def on_main(self, name):
        return subprocess.run(["git", "-C", str(self.project), "cat-file", "-e", f"main:{name}"],
                              capture_output=True).returncode == 0


class WorktreesTest(RunBranchCase):
    def test_a_proposal_lands_on_the_run_branch_and_not_on_main(self):
        worktrees = self.engine().worktrees
        self.propose(worktrees)
        self.assertFalse(self.on_main("docs/prd.md"))
        self.assertEqual(git(self.project, "show", f"run/{RUN}:docs/prd.md"), "the PRD")
        self.assertEqual(worktrees.pending_review(), ["docs/prd.md"])

    def test_landing_moves_the_proposal_to_main_and_leaves_nothing_pending(self):
        worktrees = self.engine().worktrees
        self.propose(worktrees)
        files, problem = worktrees.land_run_branch()
        self.assertEqual((files, problem), (["docs/prd.md"], None))
        self.assertTrue(self.on_main("docs/prd.md"))
        self.assertEqual(worktrees.pending_review(), [])
        self.assertEqual(worktrees.land_run_branch(), ([], None))

    def test_the_run_branch_takes_in_what_main_merged_and_keeps_its_proposal(self):
        worktrees = self.engine().worktrees
        self.propose(worktrees)
        (self.project / "app.ts").write_text("export {}\n")
        git(self.project, "add", "-A")
        git(self.project, *GIT, "commit", "-qm", "feat: merged code")
        self.assertEqual(worktrees.review_base(), f"run/{RUN}")
        self.assertEqual(git(self.project, "show", f"run/{RUN}:app.ts"), "export {}")
        self.assertEqual(worktrees.pending_review(), ["docs/prd.md"])

    def test_a_landed_run_branch_follows_main_forward(self):
        worktrees = self.engine().worktrees
        self.propose(worktrees)
        worktrees.land_run_branch()
        (self.project / "app.ts").write_text("export {}\n")
        git(self.project, "add", "-A")
        git(self.project, *GIT, "commit", "-qm", "feat: merged code")
        worktrees.review_base()
        self.assertEqual(git(self.project, "rev-parse", f"run/{RUN}"), git(self.project, "rev-parse", "main"))

    def test_with_no_run_id_an_artifact_lands_on_main_as_before(self):
        worktrees = Worktrees(self.home, "app", self.project)
        self.assertIsNone(worktrees.review_base())
        self.assertEqual(worktrees.integration_target(), "main")


class EngineTest(RunBranchCase):
    def review_gate(self, engine):
        gate = engine.gates.open("direction-review", "L3", [], "Approve the PRD?", REVIEW_OPTIONS,
                                 context={"design_session": True})
        engine._attach_review(gate)
        return engine.gates.get(gate["content"]["checkpoint_id"])["content"]

    def test_a_review_gate_links_to_the_draft_pr_and_the_branch(self):
        engine = self.engine()
        self.propose(engine.worktrees)
        content = self.review_gate(engine)
        self.assertEqual(content["context"]["review_branch"], f"run/{RUN}")
        self.assertEqual(content["context"]["review_files"], ["docs/prd.md"])
        self.assertEqual(content["context"]["review_pr"], "https://example.invalid/pull/7")
        self.assertEqual(self.host.reviews[0][:2], (f"run/{RUN}", "main"))
        self.assertIn(f"run/{RUN}", self.host.published)

    def test_nothing_lands_while_the_review_gate_waits(self):
        engine = self.engine()
        self.propose(engine.worktrees)
        self.review_gate(engine)
        self.assertFalse(engine._land("a pull request opened"))
        self.assertFalse(self.on_main("docs/prd.md"))

    def test_a_build_unit_after_the_answer_lands_the_reviewed_docs(self):
        build = PlanBatch(units=[UnitDraft(key="skeleton", agent="spgr-agent-frontend-developer")],
                          phase="development", rationale="build")
        engine = self.engine([build])
        self.propose(engine.worktrees)
        gate = self.review_gate(engine)
        engine.gates.answer(gate["checkpoint_id"], "approve", "test")
        self.tick_until(engine, lambda: bool(engine.units.ids()) and engine.units.state("U-0001")["state"] != "ready")
        self.assertTrue(self.on_main("docs/prd.md"))
        self.assertEqual([e["why"] for e in self.events(engine, "run_branch_landed")], ["a build unit started"])

    def test_a_rework_unit_after_the_answer_leaves_the_docs_on_the_branch(self):
        rework = PlanBatch(units=[UnitDraft(key="amend", agent="spgr-agent-product-manager")], phase="requirements", rationale="amend")
        engine = self.engine([rework])
        self.propose(engine.worktrees)
        gate = self.review_gate(engine)
        engine.gates.answer(gate["checkpoint_id"], "approve", "test")
        self.tick_until(engine, lambda: bool(engine.units.ids()) and engine.units.state("U-0001")["state"] != "ready")
        self.assertFalse(self.on_main("docs/prd.md"))


class SlackTest(unittest.TestCase):
    def test_the_gate_message_says_where_to_read_the_proposal(self):
        view = {"gate_id": "G-0001", "level": "L3", "run_id": "acme-3", "prompt": "Approve the PRD?",
                "project": "acme", "options": [], "review": None,
                "findings": {"total": 0, "counts": {}, "top": []}, "answerable": True,
                "review_pr": "https://example.invalid/pull/7", "review_branch": "run/acme-3",
                "review_files": [f"docs/f{i}.md" for i in range(10)]}
        text = "\n".join(b["text"]["text"] for b in gate_blocks(view) if b.get("text"))
        self.assertIn("Review the proposal: https://example.invalid/pull/7", text)
        self.assertIn("git fetch && git switch run/acme-3", text)
        self.assertIn("…and 2 more", text)


if __name__ == "__main__":
    unittest.main()
