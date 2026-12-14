"""The scheduler against the mock provider. Covers the list in the state model's
Validation section: every unit transition, overlapping cycles with a disjointness
conflict, a handoff, a dead session, a restart with units in each state, a parked
window, and a stale lock takeover, plus one canned run from plan to complete."""

import json
import shutil
import subprocess
import threading
import time
import unittest
from unittest import mock

from harness_support import HAVE_JSONSCHEMA, OWNER, EngineCase, registry, schema_errors

from springer_harness.check.risk import level_for
from springer_harness.check.verdict import normalize_findings
from springer_harness.common import iso, read_json
from springer_harness.errors import IllegalTransition
from springer_harness.providers.mock import Attempt, MockProvider, fail_result, pr_result
from springer_harness.scheduler.engine import overlaps
from springer_harness.scheduler.plan import GateDraft, PlanBatch, UnitDraft
from springer_harness.state.units import TRANSITIONS, is_terminal


def batch(*units, gates=(), phase="development", barrier=True):
    return PlanBatch(phase=phase, rationale="test", units=list(units), gates=list(gates), barrier=barrier)


def unit(key, agent="spgr-agent-backend-developer", **fields):
    return UnitDraft(key=key, agent=agent, **fields)


class GatingNoteTest(unittest.TestCase):
    def test_a_session_is_told_to_leave_product_commands_to_the_harness(self):
        """U-0308 ran its 15 product checks itself, was refused, and returned blocked, so
        the harness never ran them."""
        from springer_harness.scheduler.engine import gating_note
        tests_only = gating_note([{"name": "unit", "kind": "test", "command": "npm test"}])
        self.assertIn("Run the test and check commands yourself", tests_only)
        self.assertNotIn("product command", tests_only)
        with_product = gating_note([{"name": "team", "kind": "product", "command": "bash team.sh"}])
        self.assertIn("Do not run a product command yourself", with_product)
        self.assertIn("- team (product): bash team.sh", with_product)


class TransitionTest(EngineCase):
    def test_every_edge_is_allowed_and_every_other_is_refused(self):
        engine = self.engine()
        counter = 0
        for start, targets in TRANSITIONS.items():
            for to in TRANSITIONS:
                counter += 1
                unit_id = f"U-{counter:04d}"
                engine.units.create({"unit_id": unit_id, "budget": {"wall_clock_seconds": 1}})
                engine.units.save({**engine.units.state(unit_id), "state": start})
                if to in targets:
                    self.assertEqual(engine.units.transition(unit_id, to, "test")["state"], to)
                else:
                    with self.assertRaises(IllegalTransition):
                        engine.units.transition(unit_id, to, "test")

    def test_a_crash_between_ledger_and_state_file_is_repaired_from_the_ledger(self):
        engine = self.engine()
        engine.units.create({"unit_id": "U-0001"})
        engine.ledger.append("unit_state", unit_id="U-0001", **{"from": "planned"}, to="ready", reason="crashed after")
        self.assertEqual(engine.units.repair_from_ledger(), ["U-0001"])
        self.assertEqual(engine.units.state("U-0001")["state"], "ready")

    def test_a_unit_half_created_is_not_listed_and_its_id_is_not_reused(self):
        """The API's live stream read a unit's folder between its spec and its state, and
        the run summary raised NotFound, which dropped the TUI's stream."""
        engine = self.engine()
        engine.units.create({"unit_id": "U-0001"})
        (engine.units.unit_dir("U-0002")).mkdir()
        (engine.units.unit_dir("U-0002") / "spec.json").write_text("{}")
        self.assertEqual(engine.units.ids(), ["U-0001"])
        self.assertEqual(engine.units.next_id(), "U-0003")
        engine.project()

    def test_terminal_means_done_cancelled_or_exhausted(self):
        self.assertTrue(is_terminal({"state": "done", "retries_spent": 0}))
        self.assertTrue(is_terminal({"state": "blocked", "retries_spent": 3}))
        self.assertFalse(is_terminal({"state": "blocked", "retries_spent": 0}))


class SessionLifecycleTest(EngineCase):
    def test_handoff_spawns_the_next_session_with_the_handoff_in_its_brief(self):
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(end="handoff"), Attempt()]
        engine = self.engine([batch(unit("a"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        state = engine.units.state("U-0001")
        self.assertEqual(state["sessions"], ["S-0001", "S-0002"])
        self.assertEqual(state["retries_spent"], 0)
        self.assertIn("Continue U-0001", self.provider.spawned[1].brief)
        self.assertEqual(engine.sessions("U-0001").get("S-0001")["state"], "handoff")

    def test_a_dead_session_redispatches_and_spends_no_retry(self):
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(end="die"), Attempt()]
        engine = self.engine([batch(unit("a"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        record = engine.units.state("U-0001")
        self.assertEqual(record["retries_spent"], 0)
        self.assertIn("abandoned", [h["state"] for h in record["history"]])
        self.assertEqual(engine.sessions("U-0001").get("S-0001")["outcome"], "dead")

    def test_a_session_over_its_wall_clock_is_killed_and_redispatched(self):
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(ticks=1000), Attempt()]
        engine = self.engine([batch(unit("a", wall_clock_seconds=60))])
        engine.tick()
        self.clock.advance(61)
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(engine.sessions("U-0001").get("S-0001")["outcome"], "killed")


class GateRequestTest(EngineCase):
    """A headless session has nobody to ask, so it leaves a file and returns."""

    REQUEST = {"checkpoint_type": "scope-change", "decision_prompt": "Drop the export feature?",
               "options": [{"option": "drop", "consequence": "It goes."}, {"option": "keep", "consequence": "It stays."}],
               "decisions": [{"decision_id": "D1", "kind": "question", "prompt": "Which format?"}]}

    def run_until_blocked(self, request=None):
        engine = self.engine([batch(unit("a"))])
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(ticks=2), Attempt()]
        engine.tick()
        session_dir = engine.sessions("U-0001").dir("S-0001")
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "gate-request.json").write_text(json.dumps(request or self.REQUEST))
        return engine

    def test_it_opens_an_l3_gate_holding_the_unit_and_the_answer_reaches_the_next_brief(self):
        engine = self.run_until_blocked()
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "blocked")
        gate = engine.gates.open_gates()[0]["content"]
        self.assertEqual((gate["level"], gate["holds"], gate["checkpoint_type"]), ("L3", ["U-0001"], "scope-change"))
        self.assertEqual(list((engine.run_dir / "artifacts").glob("E-*.json")), [], "asking is not an escalation")
        self.assertEqual(engine.units.state("U-0001")["retries_spent"], 0)
        engine.gates.answer(gate["checkpoint_id"], "keep", "human", free_text="Users asked for it.",
                            decisions=[{"decision_id": "D1", "response": "CSV"}])
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")
        brief = self.provider.spawned[-1].brief
        for needle in ("keep", "Users asked for it.", "Decision D1: Which format? Answer: CSV"):
            self.assertIn(needle, brief)

    def test_an_option_that_contradicts_a_decision_loses_in_the_brief_and_the_record(self):
        """A person answered "No" to a decision while the bundled option they also picked
        said "Accept all recommended", and the unit's brief put the option first."""
        engine = self.run_until_blocked()
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "blocked")
        gate_id = engine.gates.open_gates()[0]["content"]["checkpoint_id"]
        engine.gates.answer(gate_id, "drop", "human", decisions=[{"decision_id": "D1", "response": "No export at all"}])
        content = engine.gates.get(gate_id)["content"]
        self.assertEqual(content["response"]["authoritative"], "decisions")
        answered = [e for e in self.events(engine, "gate_answered")][-1]
        self.assertEqual((answered["decisions"], answered["authoritative"]), ({"D1": "No export at all"}, "decisions"))
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")
        brief = self.provider.spawned[-1].brief
        self.assertIn("the decision's answer wins", brief)
        self.assertLess(brief.index("decision by decision"), brief.index("Decision D1"))
        if HAVE_JSONSCHEMA:
            self.assertEqual(schema_errors("hil-checkpoint-v2", engine.gates.get(gate_id), registry()), [])

    def test_a_session_s_question_typed_as_a_merge_gate_still_releases_the_unit_when_answered(self):
        """A builder asked how to rebase its pull request under checkpoint_type pr-merge.
        The answer was read as a merge gate's, which acts only on send_back, and the unit
        stayed blocked."""
        engine = self.run_until_blocked({"checkpoint_type": "pr-merge", "decision_prompt": "Rebase PR 7 how?",
                                         "options": [{"option": "harness rebases", "consequence": "It is rebased."},
                                                     {"option": "leave it", "consequence": "It waits."}]})
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "blocked")
        gate_id = engine.gates.open_gates()[0]["content"]["checkpoint_id"]
        engine.gates.answer(gate_id, "harness rebases", "human")
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")
        self.assertIn("harness rebases", self.provider.spawned[-1].brief)
        self.assertEqual(engine._merge_gates("U-0001"), [], "the question is not a merge decision")

    def test_check_running_again_after_a_crash_opens_one_gate(self):
        engine = self.run_until_blocked()
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "blocked")
        state = engine.units.state("U-0001")
        engine.units.save({**state, "state": "checking"})
        engine.check()
        self.assertEqual(len(engine.gates.all()), 1)

    def test_a_malformed_request_goes_back_with_the_fix_and_spends_no_retry(self):
        """The reference run's unit used its last retry on a gate request it wrote in the
        wrong shape, and that opened an L3 gate a person had to answer with retry."""
        for bad in ({"checkpoint_type": "made-up", "decision_prompt": "x", "options": [{"option": "a", "consequence": "b"}]},
                    {**self.REQUEST, "checkpoint_type": "production-release"},
                    {"checkpoint_type": "scope-change", "decision_prompt": "x", "options": []},
                    {"checkpoint_type": "scope-change", "decision_prompt": "x", "options": [{"option": "a"}]},
                    {**self.REQUEST, "decisions": [{"decision_id": "D1", "kind": "nope", "prompt": "x"}]}):
            with self.subTest(bad):
                shutil.rmtree(self.project / "runs", ignore_errors=True)
                engine = self.run_until_blocked(bad)
                self.tick_until(engine, lambda: len(engine.units.state("U-0001")["sessions"]) > 1)
                self.assertEqual(engine.gates.all(), [])
                self.assertEqual(engine.units.state("U-0001")["retries_spent"], 0, "a shape slip costs no retry")
                self.assertIn("gate-request.json was refused", self.provider.spawned[-1].brief)

    def test_a_gate_whose_units_are_all_cancelled_is_retired(self):
        """A cancelled unit left its merge gate open in Slack, inviting a merge of a PR
        nobody wanted any more."""
        engine = self.run_until_blocked()
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "blocked")
        self.assertEqual(len(engine.gates.open_gates()), 1)
        engine.cancel_unit("U-0001", "test")
        engine.tick()
        self.assertEqual(engine.gates.open_gates(), [])
        gate = engine.gates.all()[0]["content"]
        self.assertTrue(gate["context"]["retired"])
        self.assertEqual(len(self.events(engine, "gate_retired")), 1)
        engine.tick()
        self.assertEqual(len(self.events(engine, "gate_retired")), 1, "retired once")

    def test_an_unlock_request_records_the_ruling_when_approved(self):
        """The reference run's scaffold needed two locked config files and the rulings
        had to be written by hand. A request naming unlock_paths gets an unlock option,
        and approving it writes the ruling the protection hook reads."""
        request = {**self.REQUEST, "decision_prompt": "Fix the lint config?",
                   "unlock_paths": [{"path": "eslint.config.js", "reason": "drop a redundant rule block"}]}
        engine = self.run_until_blocked(request)
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "blocked")
        gate = engine.gates.open_gates()[0]["content"]
        self.assertEqual(gate["options"][0]["option"], "unlock")
        self.assertIn("eslint.config.js", gate["options"][0]["consequence"])
        engine.gates.answer(gate["checkpoint_id"], "unlock", "human")
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")
        rulings = json.loads((self.project / "runs" / "_config-unlock.json").read_text())["paths"]
        self.assertEqual(rulings[0]["path"], "eslint.config.js")
        self.assertIn(f"Ruled by the human at {gate['checkpoint_id']}", rulings[0]["reason"])

    def test_an_unlock_entry_without_a_reason_is_refused(self):
        engine = self.run_until_blocked({**self.REQUEST, "unlock_paths": [{"path": "tsconfig.json"}]})
        self.tick_until(engine, lambda: len(engine.units.state("U-0001")["sessions"]) > 1)
        self.assertEqual(engine.gates.all(), [])
        self.assertIn("unlock_paths entry needs a path and a reason", self.provider.spawned[-1].brief)

    def test_an_option_written_as_a_label_opens_the_gate(self):
        """The first real request a session wrote used {id, label}, and the question was lost."""
        request = {**self.REQUEST, "options": [{"id": "unlock", "label": "Record the ruling", "consequence": "It edits."},
                                               {"id": "defer", "label": "Defer", "consequence": "It waits."}]}
        engine = self.run_until_blocked(request)
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "blocked")
        gate = engine.gates.open_gates()[0]["content"]
        self.assertEqual([o["option"] for o in gate["options"]], ["Record the ruling", "Defer"])

    @unittest.skipUnless(HAVE_JSONSCHEMA, "jsonschema not installed in this interpreter")
    def test_the_gate_it_opens_validates(self):
        engine = self.run_until_blocked()
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "blocked")
        self.assertEqual(schema_errors("hil-checkpoint-v2", engine.gates.all()[0]), [])

    def test_the_brief_names_the_gating_commands_the_harness_will_run(self):
        engine = self.engine([batch(unit("a", gating_commands=(
            {"name": "unit", "command": "npm test", "kind": "test"},)))])
        engine.tick()
        spec = engine._spec("U-0001")
        self.assertEqual(spec["gating_commands"], [{"name": "unit", "command": "npm test", "kind": "test"}])
        brief = self.provider.spawned[0].brief
        self.assertIn("The harness runs these itself at your branch head", brief)
        self.assertIn("- unit (test): npm test", brief)

    def test_the_project_checks_follow_the_plan_on_every_code_unit(self):
        """Lint was never in a plan's gating commands, so a lint error reached main. The
        project's checks run on every unit whatever the plan named, once each."""
        engine = self.engine([batch(unit("a", gating_commands=(
            {"name": "unit", "command": "npm test", "kind": "test"},
            {"name": "typecheck", "command": "npm run typecheck", "kind": "check"})))])
        engine.settings = lambda: {"ci_signal": "receipts", "project_checks": ["npm run check", "npm run typecheck"]}
        engine.tick()
        self.assertEqual([g["name"] for g in engine._gating("U-0001")], ["unit", "typecheck", "project-check-1"])
        self.assertIn("- project-check-1 (check): npm run check", self.provider.spawned[0].brief)
        self.assertEqual(engine._spec("U-0001")["gating_commands"][-1]["command"], "npm run typecheck",
                         "the plan's spec is unchanged")

    def test_a_session_learns_where_the_run_store_is(self):
        engine = self.engine([batch(unit("a"))])
        engine.tick()
        env = self.provider.spawned[0].env
        self.assertEqual(env["SPRINGER_PROJECT_DIR"], str(self.project))
        self.assertEqual(env["SPRINGER_RUN_ID"], "demo")
        self.assertEqual(env["SPRINGER_SESSION_DIR"], str(engine.sessions("U-0001").dir("S-0001")))


class GatingOffTheTickTest(EngineCase):
    """The unit's gating commands run on a thread. The tick holds the daemon lock, and
    the reference run's product check ran Lighthouse five times, which takes minutes."""

    def setUp(self):
        super().setUp()
        import subprocess
        from helpers import REPO
        self.provider.mechanical = True
        scripts = self.project / ".claude/skills/spgr-run-harness/scripts"
        scripts.mkdir(parents=True)
        for name in ("receipt.py", "classify-failure.py"):
            (scripts / name).write_text((REPO / "runtime/skills/spgr-run-harness/scripts" / name).read_text())
        env = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(self.project), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.project), *env, "commit", "-qm", "scripts"], check=True)
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(result=pr_result(1, touched=("src/a.ts",)))]

    def gated(self, command, kind="test"):
        return self.engine([batch(unit("a", gating_commands=({"name": "unit", "command": command, "kind": kind},)))])

    def wait_out(self, engine, seconds=30):
        deadline = time.monotonic() + seconds
        while self.states(engine)["U-0001"] == "checking" and time.monotonic() < deadline:
            engine.tick()
            time.sleep(0.1)

    def test_a_slow_command_runs_off_the_tick_and_its_verdict_lands_on_a_later_tick(self):
        engine = self.gated("python3 -c \"import time; time.sleep(2); print('Ran 2 tests')\"")
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "checking")
        started = time.monotonic()
        engine.tick()
        engine.tick()
        self.assertLess(time.monotonic() - started, 1.5, "a tick never waits on a gating command")
        self.assertEqual(self.states(engine)["U-0001"], "checking")
        self.assertTrue(engine.gating_runs.running(("U-0001", "S-0001")))
        self.wait_out(engine)
        self.assertEqual(self.states(engine)["U-0001"], "gated")
        receipt = engine.sessions("U-0001").dir("S-0001") / "check" / "receipts" / "unit.json"
        self.assertEqual(json.loads(receipt.read_text())["tests_ran"], 2)

    def test_gating_runs_share_one_machine_wide_slot(self):
        """One unit's suite drove the laptop's load to 20 to 40, and two at once timed out
        tests that pass alone."""
        from springer_harness.check import gating
        release = threading.Event()
        first, second = gating.GatingRuns(), gating.GatingRuns()
        first._run = second._run = lambda *args: release.wait(10)
        session = self.root / "s"
        self.assertIsNone(first.poll("a", [], session, self.project))
        self.assertIsNone(second.poll("b", [], session, self.project))
        self.assertTrue(first.running("a"))
        self.assertFalse(second.running("b"), "the second run waits for the slot")
        release.set()
        first._threads["a"].join(5)
        self.assertIsNone(second.poll("b", [], session, self.project))
        self.assertTrue(second.running("b") or not second._threads["b"].is_alive())
        second._threads["b"].join(5)

    def test_a_restart_mid_check_runs_it_again_and_a_partial_receipt_is_not_evidence(self):
        counter = self.root / "ran.txt"
        engine = self.gated(f"python3 -c \"open(r'{counter}', 'a').write('x'); raise SystemExit(4)\"", kind="check")
        engine.gating_runs._run = lambda *args: None  # the daemon dies before the run writes anything
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "checking")
        session = engine.sessions("U-0001").dir("S-0001")
        (session / "check" / "receipts").mkdir(parents=True)
        (session / "check" / "receipts" / "unit.json").write_text(json.dumps({"name": "unit", "result": "pass"}))
        restarted = self.engine([])  # a new daemon: no thread knows the run, no verdict is on disk
        restarted._baseline = lambda unit_id: None  # the command fails anywhere, and this is about the restart
        self.wait_out(restarted)
        self.assertEqual(counter.read_text(), "x", "the restarted daemon ran the command once")
        history = [h["reason"] for h in restarted.units.state("U-0001")["history"] if h["state"] == "retry"]
        self.assertIn("failed with exit 4", history[0], "the half-written pass receipt was not taken")

    def test_a_check_that_fails_on_main_too_waits_for_a_person_not_a_retry(self):
        """Run 8 of the reference instance retried eight sessions on a failure main had."""
        counter = self.root / "ran.txt"
        engine = self.gated(f"python3 -c \"open(r'{counter}', 'a').write('x'); raise SystemExit(4)\"", kind="check")
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "checking")
        self.wait_out(engine)
        self.assertEqual(self.states(engine)["U-0001"], "gated")
        self.assertEqual(counter.read_text(), "xx", "once at the head, once on the base")
        risk = json.loads((engine.units.unit_dir("U-0001") / "risk.json").read_text())
        self.assertEqual(risk["level"], "L2")
        self.assertIn("fails on the base too", risk["findings"][-1]["detail"])
        self.assertEqual([p.name for p in engine.worktrees.root.iterdir() if p.name.startswith("_base-")], [],
                         "the scratch tree is gone")
        command = engine._spec("U-0001")["gating_commands"][0]
        self.assertIsNotNone(engine._baseline("U-0001")(command))
        self.assertEqual(counter.read_text(), "xx", "the base's verdict is kept, so it runs once per base commit")

    def test_a_product_gating_command_counts_as_a_product_check(self):
        """The reference run's product checks ran as gating commands, and the outcome
        figure counted none of them, because only product-check.py wrote the line."""
        engine = self.gated("python3 -c \"print('page ok')\"", kind="product")
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "checking")
        self.wait_out(engine)
        engine.tick()
        lines = [e.line for e in engine.ledger.read() if e.line.get("event") == "product_check"]
        self.assertEqual([(l["unit_id"], l["check_id"], l["result"], l["source"]) for l in lines],
                         [("U-0001", "unit", "pass", "gating")], "one line, however many ticks read the verdict")

    def test_a_unit_that_lands_nothing_skips_the_project_checks(self):
        """An audit stacked on an open change ran the project's lint and typecheck on its
        parent's code. It lands no commits, so only the plan's own commands apply."""
        engine = self.gated("python3 -c \"print('Ran 1 test')\"")
        engine.settings = lambda: {"ci_signal": "receipts", "project_checks": ["npm run check"]}
        engine.tick()
        audit = type("Said", (), {"outcome": "review"})()
        engine.worktrees.own_commits = lambda unit_id, base: 0
        self.assertEqual([g["name"] for g in engine._gating("U-0001", audit)], ["unit"])
        engine.worktrees.own_commits = lambda unit_id, base: 2
        self.assertEqual([g["name"] for g in engine._gating("U-0001", audit)], ["unit", "project-check-1"])
        pr = type("Said", (), {"outcome": "pr"})()
        engine.worktrees.own_commits = lambda unit_id, base: 0
        self.assertEqual([g["name"] for g in engine._gating("U-0001", pr)], ["unit", "project-check-1"])


class FailureTest(EngineCase):
    def test_defect_spends_retries_goes_one_tier_up_then_blocks_with_a_gate(self):
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(result=fail_result("defect"))]
        engine = self.engine([batch(unit("a"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "blocked")
        self.assertEqual([r.model_tier for r in self.provider.spawned], ["sonnet", "sonnet", "opus"])
        self.assertEqual(engine.units.state("U-0001")["retries_spent"], 3)
        self.assertTrue(is_terminal(engine.units.state("U-0001")))
        gate = engine.gates.open_gates()[0]["content"]
        self.assertEqual((gate["level"], gate["holds"]), ("L3", ["U-0001"]))
        self.assertTrue(list((engine.run_dir / "artifacts").glob("E-*.json")))

    def test_answering_retry_on_a_blocked_unit_runs_it_again(self):
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(result=fail_result("blocked")), Attempt()]
        engine = self.engine([batch(unit("a"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "blocked")
        engine.gates.answer(engine.gates.open_gates()[0]["content"]["checkpoint_id"], "retry", "human")
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")

    def test_a_human_retry_is_a_fresh_budget_and_the_next_session_reads_why(self):
        """A retry answered at the gate of an exhausted unit once left the budget spent,
        so the first defect after it blocked again, and the human's notes were dropped."""
        self.provider.script["spgr-agent-backend-developer"] = [
            Attempt(result=fail_result("defect", "no passing test receipt"))] * 4 + [Attempt()]
        engine = self.engine([batch(unit("a"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "blocked")
        gate = engine.gates.open_gates()[0]["content"]
        engine.gates.answer(gate["checkpoint_id"], "retry", "human", free_text="Add a test runner")
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")
        self.assertEqual(len(engine.units.state("U-0001")["sessions"]), 5)
        brief = self.provider.spawned[3].brief
        self.assertIn("Add a test runner", brief)
        self.assertIn("no passing test receipt", brief)

    def test_a_retry_reads_why_check_sent_the_last_session_back(self):
        self.provider.script["spgr-agent-backend-developer"] = [
            Attempt(result=fail_result("defect", "receipt parity: unknown-count")), Attempt()]
        engine = self.engine([batch(unit("a"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertNotIn("unknown-count", self.provider.spawned[0].brief)
        self.assertIn("Check sent the last session back: receipt parity: unknown-count", self.provider.spawned[1].brief)

    def test_transient_and_environment_spend_no_retry(self):
        for cause in ("transient", "environment", "context"):
            with self.subTest(cause):
                provider = MockProvider({"spgr-agent-backend-developer": [Attempt(result=fail_result(cause)), Attempt()]})
                shutil.rmtree(self.project / "runs", ignore_errors=True)
                engine = self.engine([batch(unit(cause))], provider=provider)
                self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
                self.assertEqual(engine.units.state("U-0001")["retries_spent"], 0)
                self.assertEqual(len(engine.units.state("U-0001")["sessions"]), 2)

    def test_a_cause_that_does_not_go_away_asks_a_person_on_the_third_time(self):
        """A redispatch spends no retry, so without a bound an environment problem loops
        for as long as the window allows. The first real run did this 26 times."""
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(result=fail_result("environment", "no venv"))]
        engine = self.engine([batch(unit("a"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "blocked")
        self.assertEqual(len(engine.units.state("U-0001")["sessions"]), 3)
        gate = engine.gates.open_gates()[0]["content"]
        self.assertIn("3 environment failures in a row", gate["decision_prompt"])
        engine.gates.answer(gate["checkpoint_id"], "retry", "human")
        self.tick_until(engine, lambda: len(engine.units.state("U-0001")["sessions"]) == 4)

    def test_a_builder_that_stops_to_ask_is_told_to_take_the_default(self):
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(result=fail_result("question")), Attempt()]
        engine = self.engine([batch(unit("a"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(engine.units.state("U-0001")["retries_spent"], 0)
        self.assertIn("Do not stop to ask", self.provider.spawned[1].brief)

    def test_a_session_with_no_result_file_is_a_defect(self):
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(result=None), Attempt()]
        engine = self.engine([batch(unit("a"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(engine.units.state("U-0001")["retries_spent"], 1)


class SchedulingTest(EngineCase):
    def test_overlap_is_by_path_containment(self):
        self.assertTrue(overlaps(["packages/api/"], ["packages/api/orders.ts"]))
        self.assertTrue(overlaps(["a.ts"], ["a.ts"]))
        self.assertFalse(overlaps(["packages/api/"], ["packages/apiary/"]))
        self.assertFalse(overlaps([], ["anything"]))

    def test_overlapping_cycles_run_together_and_a_path_conflict_waits(self):
        self.provider.script["slow"] = [Attempt(ticks=4)]
        engine = self.engine([
            batch(unit("a", agent="slow", declared_paths=("packages/api/",))),
            batch(unit("b", declared_paths=("packages/ui/",)), barrier=False, phase="second"),
            batch(unit("c", declared_paths=("packages/api/orders.ts",)), barrier=False, phase="third"),
        ], maximum=3)
        engine.tick()
        engine.tick()
        engine.tick()
        states = self.states(engine)
        self.assertEqual(len(engine.cycles.ids()), 3, "cycles overlap while the first is in flight")
        self.assertEqual(states["U-0003"], "planned", "c waits on a path a is writing")
        self.assertNotEqual(states["U-0001"], "done")
        self.tick_until(engine, lambda: self.states(engine)["U-0003"] == "done")

    def test_concurrency_stays_within_the_limit(self):
        self.provider.default = Attempt(ticks=3)
        engine = self.engine([batch(*[unit(f"k{i}", declared_paths=(f"p{i}/",)) for i in range(5)])], maximum=2)
        seen = 0
        for _ in range(30):
            engine.tick()
            seen = max(seen, len(engine.units.by_state("running")))
        self.assertEqual(seen, 2)
        self.assertTrue(all(s == "done" for s in self.states(engine).values()))

    def test_a_dependency_waits_and_a_cancelled_one_blocks(self):
        self.provider.default = Attempt(ticks=2)
        engine = self.engine([batch(unit("a"), unit("b", depends_on=("a",)))])
        engine.tick()
        engine.tick()
        self.assertEqual(self.states(engine)["U-0002"], "planned")
        engine.cancel_unit("U-0001", "human")
        engine.tick()
        self.assertEqual(self.states(engine)["U-0002"], "blocked")

    def test_pause_stops_dispatch_while_in_flight_work_finishes(self):
        self.provider.default = Attempt(ticks=2)
        engine = self.engine([batch(unit("a", declared_paths=("a/",)), unit("b", declared_paths=("b/",)),
                                    unit("c", declared_paths=("c/",)))])
        engine.tick()
        engine.ledger.append("operation_applied", op_id="1", type="run.pause", actor="tui", args={"reason": "t"})
        for _ in range(6):
            engine.tick()
        states = self.states(engine)
        self.assertEqual((states["U-0001"], states["U-0002"]), ("done", "done"))
        self.assertIn(states["U-0003"], ("planned", "ready"))
        self.assertEqual(len(self.provider.spawned), 2)
        engine.ledger.append("operation_applied", op_id="2", type="run.resume", actor="tui", args={})
        self.tick_until(engine, lambda: self.states(engine)["U-0003"] == "done")

    def test_an_agent_s_declared_model_is_the_tier_and_unrelated_send_backs_do_not_raise_it(self):
        """Plans put build units on opus though the builders declare sonnet, and a unit
        sent back for a review change and then a conflict stepped up to opus."""
        agents = self.project / ".claude" / "agents"
        agents.mkdir(parents=True, exist_ok=True)
        (agents / "spgr-agent-backend-developer.md").write_text("---\nname: b\nmodel: sonnet\n---\nbody\n")
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(ticks=100)]
        engine = self.engine([batch(unit("a", model_tier="opus"))])
        engine.tick()
        state = engine.units.state("U-0001")
        self.assertEqual(self.provider.spawned[-1].model_tier, "sonnet")
        self.assertEqual(engine._tier("U-0001", state), "sonnet")
        sent_back = lambda *reasons: {**state, "retries_spent": len(reasons),
                                      "history": [{"state": "retry", "reason": r} for r in reasons]}
        mixed = sent_back("defect: the code review requested changes", "defect: PR 12 conflicts with main")
        self.assertEqual(engine._tier("U-0001", mixed), "sonnet")
        same = sent_back("defect: CI failed on PR 12", "defect: CI failed on PR 13")
        self.assertEqual(engine._tier("U-0001", same), "opus")

    def test_redispatch_raises_the_tier_a_human_asked_for(self):
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(ticks=100), Attempt()]
        engine = self.engine([batch(unit("a"))])
        engine.tick()
        engine.ledger.append("operation_applied", op_id="1", type="unit.redispatch", actor="tui",
                             args={"unit_id": "U-0001", "model_tier": "opus"})
        engine.redispatch_unit("U-0001")
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")
        self.assertEqual(self.provider.spawned[-1].model_tier, "opus")
        self.assertEqual(engine.units.state("U-0001")["retries_spent"], 0)

    def test_a_unit_runs_on_its_agent_s_declared_model_whatever_the_plan_named(self):
        """A plan ran the Auth sign-off on sonnet, though the agent declares opus, and
        put builders that declare sonnet on opus."""
        agents = self.project / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "spgr-agent-auth.md").write_text("---\nname: spgr-agent-auth\nmodel: opus\n---\nbody\n")
        (agents / "spgr-agent-qa-tester.md").write_text("---\nname: spgr-agent-qa-tester\nmodel: haiku\n---\n")
        engine = self.engine([batch(unit("a", agent="spgr-agent-auth", model_tier="sonnet"),
                                    unit("b", agent="spgr-agent-qa-tester", model_tier="sonnet"))])
        self.tick_until(engine, lambda: len(self.provider.spawned) >= 2)
        tiers = {r.agent: r.model_tier for r in self.provider.spawned}
        self.assertEqual(tiers, {"spgr-agent-auth": "opus", "spgr-agent-qa-tester": "haiku"})


def brief_with_autonomy(project, autonomy):
    """A low-risk PR merges alone only under autopilot, so a test of that path says so."""
    from springer_harness.state.brief import BriefStore, render
    store = BriefStore(project)
    store.create("app")
    front, sections = store.load()
    store.path.write_text(render({**front, "autonomy": autonomy}, sections))


class SpawnFailureTest(EngineCase):
    def test_a_unit_whose_session_never_started_goes_again(self):
        """A build run wedged on every tick: the provider's binary was replaced during a
        spawn, the unit stayed running with no session, and reconcile read its last one."""
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.provider.script["routine"] = [Attempt(result=pr_result(1, touched=("packages/ui/button.tsx",)))]
        spawn, calls = engine._spawn, []

        def flaky(unit_id, state):
            calls.append(unit_id)
            if len(calls) == 1:
                raise FileNotFoundError("claude")
            return spawn(unit_id, state)
        engine._spawn = flaky
        with self.assertRaises(FileNotFoundError):
            for _ in range(5):
                engine.tick()
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") in ("gated", "done"))
        self.assertEqual(len(calls), 2)


class MergePolicyTest(EngineCase):
    def setUp(self):
        super().setUp()
        brief_with_autonomy(self.project, "autopilot")
        self.provider.script.update({
            "routine": [Attempt(result=pr_result(1, touched=("packages/ui/button.tsx",)))],
            "notable": [Attempt(result=pr_result(2, touched=("packages/ui/x.tsx",), raised_level="L1"))],
            "risky": [Attempt(result=pr_result(3, touched=("packages/auth/session.ts",),
                                               findings=[{"vertical": "spgr-agent-auth", "rule": "R1", "detail": "d"}]))],
            "stacked": [Attempt(result=pr_result(4, branch="unit/U-0002", base="unit/U-0001", touched=("x/y.ts",)))],
        })

    def test_risk_rules_raise_and_never_lower(self):
        self.assertEqual(level_for(["src/ok.ts"], "L0"), "L0")
        self.assertEqual(level_for(["src/auth/x.ts"], "L0"), "L2")
        self.assertEqual(level_for(["src/ok.ts"], "L1", "L2"), "L2")
        self.assertEqual(level_for(["pnpm-lock.yaml"], "L1"), "L2")

    def test_a_project_s_own_rules_exempt_and_add_paths(self):
        """A product whose domain has roles gated 23 ordinary merges on the word, and a
        rule change a person gave on a gate never reached the engine's scoring."""
        self.assertEqual(level_for(["packages/web/src/features/roles/RoleList.tsx"], "L1"), "L1")
        self.assertEqual(level_for(["web/login/LoginForm.tsx"], "L1"), "L2")
        self.assertEqual(level_for(["web/login/LoginForm.tsx"], "L1", rules={"low": ["^web/login/"]}), "L1")
        self.assertEqual(level_for(["src/scorer/prompt.ts"], "L1", rules={"high": {"scoring": ["(^|/)scorer/"]}}), "L2")
        self.assertEqual(level_for(["src/roles/grant.ts"], "L0", rules={"high": {"auth": ["(^|/)roles?/"]}}), "L2")

    def test_a_rule_in_the_project_s_file_lets_the_next_pull_request_merge_alone(self):
        (self.project / "runs").mkdir(exist_ok=True)
        (self.project / "runs" / "_risk.json").write_text(json.dumps({"low": ["^packages/auth/"]}))
        engine = self.engine([batch(unit("a", agent="risky"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(self.host.merged, [3])

    def test_a_plan_l2_stands_only_with_a_gate_list_reason(self):
        self.assertEqual(level_for(["src/ok.ts"], "L2"), "L1")
        self.assertEqual(level_for(["src/ok.ts"], "L2", reason="because"), "L1")
        self.assertEqual(level_for(["src/ok.ts"], "L2", reason="vendor"), "L2")
        self.assertEqual(level_for(["src/auth/x.ts"], "L2"), "L2")
        self.assertEqual(level_for(["src/ok.ts"], "L3"), "L3")

    def test_a_blanket_l2_unit_merges_alone_under_autopilot(self):
        engine = self.engine([batch(unit("a", agent="routine", risk_baseline="L2"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(self.host.merged, [1])

    def test_an_l2_unit_with_a_reason_waits_on_a_person_and_says_why(self):
        engine = self.engine([batch(unit("a", agent="routine", risk_baseline="L2", risk_reason="vendor"))])
        self.tick_until(engine, lambda: any(g["content"]["checkpoint_type"] == "pr-merge" for g in engine.gates.all()))
        self.assertEqual(self.host.merged, [])
        risk = json.loads((engine.units.unit_dir("U-0001") / "risk.json").read_text())
        self.assertEqual((risk["level"], risk["triggers"]), ("L2", ["plan:vendor"]))

    def test_a_retry_s_fix_is_pushed_to_the_pull_request_the_session_opened(self):
        """A build run sat for a day on approved merges: the fix was committed on the unit
        branch and never pushed, so the PR kept its failed CI run."""
        pushed = []
        self.host.push = lambda project, branch: pushed.append(branch)
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(len(pushed), 1)
        self.assertTrue(pushed[0].endswith("U-0001"), pushed)

    def test_l0_merges_alone_and_writes_no_gate(self):
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(self.host.merged, [1])
        self.assertEqual(engine.gates.all(), [])

    def test_a_merge_closes_its_story_with_no_one_reading_the_board(self):
        """A polish run driven only from Slack merged its task, and the task stayed open,
        because only the board's read closed stories."""
        from springer_harness.state.backlog import BacklogStore
        store = BacklogStore(self.project)
        task = store.add_issue("demo", "the light palette reads as beige")
        engine = self.engine([batch(unit("a", agent="routine", story_ids=(task,)))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        closed = store.story(store.load(), task)["closed"]
        self.assertEqual((closed["source"], closed["unit_ids"], closed["pr"]), ("unit", ["U-0001"], 1))
        self.assertRegex(closed["at"], r"^\d{4}-\d\d-\d\dT", "a time, not a ledger cursor")

    def test_a_story_unit_s_brief_quotes_its_acceptance_criteria(self):
        """The reference run's unit for a story built it without two checks its criteria named,
        because the brief only pointed at an artifact the unit could not read."""
        artifacts = self.project / "runs" / "earlier-run" / "artifacts"
        artifacts.mkdir(parents=True)
        (artifacts / "acceptance-criteria-demo.json").write_text(json.dumps({"content": {"criteria": [
            {"ac_id": "AC-1", "story_ref": "STORY-1", "then": "an open row looks open.",
             "check": "python3 verification/check.py (LC-OPEN-STATE)"},
            {"ac_id": "AC-2", "story_ref": "STORY-2", "then": "someone else's story."}]}}))
        engine = self.engine([batch(unit("a", story_ids=("STORY-1",)))])
        self.tick_until(engine, lambda: self.provider.spawned)
        brief = self.provider.spawned[0].brief
        self.assertIn("AC-1: an open row looks open. Check: python3 verification/check.py (LC-OPEN-STATE)", brief)
        self.assertNotIn("AC-2", brief)

    def test_a_pr_reported_without_a_number_is_opened_by_the_host(self):
        """A docs unit on a GitHub project returned outcome pr with only a branch, never
        having pushed or opened it, and every later tick failed on KeyError 'number'."""
        opened = []

        def open_change(project, branch, base, title=""):
            opened.append((branch, base))
            return 7
        self.host.open = open_change
        self.provider.script["unopened"] = [Attempt(result=pr_result(None, branch="unit/U-0001",
                                                                     touched=("docs/x.md",)))]
        engine = self.engine([batch(unit("a", agent="unopened"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(engine.units.state("U-0001")["pr"]["number"], 7)
        self.assertEqual(self.host.merged, [7])
        self.assertEqual(opened[0][0], "unit/U-0001")
        self.assertEqual(self.events(engine, "tick_failed"), [])

    def test_a_unit_gated_without_a_pr_number_is_repaired_once_the_host_can_open(self):
        """The unit stuck under the host that could not open stays gated without failing
        the tick, and is opened and merged on the first tick after the host can."""
        self.provider.script["unopened"] = [Attempt(result=pr_result(None, branch="unit/U-0001",
                                                                     touched=("docs/x.md",)))]
        engine = self.engine([batch(unit("a", agent="unopened"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "gated")
        for _ in range(3):
            engine.tick()
        self.assertEqual((self.states(engine)["U-0001"], self.events(engine, "tick_failed")), ("gated", []))
        engine.recover()  # a daemon restart crash-looped on the missing number
        self.host.open = lambda project, branch, base, title="": 9
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(self.host.merged, [9])
        self.assertEqual([e["pr"] for e in self.events(engine, "pr_opened")], [9])

    def actions_engine(self):
        engine = self.engine([batch(unit("a", agent="routine"))])
        engine.settings = lambda: {"ci_signal": "self-hosted-actions"}
        return engine

    def test_with_actions_as_the_ci_signal_the_merge_waits_for_green_checks(self):
        self.host.check_states = {1: ("pending", "checks still running")}
        engine = self.actions_engine()
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "gated")
        for _ in range(3):
            engine.tick()
        self.assertEqual((self.states(engine)["U-0001"], self.host.merged), ("gated", []))
        self.host.check_states = {1: ("pass", "2 check(s) green")}
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")
        self.assertEqual(self.host.merged, [1])

    def test_a_paused_run_holds_a_merge_until_it_resumes(self):
        """A restart cleared a wedged tick, and the paused run merged two PRs approved
        before the pause, onto a main the person had paused it to protect."""
        self.host.check_states = {1: ("pending", "checks still running")}
        engine = self.actions_engine()
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "gated")
        engine.ledger.append("operation_applied", op_id="1", type="run.pause", actor="tui", args={"reason": "t"})
        self.host.check_states = {1: ("pass", "2 check(s) green")}
        for _ in range(3):
            engine.tick()
        self.assertEqual((self.states(engine)["U-0001"], self.host.merged), ("gated", []))
        engine.ledger.append("operation_applied", op_id="2", type="run.resume", actor="tui", args={})
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")
        self.assertEqual(self.host.merged, [1])

    def test_a_failed_check_sends_the_unit_back_as_a_defect(self):
        self.host.check_states = {1: ("fail", "failed: conformance")}
        engine = self.actions_engine()
        self.tick_until(engine, lambda: "U-0001" in engine.units.ids() and engine.units.state("U-0001")["retries_spent"] == 1)
        self.assertEqual(self.host.merged, [])
        notes = (engine.units.unit_dir("U-0001") / "redispatch-notes.txt").read_text()
        self.assertIn("CI failed on PR 1: failed: conformance", notes)

    def lane(self, engine, lane):
        brief = engine.run_dir / "run-brief.json"
        doc = read_json(brief) or {"content": {}}
        doc.setdefault("content", {})["lane"] = lane
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text(json.dumps(doc))

    def test_a_build_lane_left_out_of_hosted_ci_lanes_merges_on_local_checks(self):
        """Hosted CI minutes ran out on build runs. A build run proves its changes with
        the project's checks on this machine and never waits on Actions."""
        self.host.check_states = {1: ("pending", "checks still running")}
        labels = []
        self.host.label = lambda project, number, name: labels.append((number, name))
        engine = self.engine([batch(unit("a", agent="routine"))])
        engine.settings = lambda: {"ci_signal": "both", "hosted_ci_lanes": ["polish"]}
        self.lane(engine, "build")
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual((self.host.merged, labels), ([1], []))

    def test_a_polish_lane_in_hosted_ci_lanes_labels_its_pr_and_waits_for_ci(self):
        self.host.check_states = {1: ("pending", "checks still running")}
        labels = []
        self.host.label = lambda project, number, name: labels.append((number, name))
        engine = self.engine([batch(unit("a", agent="routine"))])
        engine.settings = lambda: {"ci_signal": "both", "hosted_ci_lanes": ["polish"]}
        self.lane(engine, "polish")
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "gated")
        for _ in range(3):
            engine.tick()
        self.assertEqual((self.states(engine)["U-0001"], labels), ("gated", [(1, "springer:hosted-ci")]))
        self.host.check_states = {1: ("pass", "2 check(s) green")}
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")
        self.assertEqual(labels, [(1, "springer:hosted-ci")], "labelled once")

    def test_a_runner_out_of_memory_reruns_ci_once_without_a_session(self):
        """17 of 20 CI failures in one run were ESLint out of heap on the runner, and each
        sent the unit back to its builder and a fresh review."""
        self.host.check_states = {1: ("fail", "failed: build")}
        self.host.failure_log = lambda project, number: "Lint\nFATAL ERROR: Reached heap limit Allocation failed"
        reruns = []
        self.host.rerun = lambda project, number: reruns.append(number) or ["45208311058"]
        engine = self.actions_engine()
        self.tick_until(engine, lambda: reruns)
        engine.tick()
        self.assertEqual(engine.units.state("U-0001")["retries_spent"], 0, "a stale failure right after the rerun waits")
        self.clock.advance(200)
        engine.tick()
        self.assertEqual(reruns, [1], "one rerun per head")
        self.assertEqual(engine.units.state("U-0001")["retries_spent"], 1, "the second failure goes to the builder")
        notes = (engine.units.unit_dir("U-0001") / "redispatch-notes.txt").read_text()
        self.assertIn("Reached heap limit", notes)
        self.assertEqual([e["pr"] for e in self.events(engine, "ci_rerun")], [1])

    def test_a_real_ci_failure_sends_the_log_tail_to_the_builder_and_no_rerun(self):
        self.host.check_states = {1: ("fail", "failed: build")}
        self.host.failure_log = lambda project, number: "src/a.ts\n  3:1  error  'x' is never used"
        reruns = []
        self.host.rerun = lambda project, number: reruns.append(number)
        engine = self.actions_engine()
        self.tick_until(engine, lambda: "U-0001" in engine.units.ids() and engine.units.state("U-0001")["retries_spent"] == 1)
        self.assertEqual(reruns, [])
        notes = (engine.units.unit_dir("U-0001") / "redispatch-notes.txt").read_text()
        self.assertIn("'x' is never used", notes)

    def events(self, engine, name):
        return [e.line for e in engine.ledger.read() if e.line.get("event") == name]

    def test_a_pr_that_conflicts_with_main_goes_back_to_its_builder(self):
        self.host.merge_errors = {1: "gh pr merge failed: Pull request is not mergeable"}
        self.host.mergeable_states = {1: "conflicting"}
        self.provider.script["routine"].append(Attempt(result=pr_result(1, touched=("packages/ui/button.tsx",))))
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.tick_until(engine, lambda: len(self.provider.spawned) == 2)
        self.assertEqual(engine.units.state("U-0001")["retries_spent"], 1)
        self.assertIn("PR 1 conflicts with main", self.provider.spawned[-1].brief)
        self.assertEqual(self.events(engine, "merge_failed")[0]["pr"], 1)
        self.assertEqual(self.host.merged, [])

    def test_a_conflicting_pr_whose_checks_never_run_goes_back_to_its_builder(self):
        """An approved PR waited without end: it conflicted with main, the host ran no
        checks on it, and the merge only ever read the checks."""
        self.host.check_states = {1: ("pending", "no checks have reported yet")}
        self.host.mergeable_states = {1: "conflicting"}
        self.provider.script["routine"].append(Attempt(result=pr_result(1, touched=("packages/ui/button.tsx",))))
        engine = self.actions_engine()
        self.tick_until(engine, lambda: len(self.provider.spawned) == 2)
        self.assertIn("PR 1 conflicts with main", self.provider.spawned[-1].brief)
        self.assertEqual(self.host.merged, [])

    def test_a_pr_with_no_ci_run_is_reopened_once_then_goes_to_a_person(self):
        """PR 220 and PR 247 waited hours on a head GitHub started no CI run for, until a
        person closed and reopened them."""
        self.host.check_states = {1: ("pending", "no checks have reported yet")}
        engine = self.actions_engine()
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "gated")
        for _ in range(3):
            engine.tick()
        self.assertEqual(getattr(self.host, "reopened", []), [], "a fresh head gets time for its CI to start")
        self.clock.advance(901)
        engine.tick()
        self.assertEqual(self.host.reopened, [1])
        self.assertEqual(len(self.events(engine, "ci_retriggered")), 1)
        engine.tick()
        self.assertEqual(self.host.reopened, [1], "reopened once per head")
        self.clock.advance(901)
        engine.tick()
        self.assertEqual(self.states(engine)["U-0001"], "blocked")
        self.assertIn("no CI run", engine.gates.open_gates()[-1]["content"]["decision_prompt"])

    def test_a_pr_whose_ci_starts_after_a_reopen_merges(self):
        self.host.check_states = {1: ("pending", "no checks have reported yet")}
        engine = self.actions_engine()
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "gated")
        engine.tick()
        self.clock.advance(901)
        engine.tick()
        self.assertEqual(self.host.reopened, [1])
        self.host.check_states = {1: ("pass", "3 check(s) green")}
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")

    def test_a_merge_refused_for_another_reason_blocks_for_a_person(self):
        self.host.merge_errors = {1: "gh pr merge failed: branch protection"}
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "blocked")
        gate = engine.gates.open_gates()[0]["content"]
        self.assertIn("branch protection", gate["decision_prompt"])
        engine.tick()
        self.assertEqual(len(self.events(engine, "merge_failed")), 1, "a refused merge is not retried every tick")

    def test_a_merge_waits_while_the_host_has_not_computed_mergeability(self):
        self.host.merge_errors = {1: "gh pr merge failed: not mergeable yet"}
        self.host.mergeable_states = {1: "unknown"}
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "gated")
        for _ in range(3):
            engine.tick()
        self.assertEqual((self.states(engine)["U-0001"], self.events(engine, "merge_failed")), ("gated", []))
        del self.host.merge_errors[1]
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")

    def test_on_the_local_host_the_harness_opens_the_change(self):
        opened = []
        self.host.name, self.host.noun = "local", "change"
        self.host.open = lambda project, branch, base, title="": opened.append((branch, base)) or 7
        self.provider.script["risky"][0] = Attempt(result=pr_result(None, touched=("packages/auth/session.ts",)))
        engine = self.engine([batch(unit("a", agent="risky"))])
        self.tick_until(engine, lambda: engine.gates.open_gates())
        self.assertEqual(opened, [("unit/U-0001", "main")])
        self.assertEqual(engine.units.state("U-0001")["pr"]["number"], 7)
        self.assertEqual(engine.gates.open_gates()[0]["content"]["decision_prompt"], "Merge change 7 for U-0001?")
        self.assertEqual(self.provider.spawned[0].env["SPRINGER_SOURCE_HOST"], "local")

    def test_under_standard_a_low_risk_pr_waits_for_a_person(self):
        """The harness once merged L0 and L1 alone whatever the autonomy, so a standard
        run whose brief said every merge waits for the human merged without asking."""
        for autonomy in ("standard", "supervised"):
            with self.subTest(autonomy):
                shutil.rmtree(self.project / "runs", ignore_errors=True)
                brief_with_autonomy(self.project, autonomy)
                engine = self.engine([batch(unit("a", agent="notable"))])
                self.tick_until(engine, lambda: engine.gates.open_gates())
                gate = engine.gates.open_gates()[0]["content"]
                self.assertEqual((gate["checkpoint_type"], gate["digest"]), ("pr-merge", False))
                self.assertEqual(self.host.merged, [])
                engine.gates.answer(gate["checkpoint_id"], "approve", "human")
                self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")
                self.host.merged.clear()

    def test_l1_merges_alone_and_leaves_a_digest_entry_that_holds_nothing(self):
        engine = self.engine([batch(unit("a", agent="notable"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        gate = engine.gates.all()[0]["content"]
        self.assertEqual((gate["digest"], gate["holds"], gate["pipeline_status"]), (True, [], "resumed"))
        self.assertEqual(engine.project()["content"]["open_gates"], [])

    def test_l2_holds_the_merge_and_the_dependent_runs_stacked_then_merges_after(self):
        engine = self.engine([batch(unit("a", agent="risky"), unit("b", agent="stacked", depends_on=("a",)))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0002") == "gated")
        self.assertEqual(self.states(engine)["U-0001"], "gated")
        self.assertEqual(self.host.merged, [], "an L2 hold merges nothing")
        request = self.provider.spawned[-1]
        self.assertEqual(request.unit_id, "U-0002", "the dependent ran while its parent is held")
        for _ in range(3):
            engine.tick()
        self.assertEqual(self.host.merged, [], "the stacked child waits for its parent")
        gate = engine.gates.open_gates()[0]["content"]
        self.assertEqual((gate["level"], gate["holds"]), ("L2", ["U-0001"]))
        self.assertEqual(gate["context"]["findings"][0]["rule"], "R1")
        engine.gates.answer(gate["checkpoint_id"], "approve", "human")
        self.tick_until(engine, lambda: self.states(engine)["U-0002"] == "done")
        self.assertEqual(self.host.merged, [3, 4])
        self.assertEqual(self.host.retargeted, [(4, "main")])

    def test_a_retarget_lands_before_the_restack_push_and_children_restack_after_their_parent(self):
        """A restack pushed while the PR targeted its merged parent started no CI run,
        and a grandchild left on its parent's old commits gated at L2 for the parent's
        files."""
        engine = self.engine([batch(unit("a", agent="risky"), unit("b", agent="stacked", depends_on=("a",)))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0002") == "gated")
        child = engine.units.state("U-0002")
        engine.units.save({**child, "pr": {**child["pr"], "base": "unit/U-0001"}})
        grandchild = {**child, "unit_id": "U-0099", "pr": {"number": 9, "branch": "unit/U-0099",
                                                            "base": child["pr"]["branch"]}}
        engine.units.by_state = lambda *states: [engine.units.state("U-0002"), grandchild] \
            if "gated" in states else []
        order = []
        engine.source_host.retarget = lambda project, number, base: order.append(("retarget", number, base))
        engine.worktrees.restack = lambda branch, upstream, onto: order.append(("restack", branch, upstream, onto))
        engine.units.state = (lambda real: lambda uid: {**real("U-0001"), "state": "done"}
                              if uid == "U-0001" else real(uid))(engine.units.state)
        engine._retarget_to_default("U-0002", engine.units.state("U-0002"))
        self.assertEqual(order, [("retarget", 4, "main"),
                                 ("restack", "unit/U-0002", "unit/U-0001", "main"),
                                 ("restack", "unit/U-0099", "unit/U-0002", "unit/U-0002")])
        self.assertEqual(len(self.events(engine, "restacked")), 2)

    def test_a_stacked_child_waits_while_its_open_parent_fails_ci_too(self):
        """U-0255 was sent back for its parent U-0254's acceptance regression."""
        engine = self.engine([batch(unit("a", agent="risky"), unit("b", agent="stacked", depends_on=("a",)))])
        engine.settings = lambda: {"ci_signal": "self-hosted-actions"}
        self.tick_until(engine, lambda: self.states(engine).get("U-0002") == "gated")
        child = engine.units.state("U-0002")
        child = {**child, "pr": {**child["pr"], "base": engine.units.state("U-0001")["pr"]["branch"]}}
        engine.units.save(child)
        self.host.check_states = {3: ("fail", "failed: acceptance"), 4: ("fail", "failed: acceptance")}
        self.assertFalse(engine._ci_green("U-0002", child, 4))
        self.assertFalse(engine._ci_green("U-0002", child, 4))
        self.assertEqual(self.states(engine)["U-0002"], "gated", "the parent's failure is not the child's defect")
        self.assertEqual(len(self.events(engine, "ci_parent_failing")), 1)
        self.host.check_states[3] = ("pass", "green")
        self.assertFalse(engine._ci_green("U-0002", child, 4))
        self.assertEqual(self.states(engine)["U-0002"], "retry", "a failure of its own goes back to its builder")

    def test_a_child_whose_pr_opens_after_its_parent_merged_lands_on_main(self):
        """The first real stacked change reported its parent's branch as its base after
        the parent had merged, so its merge looked for a checkout on that branch."""
        self.provider.script["stacked"][0] = Attempt(ticks=8, result=pr_result(
            4, branch="unit/U-0002", base="unit/U-0001", touched=("x/y.ts",)))
        engine = self.engine([batch(unit("a", agent="risky"), unit("b", agent="stacked", depends_on=("a",)))])
        self.tick_until(engine, lambda: engine.gates.open_gates())
        engine.gates.answer(engine.gates.open_gates()[0]["content"]["checkpoint_id"], "approve", "human")
        self.tick_until(engine, lambda: self.states(engine)["U-0001"] == "done")
        self.assertEqual(self.states(engine)["U-0002"], "running", "the child opens its PR after the parent merged")
        self.tick_until(engine, lambda: self.states(engine)["U-0002"] == "done")
        self.assertEqual(self.host.merged, [3, 4])
        self.assertEqual(self.host.retargeted, [(4, "main")])
        self.assertEqual(engine.units.state("U-0002")["pr"]["base"], "main")

    def test_an_artifact_outcome_that_changes_code_goes_through_a_gate(self):
        """A stacked DevOps unit reported an artifact, and its integration took its
        unapproved parent's code to main with no merge gate."""
        opened = []
        self.host.open = lambda project, branch, base, title="": opened.append((branch, base)) or 9
        engine = self.engine([batch(unit("a", agent="notable"))])
        engine.worktrees.code_paths = lambda unit_id: ["src/Hero.tsx"]
        engine.worktrees.own_commits = lambda unit_id, base: 1
        integrated = []
        engine.worktrees.integrate = lambda unit_id: integrated.append(unit_id)
        self.provider.script["notable"] = [Attempt(result={"status": "pass", "outcome": "artifact"})]
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") in ("gated", "done"))
        self.assertEqual(integrated, [], "code never integrates without a gate")
        self.assertEqual(opened, [("unit/U-0001", "main")])
        self.assertEqual(engine.units.state("U-0001")["pr"]["number"], 9)

    def test_a_stacked_audit_with_no_commits_of_its_own_opens_no_change(self):
        """A polish run planned an accessibility audit stacked on the change it read. It
        committed nothing, but its branch carried the parent's code, so it got a change,
        a merge gate, and a reviewer of its own."""
        opened = []
        self.host.open = lambda project, branch, base, title="": opened.append((branch, base)) or 9
        self.provider.script["audit"] = [Attempt(result={"status": "pass", "outcome": "review", "findings": []})]
        engine = self.engine([batch(unit("a", agent="risky"), unit("b", agent="audit", depends_on=("a",)))])
        bases = []
        engine.worktrees.own_commits = lambda unit_id, base: bases.append((unit_id, base)) or 0
        engine.worktrees.code_paths = lambda unit_id: ["packages/auth/session.ts"]
        engine.worktrees.integrate = lambda unit_id: self.fail("integrated a parent's code")
        self.tick_until(engine, lambda: self.states(engine).get("U-0002") == "done")
        self.assertEqual(engine.units.state("U-0002").get("pr"), None)
        self.assertNotIn(("unit/U-0002", "unit/U-0001"), opened)
        self.assertIn(("U-0002", "unit/U-0001"), bases, "counted against the parent it stacked on")

    def test_on_github_an_artifact_outcome_that_changes_code_is_a_defect(self):
        engine = self.engine([batch(unit("a", agent="notable"))])
        engine.worktrees.code_paths = lambda unit_id: ["src/Hero.tsx"]
        engine.worktrees.own_commits = lambda unit_id, base: 1
        engine.worktrees.integrate = lambda unit_id: self.fail("integrated code")
        self.provider.script["notable"] = [Attempt(result={"status": "pass", "outcome": "artifact"}),
                                           Attempt(result=pr_result(5, touched=("src/Hero.tsx",)))]
        self.tick_until(engine, lambda: len(self.provider.spawned) == 2)
        self.assertIn("the branch changes code (src/Hero.tsx)", self.provider.spawned[1].brief)

    def test_sending_a_merge_back_spends_a_retry_and_opens_a_fresh_gate(self):
        self.provider.script["risky"].append(self.provider.script["risky"][0])
        engine = self.engine([batch(unit("a", agent="risky"))])
        self.tick_until(engine, lambda: engine.gates.open_gates())
        first = engine.gates.open_gates()[0]["content"]["checkpoint_id"]
        engine.gates.answer(first, "send_back", "human", free_text="Fix the session expiry.")
        self.tick_until(engine, lambda: [g for g in engine.gates.open_gates()
                                         if g["content"]["checkpoint_id"] != first])
        self.assertEqual(engine.units.state("U-0001")["retries_spent"], 1)
        self.assertIn("Fix the session expiry.", self.provider.spawned[-1].brief)
        self.assertEqual(self.host.merged, [])

    def test_an_l3_baseline_never_starts_before_its_gate_is_answered(self):
        engine = self.engine([batch(unit("a", risk_baseline="L3", agent="routine"))])
        for _ in range(4):
            engine.tick()
        self.assertEqual(self.states(engine)["U-0001"], "planned")
        self.assertEqual(self.provider.spawned, [])
        engine.gates.answer(engine.gates.open_gates()[0]["content"]["checkpoint_id"], "proceed", "human")
        self.tick_until(engine, lambda: self.provider.spawned)

    def test_answering_cancel_on_a_start_gate_cancels_the_unit(self):
        engine = self.engine([batch(unit("a", risk_baseline="L3"))])
        engine.tick()
        engine.gates.answer(engine.gates.open_gates()[0]["content"]["checkpoint_id"], "cancel", "human")
        engine.tick()
        self.assertEqual(self.states(engine)["U-0001"], "cancelled")
        self.assertEqual(engine.units.state("U-0001")["cancelled_by"], "human")


class ReviewTest(EngineCase):
    """Every PR gets a Code Reviewer before it can merge."""

    def setUp(self):
        super().setUp()
        brief_with_autonomy(self.project, "autopilot")
        self.provider.reviews = True
        self.provider.script["routine"] = [Attempt(result=pr_result(1, touched=("packages/ui/button.tsx",)))]

    def review(self, *verdicts):
        """The verdict of each review unit in turn. The first review is U-0002."""
        for number, verdict in enumerate(verdicts, 2):
            findings = [{"severity": "P1", "file": "a.ts", "detail": "fix it"}] if verdict != "approve" else []
            self.provider.script[f"U-{number:04d}"] = [Attempt(result={
                "status": "pass", "outcome": "review", "verdict": verdict, "findings": findings})]

    def test_an_approved_review_lets_the_pr_merge(self):
        self.review("approve")
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(self.states(engine)["U-0002"], "done")
        self.assertEqual(engine.units.spec("U-0002")["review_of"], "U-0001")
        self.assertEqual(engine.units.state("U-0001")["reviews"], ["U-0002"])
        self.assertEqual(self.host.merged, [1])
        merged_at = [e["seq"] for e in self.events(engine, "merge")][0]
        reviewed_at = [e["seq"] for e in self.events(engine, "review_finished")][0]
        self.assertLess(reviewed_at, merged_at, "the review comes before the merge")
        if HAVE_JSONSCHEMA:
            reg = registry()
            self.assertEqual(schema_errors("unit-spec-v1", engine.units.spec("U-0002"), reg), [])
            self.assertEqual(schema_errors("unit-state-v1", engine.units.state("U-0001"), reg), [])

    def test_requested_changes_send_the_unit_back_with_the_findings(self):
        self.review("request_changes", "approve")
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(engine.units.state("U-0001")["retries_spent"], 1)
        self.assertEqual(len(engine.units.state("U-0001")["reviews"]), 2)
        notes = (engine.units.unit_dir("U-0001") / "redispatch-notes.txt").read_text()
        self.assertIn("P1 a.ts: fix it", notes)
        self.assertEqual(self.host.merged, [1])

    def test_a_re_review_reads_only_the_changes_since_the_earlier_head(self):
        """94 Opus reviews for 48 build units: every retry was reviewed whole again."""
        self.review("request_changes", "approve")
        engine = self.engine([batch(unit("a", agent="routine"))])
        heads = iter(["a" * 40, "b" * 40])
        engine._branch_head = lambda branch: next(heads)
        ancestry = []
        real_run = subprocess.run

        def run(cmd, *args, **kwargs):
            if "--is-ancestor" in cmd:
                ancestry.append(cmd[-2:])
                return subprocess.CompletedProcess(cmd, 0)
            return real_run(cmd, *args, **kwargs)
        with mock.patch("springer_harness.scheduler.engine.subprocess.run", side_effect=run):
            self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        first, second = engine.units.state("U-0001")["reviews"]
        self.assertEqual(engine.units.spec(first)["reviewed_head"], "a" * 40)
        self.assertNotIn("This is a re-review", engine.units.spec(first)["brief"])
        brief = engine.units.spec(second)["brief"]
        self.assertIn(f"This is a re-review. {first} read the PR at {'a' * 40}", brief)
        self.assertIn("P1 a.ts: fix it", brief)
        self.assertEqual(ancestry, [["a" * 40, "b" * 40]])
        if HAVE_JSONSCHEMA:
            self.assertEqual(schema_errors("unit-spec-v1", engine.units.spec(second), registry()), [])

    def test_a_re_review_after_a_rebase_that_dropped_the_reviewed_head_is_whole(self):
        self.review("request_changes", "approve")
        engine = self.engine([batch(unit("a", agent="routine"))])
        heads = iter(["a" * 40, "c" * 40])
        engine._branch_head = lambda branch: next(heads)
        real_run = subprocess.run

        def run(cmd, *args, **kwargs):
            if "--is-ancestor" in cmd:
                return subprocess.CompletedProcess(cmd, 1)
            return real_run(cmd, *args, **kwargs)
        with mock.patch("springer_harness.scheduler.engine.subprocess.run", side_effect=run):
            self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        second = engine.units.state("U-0001")["reviews"][-1]
        self.assertNotIn("This is a re-review", engine.units.spec(second)["brief"])

    def test_a_low_risk_first_review_runs_on_sonnet_and_the_re_review_on_opus(self):
        """The reviewer was 40 percent of one run's cost, every review on Opus."""
        self.review("request_changes", "approve")
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        tiers = {r.unit_id: r.model_tier for r in self.provider.spawned if r.unit_id != "U-0001"}
        first, second = engine.units.state("U-0001")["reviews"]
        self.assertEqual((tiers[first], tiers[second]), ("sonnet", "opus"))

    def test_a_review_of_an_l2_pr_runs_on_opus(self):
        self.provider.script["routine"] = [Attempt(result=pr_result(1, touched=("packages/db/migrations/0001.sql",)))]
        self.review("approve")
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.tick_until(engine, lambda: "U-0002" in engine.units.ids())
        self.assertIn(engine._level("U-0001"), ("L2", "L3"))
        self.assertEqual(engine.units.spec("U-0002")["model_tier"], "opus")

    def test_a_pr_is_scored_by_its_branch_diff_not_the_last_session_s_paths(self):
        """A fix retry touched only lint lines, reported those, and a PR that adds a
        migration scored L1 and would have merged with no gate."""
        self.provider.script["routine"] = [Attempt(result=pr_result(1, touched=("packages/api/src/app.ts",)))]
        self.review("approve")
        engine = self.engine([batch(unit("a", agent="routine"))])
        engine.worktrees.changed_paths = lambda unit_id, base: ["packages/db/migrations/0041_users.sql",
                                                                "packages/api/src/app.ts"]
        self.tick_until(engine, lambda: "U-0002" in engine.units.ids())
        self.assertIn(engine._level("U-0001"), ("L2", "L3"))
        risk = json.loads((engine.units.unit_dir("U-0001") / "risk.json").read_text())
        self.assertTrue(risk["triggers"])

    def test_a_pr_recorded_low_is_raised_at_merge_when_its_branch_changes_a_flagged_path(self):
        """A PR already gated at L1 by the old scoring kept L1 across a restart, though its
        branch adds a migration."""
        self.host.check_states = {1: ("pending", "checks still running")}
        engine = self.engine([batch(unit("a", agent="routine"))])
        engine.settings = lambda: {"ci_signal": "self-hosted-actions"}
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "gated")
        self.assertEqual(engine._level("U-0001"), "L0")
        engine.worktrees.changed_paths = lambda unit_id, base: ["packages/db/migrations/0041_users.sql"]
        self.assertEqual(engine._level("U-0001"), "L2")

    def test_a_review_session_that_fails_goes_again_on_opus(self):
        self.provider.script["U-0002"] = [Attempt(result=fail_result("defect")),
                                          Attempt(result={"status": "pass", "outcome": "review", "verdict": "approve",
                                                          "findings": []})]
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        tiers = [r.model_tier for r in self.provider.spawned if r.unit_id == "U-0002"]
        self.assertEqual(tiers, ["sonnet", "opus"])

    def test_the_review_waits_for_the_host_s_ci(self):
        """Opened beside CI, a red CI threw away a review already paid for."""
        self.host.check_states = {1: ("pending", "checks still running")}
        self.review("approve")
        engine = self.engine([batch(unit("a", agent="routine"))])
        engine.settings = lambda: {"ci_signal": "both"}
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "gated")
        for _ in range(3):
            engine.tick()
        self.assertEqual(engine.units.ids(), ["U-0001"], "no review while CI runs")
        self.host.check_states = {1: ("pass", "2 check(s) green")}
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(engine.units.state("U-0001")["reviews"], ["U-0002"])

    def test_a_second_request_for_changes_goes_to_a_person(self):
        self.review("request_changes", "request_changes")
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.tick_until(engine, lambda: engine.gates.holding("U-0001", "pr-merge"))
        gate = engine.gates.holding("U-0001", "pr-merge")[-1]["content"]
        self.assertEqual((gate["level"], gate["context"]["review"]), ("L2", "request_changes"))
        self.assertEqual(self.host.merged, [])

    def test_a_review_with_no_verdict_is_a_defect_of_the_review(self):
        self.provider.script["spgr-agent-code-reviewer"] = [Attempt(result={"status": "pass", "outcome": "review"}),
                                                            Attempt(result={"status": "pass", "outcome": "review",
                                                                            "verdict": "approve"})]
        engine = self.engine([batch(unit("a", agent="routine"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        self.assertEqual(engine.units.state("U-0002")["retries_spent"], 1)


class JoinedPullRequestTest(EngineCase):
    """One run opened 93 pull requests for 51 stories, each with its own review, CI run,
    and often a gate. A feature's units land in one pull request, read and merged once."""

    APPROVE = {"status": "pass", "outcome": "review", "verdict": "approve", "findings": []}

    def setUp(self):
        super().setUp()
        brief_with_autonomy(self.project, "autopilot")
        self.provider.reviews = True
        self.provider.script["spgr-agent-code-reviewer"] = [Attempt(result=self.APPROVE)]
        self.provider.script["api"] = [Attempt(result=pr_result(1, touched=("packages/api/roles.ts",)))]
        self.provider.script["web"] = [Attempt(ticks=4, result=pr_result(None, touched=("packages/web/Roles.tsx",)))]

    def feature(self, **web):
        return batch(unit("api", agent="api", expected_outcome="the roles API"),
                     unit("web", agent="web", joins="api", expected_outcome="the roles screen", **web))

    def reviews(self, engine):
        return [u for u in engine.units.ids() if engine.units.spec(u).get("review_of")]

    def test_a_joining_unit_lands_in_the_open_pull_request_and_both_merge_after_one_review(self):
        engine = self.engine([self.feature()])
        self.tick_until(engine, lambda: self.states(engine).get("U-0002") == "running")
        spec = engine.units.spec("U-0002")
        self.assertEqual((spec["joins"], spec["dependencies"]), ("U-0001", ["U-0001"]))
        request = self.provider.spawned[-1]
        self.assertEqual(request.env["SPRINGER_BASE"], engine.worktrees.branch("U-0001"))
        self.assertEqual(request.env["SPRINGER_JOINS"], engine.worktrees.branch("U-0001"))
        engine.tick()
        self.assertEqual(self.reviews(engine), [], "the review waits for the unit still landing")
        self.assertEqual(self.host.merged, [])
        self.tick_until(engine, lambda: self.states(engine).get("U-0002") == "done")
        self.assertEqual(self.host.merged, [1], "one pull request for both units")
        self.assertEqual(len(self.reviews(engine)), 1, "and one review")
        review = engine.units.spec(self.reviews(engine)[0])
        self.assertEqual(review["review_of"], "U-0001")
        self.assertIn("Also in this pull request: the roles screen", review["brief"])
        joined = engine.units.state("U-0002")
        self.assertEqual((joined["joined"], joined["pr"]["number"], joined["merge"]["sha"]), ("U-0001", 1, "sha0001"))
        self.assertEqual([e["lead"] for e in self.events(engine, "joined")], ["U-0001"])
        if HAVE_JSONSCHEMA:
            reg = registry()
            self.assertEqual(schema_errors("unit-spec-v1", spec, reg), [])
            self.assertEqual(schema_errors("unit-state-v1", joined, reg), [])

    def test_a_joining_unit_s_risk_gates_the_whole_pull_request_once(self):
        self.provider.script["web"] = [Attempt(result=pr_result(None, touched=("packages/auth/session.ts",)))]
        engine = self.engine([self.feature()])
        self.tick_until(engine, lambda: engine.gates.open_gates())
        gate = engine.gates.open_gates()[0]["content"]
        self.assertEqual((gate["checkpoint_type"], gate["level"], gate["holds"]), ("pr-merge", "L2", ["U-0001"]))
        self.assertIn("auth", gate["context"]["triggers"])
        self.assertIn("Also in this pull request: the roles screen", gate["context"]["task"])
        self.assertEqual(self.host.merged, [])
        engine.gates.answer(gate["checkpoint_id"], "approve", "human")
        self.tick_until(engine, lambda: self.states(engine).get("U-0002") == "done")
        self.assertEqual(self.host.merged, [1])
        self.assertEqual(len([g for g in engine.gates.all() if g["content"]["checkpoint_type"] == "pr-merge"]), 1)

    def test_work_that_depends_on_a_joined_unit_starts_from_the_pull_request_s_branch(self):
        self.provider.script["web"] = [Attempt(result=pr_result(None))]
        self.provider.script["spgr-agent-code-reviewer"] = [Attempt(ticks=50, result=self.APPROVE)]
        self.provider.script["next"] = [Attempt(ticks=50, result=pr_result(2))]
        plan = self.feature()
        plan.units.append(unit("next", agent="next", depends_on=("web",)))
        engine = self.engine([plan], maximum=3)
        self.tick_until(engine, lambda: self.states(engine).get("U-0003") == "running")
        request = next(r for r in self.provider.spawned if r.unit_id == "U-0003")
        self.assertEqual(request.env["SPRINGER_BASE"], engine.worktrees.branch("U-0001"))
        self.assertNotIn("SPRINGER_JOINS", request.env)

    def test_a_pull_request_a_review_has_read_takes_no_more_units(self):
        """What a review read is what merges, so a late unit stacks instead of joining."""
        self.provider.script["spgr-agent-code-reviewer"] = [Attempt(ticks=50, result=self.APPROVE)]
        late = batch(unit("late", agent="web", joins="api", depends_on=("api",)), barrier=False)
        engine = self.engine([batch(unit("api", agent="api")), late])
        engine.planner.batches.pop()
        self.tick_until(engine, lambda: self.reviews(engine))
        engine._write_batch(late)
        self.assertIsNone(engine.units.spec("U-0003").get("joins"))
        self.assertEqual([e["key"] for e in self.events(engine, "join_refused")], ["late"])

    def test_cancelling_a_pull_request_cancels_the_units_whose_commits_are_only_in_it(self):
        self.provider.script["web"] = [Attempt(result=pr_result(None))]
        self.provider.script["spgr-agent-code-reviewer"] = [Attempt(ticks=50, result=self.APPROVE)]
        engine = self.engine([self.feature()])
        self.tick_until(engine, lambda: "U-0002" in engine.units.ids() and engine.units.state("U-0002").get("joined"))
        engine.cancel_unit("U-0001", "human")
        self.assertEqual((self.states(engine)["U-0001"], self.states(engine)["U-0002"]), ("cancelled", "cancelled"))


class WindowTest(EngineCase):
    def test_an_exhausted_window_parks_then_resumes_after_the_reset(self):
        resets = iso(self.clock() + 600)
        self.provider.signals = [{"used_fraction": 1.0, "resets_at": resets}]
        engine = self.engine([batch(unit("a"))])
        self.assertEqual(engine.tick(), "parked")
        self.assertEqual(self.provider.spawned, [])
        self.assertEqual(engine.project()["content"]["waiting_on"], "usage_window")
        self.clock.advance(601)
        self.provider.signals = [{"used_fraction": 0.1, "resets_at": iso(self.clock() + 18000)}]
        self.assertNotEqual(engine.tick(), "parked")
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")

    def test_concurrency_falls_as_the_window_fills(self):
        self.provider.default = Attempt(ticks=20)
        self.provider.signals = [{"used_fraction": 0.95, "resets_at": iso(self.clock() + 9000)}]
        engine = self.engine([batch(*[unit(f"k{i}", declared_paths=(f"p{i}/",)) for i in range(4)])], maximum=4)
        for _ in range(3):
            engine.tick()
        self.assertEqual(len(engine.units.by_state("running")), 1)

    def test_a_window_sample_reaches_the_ledger_only_with_work_in_flight(self):
        self.provider.default = Attempt(ticks=3)
        engine = self.engine([batch(unit("a"))])
        engine.tick()
        self.assertEqual(self.events(engine, "window_sample"), [])
        engine.tick()
        self.assertTrue(self.events(engine, "window_sample"))


class LockTest(EngineCase):
    def test_a_live_foreign_lock_leaves_the_run_alone(self):
        engine = self.engine([batch(unit("a"))])
        engine.lock.path.parent.mkdir(parents=True, exist_ok=True)
        engine.lock.path.write_text(json.dumps({"session_id": "claude-session", "claimed_at": iso(self.clock())}))
        self.assertEqual(engine.tick(), "held")
        self.assertEqual(self.provider.spawned, [])
        self.assertEqual(json.loads(engine.lock.path.read_text())["session_id"], "claude-session")

    def test_a_stale_foreign_lock_is_taken_over(self):
        engine = self.engine([batch(unit("a"))])
        engine.lock.path.parent.mkdir(parents=True, exist_ok=True)
        engine.lock.path.write_text(json.dumps({"session_id": "claude-session", "claimed_at": iso(self.clock() - 1801)}))
        self.assertNotEqual(engine.tick(), "held")
        self.assertEqual(json.loads(engine.lock.path.read_text())["session_id"], OWNER)

    def test_a_previous_daemons_lock_is_taken_over_even_when_fresh(self):
        engine = self.engine()
        engine.lock.path.parent.mkdir(parents=True, exist_ok=True)
        engine.lock.path.write_text(json.dumps({"session_id": "daemon:old:9", "claimed_at": iso(self.clock())}))
        self.assertEqual(engine.recover(), "recovered")
        self.assertEqual(json.loads(engine.lock.path.read_text())["session_id"], OWNER)

    def test_the_lock_format_is_the_one_claim_run_reads(self):
        from helpers import SCRIPTS, load_script
        claim = load_script(SCRIPTS / "claim-run.py")
        engine = self.engine([batch(unit("a"))])
        self.clock.t = __import__("time").time()
        engine.tick()
        lock = claim.read_lock(engine.run_dir) if hasattr(claim, "read_lock") else json.loads(engine.lock.path.read_text())
        self.assertEqual(lock["session_id"], OWNER)
        self.assertEqual(claim.main(["claim-run.py", str(engine.run_dir), "claim", "other-session"]), 1)


class RecoveryTest(EngineCase):
    """A fresh engine stands for a fresh daemon: same files, no memory, no handles."""

    def restart(self, engine, batches=()):
        fresh = self.engine(batches, owner="daemon:new:2")
        self.assertEqual(fresh.recover(), "recovered")
        return fresh

    def test_a_running_unit_is_dead_and_redispatched_with_no_retry_spent(self):
        self.provider.default = Attempt(ticks=50)
        engine = self.engine([batch(unit("a"))])
        engine.tick()
        fresh = self.restart(engine)
        self.assertEqual(self.states(fresh)["U-0001"], "redispatch")
        self.assertEqual(fresh.units.state("U-0001")["retries_spent"], 0)
        self.assertEqual(fresh.sessions("U-0001").get("S-0001")["outcome"], "dead")
        self.assertEqual(self.events(fresh, "session_exited")[-1]["outcome"], "dead")
        self.provider.default = Attempt()
        self.tick_until(fresh, lambda: self.states(fresh)["U-0001"] == "done")

    def test_a_redispatch_carries_the_handoff_the_dead_session_left(self):
        self.provider.default = Attempt(ticks=50)
        engine = self.engine([batch(unit("a"))])
        engine.tick()
        (engine.sessions("U-0001").dir("S-0001") / "handoff.md").write_text("Pick up at step 4.\n")
        fresh = self.restart(engine)
        self.provider.default = Attempt()
        self.tick_until(fresh, lambda: self.states(fresh)["U-0001"] == "done")
        self.assertIn("Pick up at step 4.", self.provider.spawned[-1].brief)

    def test_a_checking_unit_runs_check_again_from_disk(self):
        engine = self.engine([batch(unit("a"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        state = engine.units.state("U-0001")
        engine.units.save({**state, "state": "checking"})
        fresh = self.restart(engine)
        fresh.check()
        self.assertEqual(self.states(fresh)["U-0001"], "done")

    def _artifact_committed_then_checking(self):
        self.provider.default = Attempt(ticks=50)
        engine = self.engine([batch(unit("a"))])
        engine.tick()
        tree = engine.worktrees.path("U-0001")
        (tree / "docs").mkdir(exist_ok=True)
        (tree / "docs" / "dictionary.md").write_text("v1.7\n")
        for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "docs: v1.7"]):
            subprocess.run(["git", "-C", str(tree), *args], check=True, capture_output=True)
        engine.units.transition("U-0001", "returned", "session returned")
        engine.units.transition("U-0001", "checking", "check began")
        store = engine.sessions("U-0001")
        store.finish(store.get("S-0001"), "exited", "return", code=0)
        (store.dir("S-0001") / "result.json").write_text(
            json.dumps({"status": "pass", "outcome": "artifact", "touched_paths": ["docs/dictionary.md"]}))
        return engine

    def test_a_restart_mid_check_keeps_the_worktree_and_lands_the_artifact(self):
        """A daemon restart released a checking unit's worktree, and the integration
        then skipped silently: the unit read done and its commit never reached main."""
        engine = self._artifact_committed_then_checking()
        fresh = self.restart(engine)
        self.assertTrue(fresh.worktrees.path("U-0001").exists())
        fresh.check()
        self.assertEqual(self.states(fresh)["U-0001"], "done")
        self.assertEqual((self.project / "docs" / "dictionary.md").read_text(), "v1.7\n")

    def test_an_artifact_lands_from_its_branch_when_the_worktree_is_gone(self):
        engine = self._artifact_committed_then_checking()
        subprocess.run(["git", "-C", str(self.project), "worktree", "remove", "--force",
                        str(engine.worktrees.path("U-0001"))], check=True, capture_output=True)
        engine._integrate("U-0001")
        self.assertEqual((self.project / "docs" / "dictionary.md").read_text(), "v1.7\n")
        self.assertEqual([e["unit_id"] for e in self.events(engine, "artifact_integrated")], ["U-0001"])

    def test_clean_up_keeps_the_branch_of_a_done_unit_whose_work_never_landed(self):
        """A done artifact unit whose integration was skipped had its branch deleted here
        and on origin, leaving its commit only as a loose object in the clone."""
        engine = self._artifact_committed_then_checking()
        engine.units.transition("U-0001", "done", "artifact confirmed")
        branch = engine.worktrees.branch("U-0001")
        result = engine.clean_up()
        self.assertEqual((result["branches"], result["unlanded"]), ([], [branch]))
        self.assertTrue(subprocess.run(["git", "-C", str(self.project), "rev-parse", "--verify", "--quiet", branch],
                                       capture_output=True).returncode == 0)
        engine._integrate("U-0001")
        self.assertEqual(engine.clean_up()["branches"], [branch], "deleted once it landed")

    def _gated(self):
        self.provider.script["risky"] = [Attempt(result=pr_result(9, touched=("src/auth/a.ts",)))]
        engine = self.engine([batch(unit("a", agent="risky"))])
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "gated")
        return engine

    def test_a_gated_unit_with_an_open_pr_stays_gated(self):
        fresh = self.restart(self._gated())
        self.assertEqual(self.states(fresh)["U-0001"], "gated")

    def test_a_gated_unit_whose_pr_merged_is_done(self):
        engine = self._gated()
        self.host.prs[9] = "merged"
        self.assertEqual(self.states(self.restart(engine))["U-0001"], "done")

    def test_a_gated_unit_whose_pr_closed_is_blocked_with_an_escalation(self):
        engine = self._gated()
        self.host.prs[9] = "closed"
        fresh = self.restart(engine)
        self.assertEqual(self.states(fresh)["U-0001"], "blocked")
        self.assertTrue(list((fresh.run_dir / "artifacts").glob("E-*.json")))

    def test_answering_a_blocked_unit_s_gate_resolves_its_escalation(self):
        """Run-state listed nine open escalations after every unit they named had merged."""
        engine = self._gated()
        self.host.prs[9] = "closed"
        fresh = self.restart(engine)
        gate = next(g["content"] for g in fresh.gates.open_gates() if g["content"]["artifact_ref"].startswith("E-"))
        fresh.gates.answer(gate["checkpoint_id"], "retry", "human", free_text="reopened the PR")
        fresh.tick()
        escalation = read_json(fresh.run_dir / "artifacts" / f"{gate['artifact_ref']}.json")["content"]
        self.assertEqual(escalation["status"], "resolved")
        self.assertIn("reopened the PR", escalation["resolution_notes"])
        self.assertNotIn(gate["artifact_ref"], fresh.project()["content"]["open_escalations"])

    def test_an_orphan_worktree_is_removed_and_a_retrying_one_is_kept(self):
        self.provider.script["spgr-agent-backend-developer"] = [Attempt(result=fail_result("defect")), Attempt()]
        engine = self.engine([batch(unit("a"))])
        engine.tick()
        engine.reconcile()
        engine.join()
        engine.check()
        self.assertEqual(self.states(engine)["U-0001"], "retry")
        self.assertTrue(engine.worktrees.path("U-0001").exists(), "a retry reuses its worktree")
        orphan, _ = engine.worktrees.claim("U-0099", "main")
        fresh = self.restart(engine)
        self.assertFalse(orphan.exists())
        self.assertTrue(fresh.worktrees.path("U-0001").exists())

    def test_a_worktree_git_refuses_to_remove_is_logged_and_kept(self):
        engine = self.engine()
        path, _ = engine.worktrees.claim("U-0099", "main")
        (path / "uncommitted.txt").write_text("work\n")
        fresh = self.restart(engine)
        self.assertTrue(path.exists())
        self.assertEqual(self.events(fresh, "worktree_kept")[0]["unit_id"], "U-0099")

    def test_recovery_leaves_a_run_a_live_session_holds(self):
        engine = self.engine()
        engine.lock.path.parent.mkdir(parents=True, exist_ok=True)
        engine.lock.path.write_text(json.dumps({"session_id": "claude-session", "claimed_at": iso(self.clock())}))
        self.assertEqual(self.engine(owner="daemon:new:2").recover(), "held")

    def test_a_tick_interrupted_after_exit_joins_on_restart(self):
        engine = self.engine([batch(unit("a"))])
        engine.tick()
        engine.reconcile()
        record = engine.sessions("U-0001").get("S-0001")
        if record["state"] != "exited":
            self.fail(f"the mock session should have exited, found {record['state']}")
        fresh = self.restart(engine)
        fresh.tick()
        self.assertEqual(self.states(fresh)["U-0001"], "done")


def canned_batches():
    return [
        batch(unit("prd", agent="spgr-agent-product-manager", model_tier="sonnet"), phase="requirements"),
        batch(unit("design", agent="spgr-agent-design", declared_paths=("docs/design/",)),
              unit("arch", agent="spgr-agent-architect", model_tier="opus", declared_paths=("docs/adr/",)),
              gates=[GateDraft("direction-review", "Pick a direction.", holds=("design",), level="L3",
                               options=({"option": "accept", "consequence": "Structure freezes.",
                                         "recommended_because": "Reads best."},),
                               decisions=({"decision_id": "D1", "kind": "design-direction-selection",
                                           "prompt": "Which direction?"},))],
              phase="direction"),
        batch(unit("skeleton", agent="routine", declared_paths=("apps/web/",)), phase="skeleton"),
        batch(unit("notable-1", agent="notable", declared_paths=("packages/ui/",)),
              unit("auth", agent="risky", declared_paths=("packages/auth/",)),
              unit("after-auth", agent="stacked", depends_on=("auth",), declared_paths=("apps/web/login/",)),
              phase="development"),
    ]


class CannedRunTest(EngineCase):
    def setUp(self):
        super().setUp()
        self.provider.script.update({
            "routine": [Attempt(ticks=2, result=pr_result(1, touched=("apps/web/page.tsx",)))],
            "notable": [Attempt(result=pr_result(2, touched=("packages/ui/b.tsx",), raised_level="L1"))],
            "risky": [Attempt(ticks=2, result=pr_result(3, touched=("packages/auth/session.ts",)))],
            "stacked": [Attempt(result=pr_result(4, base="unit/U-0005", touched=("apps/web/login/p.tsx",)))],
        })

    def drive(self, engine):
        """Answer gates as a person would, one per pass, until the run completes."""
        for _ in range(80):
            if engine.tick() == "complete":
                return
            for gate in engine.gates.open_gates():
                content = gate["content"]
                if not content["digest"]:
                    engine.gates.answer(content["checkpoint_id"], content["options"][0]["option"], "human",
                                        decisions=[{"decision_id": d["decision_id"], "response": "A"}
                                                   for d in content.get("decisions", [])])
        self.fail(f"run did not complete: {self.states(engine)}")

    def test_the_run_goes_from_plan_to_complete(self):
        engine = self.engine(canned_batches())
        self.drive(engine)
        self.assertTrue(all(s == "done" for s in self.states(engine).values()), self.states(engine))
        self.assertEqual(len(engine.units.ids()), 7)
        self.assertCountEqual(self.host.merged, [1, 2, 3, 4])
        self.assertEqual(engine.worktrees.claimed(), [])
        self.assertTrue(engine.cycles.is_complete())
        self.assertTrue(all(c["content"]["closed"] for c in engine.cycles.all()))

    def test_a_first_plan_with_nothing_to_route_completes_the_run(self):
        """A build run whose stories had shipped in an earlier run planned done with no
        units, and sat silent for two hours, holding the project."""
        engine = self.engine([])
        engine.planner.latest_rationale = lambda: "run 1 shipped the stories"
        engine.tick()
        self.assertTrue(engine.cycles.is_complete())
        line = [e.line for e in engine.ledger.read() if e.line.get("event") == "run_completed_with_no_work"]
        self.assertIn("run 1 shipped the stories", line[0]["detail"])
        if HAVE_JSONSCHEMA:
            self.assertEqual(schema_errors("pdca-cycle-v1", engine.cycles.all()[0]), [])

    def test_a_plan_that_routes_nothing_and_is_not_done_asks_the_person_once(self):
        """A planner returned no units, no gates and done false. Its empty answer stood
        until something changed, nothing did, and the run sat ten hours with nobody told."""
        engine = self.engine([batch(unit("a"))])
        engine.planner.finished = lambda: False
        engine.planner.idle = lambda: "plan-002"
        engine.planner.latest_rationale = lambda: "every remaining story needs email"
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "done")
        engine.tick()
        engine.tick()
        asked = [g["content"] for g in engine.gates.all() if g["content"]["context"].get("idle_plan")]
        self.assertEqual(len(asked), 1, "one question per idle plan")
        self.assertEqual(asked[0]["checkpoint_type"], "scope-review")
        self.assertIn("every remaining story needs email", asked[0]["decision_prompt"])
        engine.gates.answer(asked[0]["checkpoint_id"], "plan again", "human")
        engine.tick()
        self.assertEqual(len([g for g in engine.gates.all() if g["content"]["context"].get("idle_plan")]), 1)
        self.assertFalse(engine.cycles.is_complete())
        engine.planner.idle = lambda: "plan-003"
        engine.tick()
        self.assertEqual(len([g for g in engine.gates.all() if g["content"]["context"].get("idle_plan")]), 2)
        if HAVE_JSONSCHEMA:
            self.assertEqual(schema_errors("hil-checkpoint-v2", engine.gates.all()[-1], registry()), [])

    def test_a_pr_waiting_on_ci_is_moving_and_does_not_ask_the_person(self):
        """An L1 PR restacked onto main sat gated on its CI rerun, and an idle plan asked
        the person to plan again while that PR and a follow-up were about to merge."""
        self.host.check_states = {1: ("pending", "checks still running")}
        engine = self.engine([batch(unit("a", agent="routine"))])
        engine.settings = lambda: {"ci_signal": "self-hosted-actions"}
        engine.planner.finished = lambda: False
        engine.planner.idle = lambda: "plan-002"
        self.tick_until(engine, lambda: self.states(engine).get("U-0001") == "gated")
        for _ in range(3):
            engine.tick()
        self.assertEqual(self.states(engine)["U-0001"], "gated")
        self.assertEqual([g for g in engine.gates.all() if g["content"]["context"].get("idle_plan")], [])

    def release_run(self, answer, foreign_gate=False):
        """Drive to the release gate, answering every other gate with its first option."""
        started = []
        engine = self.engine(canned_batches())
        engine.settings = lambda: {"ci_signal": "receipts", "release_command": "npm run deploy"}
        if foreign_gate:
            # The reference run's plan opened its own production-release gate, answered in its own words.
            own = engine.gates.open("production-release", "L3", [], "Redeploy?",
                                    [{"option": "Go: redeploy main", "consequence": "Ships."}])["content"]
            engine.gates.answer(own["checkpoint_id"], "Go: redeploy main", "channel:slack")
        out_dir = self.project / "release-out"
        engine.release = lambda by, gate_id: (started.append((by, gate_id)), (out_dir, None))[1]
        for _ in range(80):
            engine.tick()
            release = [g for g in engine.gates.open_gates() if g["content"]["checkpoint_type"] == "production-release"]
            if release:
                gate_id = release[0]["content"]["checkpoint_id"]
                self.assertIn("npm run deploy", release[0]["content"]["decision_prompt"])
                self.assertFalse(engine.cycles.is_complete(), "the gate holds completion")
                engine.gates.answer(gate_id, answer, "channel:slack")
                return engine, gate_id, started, out_dir
            for gate in engine.gates.open_gates():
                content = gate["content"]
                if not content["digest"]:
                    engine.gates.answer(content["checkpoint_id"], content["options"][0]["option"], "human",
                                        decisions=[{"decision_id": d["decision_id"], "response": "A"}
                                                   for d in content.get("decisions", [])])
        self.fail(f"no release gate opened: {self.states(engine)}")

    def test_go_at_the_release_gate_deploys_and_the_run_completes_after_it(self):
        engine, gate_id, started, out_dir = self.release_run("go")
        self.assertEqual(engine.tick(), "ticked")
        self.assertEqual(started, [("channel:slack", gate_id)])
        self.assertEqual(engine.tick(), "ticked", "the deploy is still running")
        self.assertEqual(len(started), 1, "a go starts one deploy")
        out_dir.mkdir()
        (out_dir / "result.json").write_text(json.dumps({"exit_code": 0}))
        self.assertEqual(engine.tick(), "complete")

    def test_a_release_gate_the_harness_did_not_open_is_not_the_release(self):
        engine, gate_id, started, _ = self.release_run("go", foreign_gate=True)
        self.assertEqual(engine.tick(), "ticked")
        self.assertEqual(started, [("channel:slack", gate_id)])
        self.assertEqual(self.events(engine, "release_declined"), [])

    def test_no_go_completes_the_run_and_ships_nothing(self):
        engine, gate_id, started, _ = self.release_run("no_go")
        self.assertEqual(engine.tick(), "complete")
        self.assertEqual(started, [])
        self.assertEqual([e["gate_id"] for e in self.events(engine, "release_declined")], [gate_id])

    def test_a_refused_release_is_logged_and_the_run_still_completes(self):
        engine, gate_id, _, _ = self.release_run("go")
        engine.release = lambda by, gate_id: (None, "the project checkout has uncommitted changes")
        self.assertEqual(engine.tick(), "complete")
        self.assertIn("uncommitted", self.events(engine, "release_failed")[0]["detail"])

    def test_clean_up_deletes_merged_branches_and_releases_every_worktree(self):
        engine = self.engine(canned_batches())
        self.drive(engine)
        branches = lambda: subprocess.run(["git", "-C", str(self.project), "branch", "--list", "unit/*"],
                                          capture_output=True, text=True).stdout.split()
        self.assertTrue(branches(), "the run left unit branches behind")
        done = engine.clean_up()
        self.assertEqual(engine.worktrees.claimed(), [])
        self.assertEqual(branches(), [], done)
        self.assertEqual(self.events(engine, "cleaned_up")[-1]["kept"], [])
        self.assertEqual(engine.clean_up(), {"released": [], "kept": [], "branches": [], "unlanded": []},
                         "safe to repeat")

    def test_repeated_crashes_still_complete_with_no_retry_spent(self):
        """A crash every fourth tick, because a session needs a tick to spawn and a
        tick per poll to return. A crash on every tick can make no progress."""
        engine = self.engine(canned_batches())
        for count in range(1, 400):
            result = engine.tick()
            for gate in engine.gates.open_gates():
                content = gate["content"]
                if not content["digest"]:
                    engine.gates.answer(content["checkpoint_id"], content["options"][0]["option"], "human")
            if result == "complete":
                break
            if count % 4:
                continue
            planner = engine.planner
            engine = self.engine(owner="daemon:new:2")
            engine.planner = planner
            engine.recover()
        self.assertTrue(engine.cycles.is_complete(), self.states(engine))
        self.assertTrue(all(engine.units.state(u)["retries_spent"] == 0 for u in engine.units.ids()))

    @unittest.skipUnless(HAVE_JSONSCHEMA, "jsonschema not installed in this interpreter")
    def test_everything_the_daemon_wrote_validates_against_its_schema(self):
        engine = self.engine(canned_batches())
        self.drive(engine)
        reg = registry()
        checked = 0
        for unit_id in engine.units.ids():
            for name, obj in (("unit-spec-v1", engine.units.spec(unit_id)), ("unit-state-v1", engine.units.state(unit_id))):
                self.assertEqual(schema_errors(name, obj, reg), [], f"{name} {unit_id}")
                checked += 1
            for record in engine.sessions(unit_id).all():
                self.assertEqual(schema_errors("session-v1", record, reg), [], unit_id)
                checked += 1
        for gate in engine.gates.all():
            self.assertEqual(schema_errors("hil-checkpoint-v2", gate, reg), [], gate["artifact_id"])
            checked += 1
        for cycle in engine.cycles.all():
            self.assertEqual(schema_errors("pdca-cycle-v1", cycle, reg), [], cycle["artifact_id"])
            checked += 1
        self.assertEqual(schema_errors("run-state-v2", engine.project(), reg), [])
        self.assertEqual(schema_errors("usage-window-v1", engine.window.read(), reg), [])
        for line in self.events(engine):
            self.assertEqual(schema_errors("events-v1", line, reg), [], line)
            checked += 1
        self.assertGreater(checked, 50)
        seqs = [line["seq"] for line in self.events(engine)]
        self.assertEqual(seqs, sorted(set(seqs)), "seq is monotonic")

    @unittest.skipUnless(HAVE_JSONSCHEMA, "jsonschema not installed in this interpreter")
    def test_records_validate_while_the_run_is_in_progress_too(self):
        """A crash can leave any tick's files as the last word, so open records count."""
        engine = self.engine(canned_batches())
        reg = registry()
        for _ in range(12):
            engine.tick()
            for cycle in engine.cycles.all():
                self.assertEqual(schema_errors("pdca-cycle-v1", cycle, reg), [], cycle["artifact_id"])
            for gate in engine.gates.all():
                self.assertEqual(schema_errors("hil-checkpoint-v2", gate, reg), [], gate["artifact_id"])
                if not gate["content"]["response"] and not gate["content"]["digest"]:
                    engine.gates.answer(gate["content"]["checkpoint_id"], gate["content"]["options"][0]["option"], "human")
            self.assertEqual(schema_errors("run-state-v2", engine.project(), reg), [])

    def test_a_cycle_records_its_units_and_reads_pending_until_act(self):
        engine = self.engine([batch(unit("a"))])
        engine.tick()
        content = engine.cycles.all()[0]["content"]
        self.assertEqual(content["plan"]["routed_batch"][0]["unit_id"], "U-0001")
        self.assertEqual(content["do"]["dispatched"][0]["status"], "pending")

    def test_the_projection_rebuilds_the_same_from_files_alone(self):
        engine = self.engine(canned_batches())
        self.drive(engine)
        first = engine.project()["content"]
        second = self.engine(owner="daemon:new:2").project()["content"]
        self.assertEqual(first, second)
        self.assertEqual(first["units"], {"done": 7})


if __name__ == "__main__":
    unittest.main()


class FindingsShapeTest(unittest.TestCase):
    def test_counts_by_severity_become_records_and_zero_counts_drop(self):
        found = normalize_findings({"P0": 0, "P1": 0, "P2": 1, "P3": 2})
        self.assertEqual([f["severity"] for f in found], ["P2", "P3"])
        self.assertTrue(all("code-review artifact" in f["detail"] for f in found))

    def test_strings_become_records_and_records_pass_through(self):
        record = {"severity": "P2", "file": "a.ts", "detail": "x"}
        self.assertEqual(normalize_findings(["loose", record]), ({"detail": "loose"}, record))
        self.assertEqual(normalize_findings(None), ())
