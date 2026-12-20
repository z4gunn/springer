"""The Claude Code provider, the mechanical Check, the orchestrator planner, the GitHub
source host, and onboard and doctor, each against a fake claude or gh on PATH, so the
suite spends no tokens and touches no account."""

import dataclasses
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from harness_support import HAVE_JSONSCHEMA, REPO, git_project

sys.path.insert(0, str(REPO / "harness"))

from springer_harness.check.mechanical import mechanical_check  # noqa: E402
from springer_harness.providers.claude_code import ClaudeCodeProvider, signal_from  # noqa: E402
from springer_harness.providers.coding_agent import SpawnRequest, Usage  # noqa: E402
from springer_harness.providers.github import GitHubSourceHost  # noqa: E402
from springer_harness.scheduler.orchestrator import OrchestratorPlanner  # noqa: E402
from springer_harness.scheduler.plan import Snapshot  # noqa: E402
from springer_harness import setup  # noqa: E402

FAKE_CLAUDE = r'''#!{python}
import json, os, sys
args = sys.argv[1:]
log = os.environ.get("FAKE_LOG")
if log:
    with open(log, "a") as fh:
        fh.write(json.dumps({{"args": args, "api_key": os.environ.get("ANTHROPIC_API_KEY")}}) + "\n")
if args[:2] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": True, "authMethod": os.environ.get("FAKE_AUTH", "claude.ai"),
                      "subscriptionType": "max"}}))
    sys.exit(0)
if args == ["--version"]:
    print("9.9.9 (Claude Code)"); sys.exit(0)
fmt = args[args.index("--output-format") + 1]
if fmt == "json":
    print(json.dumps({{"type": "result", "is_error": False, "result": "ok", "total_cost_usd": 0.02,
                      "structured_output": json.load(open(os.environ["FAKE_PLAN"]))}}))
    sys.exit(0)
session = os.environ["SPRINGER_SESSION_DIR"]
def emit(e): print(json.dumps(e), flush=True)
emit({{"type": "system", "subtype": "init", "session_id": "real-1", "model": "claude-sonnet-x"}})
emit({{"type": "rate_limit_event", "rate_limit_info": {{"status": "allowed", "resetsAt": 1793640000,
      "unifiedWindows": {{"five_hour": {{"utilization": 0.42, "resetsAt": 1793640000, "status": "allowed"}}}}}}}})
emit({{"type": "assistant", "message": {{"usage": {{"input_tokens": 1000, "cache_read_input_tokens": 99000,
      "output_tokens": 50}}, "content": [{{"type": "tool_use", "name": "Edit"}}, {{"type": "text", "text": "Edited."}}]}}}})
mode = os.environ.get("FAKE_MODE", "pass")
if mode == "pass":
    json.dump({{"status": "pass", "outcome": "artifact", "detail": "wrote the PRD"}}, open(os.path.join(session, "result.json"), "w"))
elif mode == "handoff":
    open(os.path.join(session, "handoff.md"), "w").write("Continue at step 3.")
emit({{"type": "result", "subtype": "success", "is_error": mode == "limit", "total_cost_usd": 0.31,
      "result": "Claude AI usage limit reached|1793640000" if mode == "limit" else "DONE"}})
'''

FAKE_GH = r'''#!{python}
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\n")
if args[:2] == ["auth", "status"]:
    print("github.com\n  Logged in to github.com account octo (keyring)"); sys.exit(0)
if args[:2] == ["pr", "view"] and "state" in args:
    print(json.dumps({{"state": "MERGED"}})); sys.exit(0)
if args[:2] == ["pr", "view"] and any(a.startswith("mergeable") for a in args):
    print(json.dumps({{"mergeable": "CONFLICTING", "baseRefName": os.environ.get("FAKE_BASE"),
                      "headRefName": os.environ.get("FAKE_HEAD"), "headRefOid": "h1"}})); sys.exit(0)
if args[:2] == ["pr", "view"] and "isDraft" in args:
    print(json.dumps({{"isDraft": False}})); sys.exit(0)
if args[:2] == ["pr", "view"] and "mergeCommit" in args:
    print(json.dumps({{"mergeCommit": {{"oid": "abc123"}}}})); sys.exit(0)
if args[:2] == ["pr", "diff"]:
    print("diff --git a/x b/x"); sys.exit(0)
if args[:2] == ["pr", "checks"] and "bucket,link" in args:
    print(json.dumps([{{"bucket": "fail", "link": "https://github.com/o/r/actions/runs/451/job/9"}},
                      {{"bucket": "fail", "link": "https://github.com/o/r/actions/runs/451/job/10"}},
                      {{"bucket": "pass", "link": "https://github.com/o/r/actions/runs/452/job/11"}}])); sys.exit(0)
if args[:3] == ["run", "view", "451"]:
    print("build\tLint\t2026-11-23T15:45:02Z FATAL ERROR: Reached heap limit"); sys.exit(0)
sys.exit(0)
'''


def install(folder, name, body):
    path = Path(folder) / name
    path.write_text(body.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


class FakeBinCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.claude = install(self.bin, "claude", FAKE_CLAUDE)
        install(self.bin, "gh", FAKE_GH)
        self.log = self.root / "calls.jsonl"
        env = {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "FAKE_LOG": str(self.log),
               "ANTHROPIC_API_KEY": "sk-should-not-reach-a-session"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def calls(self):
        return [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []


class ProviderTest(FakeBinCase):
    def request(self, mode="pass"):
        os.environ["FAKE_MODE"] = mode
        session_dir = self.root / "unit" / "sessions" / "S-0001"
        return SpawnRequest(unit_id="U-0001", session_id="S-0001", agent="spgr-agent-product-manager",
                            role_prompt_ref=".claude/agents/spgr-agent-product-manager.md", model_tier="opus",
                            brief="Write the PRD from docs/brief.md.", allowlist=(), mcp_config_ref=None, cwd=self.root,
                            session_dir=session_dir, env={"SPRINGER_SESSION_DIR": str(session_dir),
                                                          "SPRINGER_RUN_ID": "acme-1", "SPRINGER_PROJECT_DIR": str(self.root)})

    def finish(self, handle):
        deadline = time.time() + 10
        while handle.exit() is None and time.time() < deadline:
            time.sleep(0.05)
        return handle.exit()

    def test_a_role_with_no_shell_is_told_the_harness_commits_and_validates(self):
        from springer_harness.common import agent_has_shell
        agents = self.root / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "spgr-agent-auth.md").write_text("---\nname: spgr-agent-auth\ntools: Read, Write, Grep, Glob\n---\nBody\n")
        (agents / "listed.md").write_text("---\nname: listed\ntools:\n  - Read\n  - Bash\n---\nBody\n")
        (agents / "inherits.md").write_text("---\nname: inherits\n---\nBody\n")
        self.assertFalse(agent_has_shell(self.root, "spgr-agent-auth"))
        self.assertTrue(agent_has_shell(self.root, "listed"))
        self.assertTrue(agent_has_shell(self.root, "inherits"))
        self.assertTrue(agent_has_shell(self.root, "missing"))
        provider = ClaudeCodeProvider(str(self.claude))
        request = self.request()
        provider.prompt(request)
        self.assertNotIn("no shell", (request.session_dir / "brief.md").read_text())
        auth = dataclasses.replace(request, agent="spgr-agent-auth")
        provider.prompt(auth)
        self.assertIn("Your role has no shell", (auth.session_dir / "brief.md").read_text())

    def test_a_session_runs_as_its_agent_on_the_subscription_and_streams(self):
        provider = ClaudeCodeProvider(str(self.claude))
        request = self.request()
        handle = provider.spawn(request)
        done = self.finish(handle)
        self.assertEqual((done.outcome, done.code), ("return", 0))
        call = self.calls()[-1]
        self.assertIsNone(call["api_key"], "a session never sees the API key")
        args = call["args"]
        self.assertEqual(args[args.index("--agent") + 1], "spgr-agent-product-manager")
        self.assertEqual(args[args.index("--model") + 1], "opus")
        self.assertIn("AskUserQuestion", args)

        brief = (request.session_dir / "brief.md").read_text()
        self.assertIn("Write the PRD", brief)
        self.assertIn("result.json", brief, "the brief carries the output contract")
        self.assertIn("including a decision-log", brief, "a session may amend its own artifacts in the run store")
        events = handle.poll()
        self.assertIn({"type": "tool_use", "name": "Edit"}, events)
        usage = handle.usage()
        self.assertEqual((usage.context_percent, usage.cost_usd), (10.0, 0.31))
        self.assertEqual(handle.provider_session_id, "real-1")
        self.assertEqual(provider.usage_signal(), {"used_fraction": 0.42, "resets_at": "2026-11-02T17:20:00Z"})
        self.assertEqual((request.session_dir / "return.txt").read_text(), "DONE")
        self.assertTrue((request.session_dir / "stream.jsonl").read_text().count("\n") >= 4)

    def test_the_project_allowlist_goes_in_as_flags(self):
        (self.root / ".claude").mkdir()
        (self.root / ".claude/settings.json").write_text(json.dumps(
            {"permissions": {"allow": ["Bash(pnpm test:*)"], "deny": ["Bash(git push --force:*)"]}}))
        args = ClaudeCodeProvider(str(self.claude)).command(self.request())
        self.assertEqual(args[args.index("--allowedTools") + 1], "Bash(pnpm test:*)")
        self.assertIn("Bash(git push --force:*)", args[args.index("--disallowedTools"):])

    def test_a_directory_prefix_rule_becomes_one_rule_per_script(self):
        """Claude Code matches a prefix rule on whole words, so a directory prefix never
        matched a script inside it, and every receipt.py run was denied."""
        scripts = self.root / ".claude/skills/spgr-run-harness/scripts"
        scripts.mkdir(parents=True)
        for name in ("receipt.py", "classify-failure.py"):
            (scripts / name).write_text("")
        (self.root / ".claude/settings.json").write_text(json.dumps({"permissions": {"allow": [
            "Bash(python3 .claude/skills/spgr-run-harness/scripts/:*)", "Bash(npm:*)"]}}))
        from springer_harness.providers.claude_code import permissions
        allow, _ = permissions(self.root)
        self.assertEqual(allow, ["Bash(python3 .claude/skills/spgr-run-harness/scripts/classify-failure.py:*)",
                                 "Bash(python3 .claude/skills/spgr-run-harness/scripts/receipt.py:*)", "Bash(npm:*)"])

    def test_a_session_reads_the_files_a_person_attached_only_when_there_are_some(self):
        target = str(self.root / "runs" / "_attachments")
        self.assertNotIn(target, ClaudeCodeProvider(str(self.claude)).command(self.request()))
        (self.root / "runs" / "_attachments").mkdir(parents=True)
        args = ClaudeCodeProvider(str(self.claude)).command(self.request())
        self.assertEqual(args[args.index(target) - 1], "--add-dir")

    def test_a_session_reads_the_brief_s_reference_and_never_writes_there(self):
        """A PM session in the reference run could not read the POC the brief names as the parity spec."""
        reference = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, reference)
        (self.root / "docs").mkdir(exist_ok=True)
        (self.root / "docs/brief.md").write_text(f"---\nname: acme\nreference: {reference}\n---\n\n## Problem\n\nx\n")
        args = ClaudeCodeProvider(str(self.claude)).command(self.request())
        target = str(reference.resolve())
        self.assertIn(target, args)
        self.assertEqual(args[args.index(target) - 1], "--add-dir")
        self.assertIn(f"Edit(/{target}/**)", args)
        self.assertIn(f"Write(/{target}/**)", args)

    def test_no_reference_or_one_inside_the_worktree_adds_nothing(self):
        (self.root / "docs").mkdir(exist_ok=True)
        for front in ("name: acme", "name: acme\nreference: .", "name: acme\nreference: /no/such/dir"):
            (self.root / "docs/brief.md").write_text(f"---\n{front}\n---\n")
            args = ClaudeCodeProvider(str(self.claude)).command(self.request())
            self.assertFalse(any(a.startswith("Edit(/") for a in args), front)

    def test_a_handoff_with_no_result_is_a_handoff(self):
        handle = ClaudeCodeProvider(str(self.claude)).spawn(self.request("handoff"))
        self.assertEqual(self.finish(handle).outcome, "handoff")

    def test_a_rejected_window_reads_as_full(self):
        self.assertEqual(signal_from({"status": "rejected", "resetsAt": 1793640000})["used_fraction"], 1.0)
        self.assertIsNone(signal_from({}))


class CostEstimateTest(unittest.TestCase):
    def test_a_running_session_shows_a_list_price_estimate(self):
        from springer_harness.providers.claude_code import estimate_cost
        usage = {"input_tokens": 1_000_000, "output_tokens": 100_000, "cache_read_input_tokens": 1_000_000}
        self.assertAlmostEqual(estimate_cost("claude-sonnet-5-5", usage), 2.0 + 1.0 + 0.2)
        self.assertAlmostEqual(estimate_cost("claude-haiku-5-5", {"output_tokens": 1_000_000}), 0.5)
        self.assertAlmostEqual(estimate_cost(None, {"input_tokens": 1_000_000}), 4.0, msg="unknown prices as opus")


class ContextPercentTest(unittest.TestCase):
    """A 1M-token session was measured against 200k and read 122 percent."""

    def session(self):
        from springer_harness.providers.claude_code import ClaudeSession
        handle = ClaudeSession.__new__(ClaudeSession)
        handle._lock, handle._events, handle._estimate = threading.Lock(), [], 0.0
        handle._usage, handle._context, handle._final, handle.model = Usage(), 0, None, "claude-opus-5-5"
        handle._window = 1_000_000
        return handle

    def message(self, handle, context):
        handle._take({"type": "assistant", "message": {"usage": {"input_tokens": 2, "cache_read_input_tokens": context - 2}}})

    def test_a_running_session_is_measured_against_the_current_window(self):
        handle = self.session()
        self.message(handle, 244_000)
        self.assertEqual(handle._usage.context_percent, 24.4)

    def test_the_result_s_window_corrects_the_figure_and_it_never_passes_100(self):
        handle = self.session()
        self.message(handle, 244_000)
        handle._take({"type": "result", "total_cost_usd": 1.0, "modelUsage": {"claude-opus-5-5": {"contextWindow": 200_000}}})
        self.assertEqual(handle._usage.context_percent, 100.0)


class MechanicalCheckTest(FakeBinCase):
    def setUp(self):
        super().setUp()
        self.project = git_project(self.root / "acme")
        scripts = self.project / ".claude/skills/spgr-run-harness/scripts"
        scripts.mkdir(parents=True)
        for name in ("receipt.py", "classify-failure.py"):
            (scripts / name).write_text((REPO / "runtime/skills/spgr-run-harness/scripts" / name).read_text())
        self.session = self.root / "session"
        self.session.mkdir()
        self.run_dir = self.project / "runs" / "acme-1"
        (self.run_dir / "artifacts").mkdir(parents=True)

    def check(self, gating=None, baseline=None, changed=None):
        return mechanical_check(self.session, self.project, self.run_dir, self.project, "U-0001", time.time() - 60,
                                gating=gating, baseline=baseline, changed=changed)

    PR = {"status": "pass", "outcome": "pr", "pr": {"number": 3, "branch": "unit/U-0001", "base": "main"},
          "touched_paths": ["src/app.ts"]}

    def test_the_harness_runs_the_gating_commands_itself_at_the_head(self):
        """The reference run's retries were receipts a session took before a later commit,
        and checks recorded as tests. The harness now runs the unit's commands itself,
        so a session that wrote no receipt at all passes when its code does."""
        self.write(**self.PR)
        gating = [{"name": "unit", "command": "python3 -c \"print('Ran 3 tests')\"", "kind": "test"},
                  {"name": "lint", "command": "python3 -c \"print('clean')\"", "kind": "check"},
                  {"name": "parity", "command": "python3 -c \"print('equal')\"", "kind": "product"}]
        self.assertEqual(self.check(gating).status, "pass")
        receipt = json.loads((self.session / "check" / "receipts" / "unit.json").read_text())
        head = subprocess.run(["git", "-C", str(self.project), "rev-parse", "HEAD"], capture_output=True,
                              text=True).stdout.strip()
        self.assertEqual((receipt["tests_ran"], receipt["head"]), (3, head))

    def test_only_a_product_check_gets_the_check_environment(self):
        """The reference run's product check reported MISSING: it had no fixtures path and
        no staging account, and nothing passed a project secret to a gating command."""
        from springer_harness.check.mechanical import run_gating
        probe = "python3 -c \"import os,sys; print(os.environ.get('PRODUCT_CHECK_EMAIL', 'none')); " \
                "sys.exit(0 if os.environ.get('PRODUCT_CHECK_EMAIL') {} else 1)\""
        gating = [{"name": "product", "command": probe.format("== 'qa@example.invalid'"), "kind": "product"},
                  {"name": "lint", "command": probe.format("is None"), "kind": "check"}]
        env = {"PRODUCT_CHECK_EMAIL": "qa@example.invalid"}
        self.assertIsNone(run_gating(gating, self.root / "out", self.project, [], env=env))
        for name in ("product", "lint"):
            receipt = json.loads((self.root / "out" / "receipts" / f"{name}.json").read_text())
            self.assertEqual(receipt["result"], "pass", name)

    def test_the_base_run_of_a_product_check_gets_the_same_environment(self):
        """A product check that failed at the head was run again on the base to tell a new
        failure from an old one. Without the staging account the base run printed MISSING
        and failed, so every real defect read as the base's failure and waited on a person."""
        from springer_harness.check.mechanical import fails_at
        probe = {"name": "product", "kind": "product",
                 "command": "python3 -c \"import os,sys; sys.exit(0 if os.environ.get('PRODUCT_CHECK_EMAIL') else 1)\""}
        env = {"PRODUCT_CHECK_EMAIL": "qa@example.invalid"}
        self.assertIsNone(fails_at(probe, self.root / "base-ok", self.project, env),
                          "with the account the base passes, so a head failure is the change's")
        self.assertIsNotNone(fails_at(probe, self.root / "base-bare", self.project),
                             "without it the base fails, which would hide the change's defect")
        lint = {**probe, "name": "lint", "kind": "check"}
        self.assertIsNotNone(fails_at(lint, self.root / "base-lint", self.project, env),
                             "a build or test command never sees the check environment")

    def test_a_failing_gating_command_is_a_defect_that_names_it_and_its_output(self):
        self.write(**self.PR)
        gating = [{"name": "lint", "command": "python3 -c \"import sys; print('rule no-floating'); sys.exit(3)\"",
                   "kind": "check"}]
        result = self.check(gating)
        self.assertEqual((result.status, result.failure_class), ("fail", "defect"))
        for needle in ("gating command lint", "failed with exit 3", "rule no-floating"):
            self.assertIn(needle, result.detail)

    def test_an_unreadable_count_on_exit_0_holds_the_merge_instead_of_a_retry(self):
        """The polish run's one retry: a passing self-test whose output the planner's
        count_regex did not match. The command's shape is the plan's, so the session
        is not sent back. The pass is raised to L2, so a person sees why at the merge."""
        self.write(**self.PR)
        result = self.check([{"name": "unit", "command": "python3 -c \"print('all good')\"", "kind": "test"}])
        self.assertEqual((result.status, result.raised_level), ("pass", "L2"))
        self.assertIn("printed no test count", result.findings[-1]["detail"])
        failed = self.check([{"name": "unit", "command": "python3 -c \"import sys; print('x'); sys.exit(1)\"",
                              "kind": "test"}])
        self.assertEqual((failed.status, failed.failure_class), ("fail", "defect"))
        zero = self.check([{"name": "unit", "command": "python3 -c \"print('Ran 0 tests')\"", "kind": "test"}])
        self.assertIn("ran no tests", zero.detail)
        per_line = self.check([{"name": "unit", "command": "python3 -c \"print('PASS a\\nPASS b')\"",
                                "kind": "test", "count_regex": r"(\d+) fixtures"}])
        self.assertEqual((per_line.status, per_line.raised_level), ("pass", None))
        counted = self.check([{"name": "unit", "command": "python3 -c \"print('ok 7 checks')\"", "kind": "test",
                               "count_regex": r"ok (\d+) checks"}])
        self.assertEqual(counted.status, "pass")

    def test_a_failure_the_base_shares_holds_the_merge_instead_of_a_retry(self):
        """Run 8 of the reference instance spent eight sessions on a print contrast failure
        that main already had. A command that fails on the base too is not the change's
        defect, so it passes raised to L2 with both outputs, and a person decides."""
        from springer_harness.check.mechanical import fails_at
        from springer_harness.scheduler.worktrees import Worktrees
        self.write(**self.PR)
        contrast = {"name": "a11y", "kind": "product",
                    "command": "python3 -c \"import sys; t = open('page.css').read(); print(t); sys.exit('grey' in t)\""}
        (self.project / "page.css").write_text("grey on grey")
        subprocess.run(["git", "-C", str(self.project), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.project), "commit", "-qm", "base"], check=True, capture_output=True)
        base = subprocess.run(["git", "-C", str(self.project), "rev-parse", "HEAD"], capture_output=True,
                              text=True).stdout.strip()
        worktrees = Worktrees(self.root / "home", "acme", self.project, "acme-1")
        scratch = worktrees.scratch_at(base)

        def at_base(command):
            return fails_at(command, self.root / "base-check", scratch)
        held = self.check([contrast], baseline=at_base)
        self.assertEqual((held.status, held.raised_level), ("pass", "L2"))
        self.assertIn("fails on the base too", held.findings[-1]["detail"])
        self.assertIn("grey on grey", held.findings[-1]["detail"])
        (scratch / "page.css").write_text("black on white")
        failed = self.check([contrast], baseline=at_base)
        self.assertEqual((failed.status, failed.failure_class), ("fail", "defect"),
                         "a failure only this change has is its own defect")
        worktrees.drop_scratch(scratch)
        self.assertFalse(scratch.exists())
        self.assertNotIn(str(scratch), subprocess.run(["git", "-C", str(self.project), "worktree", "list"],
                                                      capture_output=True, text=True).stdout)

    def flaky(self, file, fails):
        """A test command that fails the first `fails` times it runs, naming `file` the way
        vitest does, then passes. Its run count lives beside the session."""
        counter = self.root / f"runs-{file.replace('/', '-')}"
        script = self.root / f"flaky-{file.replace('/', '-')}.py"
        script.write_text(
            "import sys, pathlib\n"
            f"p = pathlib.Path({str(counter)!r})\n"
            "n = int(p.read_text()) + 1 if p.exists() else 1\n"
            "p.write_text(str(n))\n"
            f"if n <= {fails}:\n"
            f"    print(' \\x1b[31mFAIL\\x1b[39m  {file} > boots once')\n"
            "    print('Tests  1 failed | 9 passed (10)')\n"
            "    sys.exit(1)\n"
            "print('Tests  10 passed (10)')\n")
        return {"name": "test-unit", "kind": "test", "command": f"python3 {script}",
                "count_regex": r"Tests\s+(?:\d+ failed \| )?(\d+) passed"}, counter

    def test_a_test_that_fails_only_outside_the_change_runs_again_before_it_counts(self):
        """The reference run spent three retries in one afternoon on tests no unit had
        touched, each timing out under a full suite on a loaded machine and passing alone.
        A failure confined to files the change leaves alone gets one rerun, and a pass
        there passes without holding the merge."""
        self.write(**self.PR)
        command, counter = self.flaky("packages/worker/src/index-boot.test.ts", fails=1)
        result = self.check([command], changed=["src/app.ts"])
        self.assertEqual((result.status, result.raised_level), ("pass", None))
        self.assertEqual(counter.read_text(), "2")
        kept = self.session / "check" / "first-run" / "test-unit.json"
        self.assertEqual(json.loads(kept.read_text())["result"], "fail", "the first failure is kept as evidence")
        self.assertEqual(sorted(p.name for p in (self.session / "check" / "receipts").iterdir()), ["test-unit.json"],
                         "the first failure is not among the receipts a verify reads")

    def test_a_failure_in_a_file_the_change_touches_is_its_defect_at_once(self):
        self.write(**self.PR)
        command, counter = self.flaky("src/app.test.ts", fails=1)
        result = self.check([command], changed=["src/app.ts", "src/app.test.ts"])
        self.assertEqual((result.status, result.failure_class), ("fail", "defect"))
        self.assertEqual(counter.read_text(), "1", "no rerun for a test the change touched")

    def test_a_failure_outside_the_change_that_fails_again_is_still_a_defect(self):
        self.write(**self.PR)
        command, counter = self.flaky("packages/api/src/routes/router-scope.test.ts", fails=2)
        result = self.check([command], changed=["src/app.ts"])
        self.assertEqual((result.status, result.failure_class), ("fail", "defect"))
        self.assertEqual(counter.read_text(), "2", "one rerun, never more")

    def test_failing_test_files_are_read_from_a_runner_s_tail(self):
        from springer_harness.check.mechanical import failing_files
        vitest = " \x1b[31mFAIL\x1b[39m  packages/worker/src/index-boot.test.ts > worker boot\n"
        self.assertEqual(failing_files(vitest), {"packages/worker/src/index-boot.test.ts"})
        # The tail was cut before the FAIL line, so the stack frame names the test file.
        stack = (" \u276f waitForWrapper node_modules/@testing-library/dom/dist/wait-for.js:163:27\n"
                 " \u276f packages/web/src/features/newRole/NewRoleCriteria.test.tsx:212:27\n")
        self.assertEqual(failing_files(stack), {"packages/web/src/features/newRole/NewRoleCriteria.test.tsx"})
        self.assertEqual(failing_files("FAILED tests/test_app.py::test_login - AssertionError"),
                         {"tests/test_app.py"})
        self.assertEqual(failing_files("panic: nil map\nexit status 2"), set(),
                         "a tail naming no file gets no rerun")

    def test_a_check_that_cannot_run_on_the_base_either_is_called_broken(self):
        """Run 9's YAML check imported a module the system python3 lacks. It failed on
        main too, so it was held as main's failure, and nobody saw it tested nothing."""
        from springer_harness.check.mechanical import fails_at
        self.write(**self.PR)
        broken = {"name": "yaml-valid", "kind": "check", "command": "python3 -c \"import springer_no_such_module\""}
        result = self.check([broken], baseline=lambda c: fails_at(c, self.root / "base-check", self.project))
        self.assertEqual((result.status, result.raised_level), ("pass", "L2"))
        detail = result.findings[-1]["detail"]
        self.assertIn("is a broken check", detail)
        self.assertIn("No module named 'springer_no_such_module'", detail)
        self.assertNotIn("fails on the base too", detail)

    def test_a_real_failure_stays_the_change_s_when_the_base_cannot_run_the_command(self):
        """A build run's base trees had no node_modules, so lint could not run there. A unit's
        lint ran and failed on its own error, and the base's missing eslint turned that into
        a broken-check warning a person approved over. A base that could not run says nothing."""
        self.write(**self.PR)
        lint = {"name": "lint", "kind": "check",
                "command": "python3 -c \"import sys; print('error no-unused-vars'); sys.exit(1)\""}
        result = self.check([lint], baseline=lambda c: "sh: eslint: command not found\n")
        self.assertEqual((result.status, result.failure_class), ("fail", "defect"))
        self.assertIn("no-unused-vars", result.detail)

    def write(self, **result):
        (self.session / "result.json").write_text(json.dumps(result))

    def test_a_usage_limit_is_transient_whatever_the_session_said(self):
        (self.session / "return.txt").write_text("Claude AI usage limit reached|1793640000")
        self.assertEqual(self.check().failure_class, "transient")

    def test_no_result_is_classified_from_the_return(self):
        (self.session / "return.txt").write_text("Status: BLOCKED. The brief names no PRD.")
        result = self.check()
        self.assertEqual((result.status, result.failure_class), ("fail", "blocked"))
        self.assertIn("no result.json", result.detail)

    def test_a_pr_with_no_receipt_fails_as_a_defect(self):
        self.write(status="pass", outcome="pr", pr={"number": 3, "branch": "unit/U-0001", "base": "main"},
                   touched_paths=["apps/web/page.tsx"])
        result = self.check()
        self.assertEqual((result.status, result.failure_class), ("fail", "defect"))
        self.assertIn("receipts do not hold", result.detail)

    def test_a_docs_only_pr_needs_no_receipt(self):
        self.write(status="pass", outcome="pr", pr={"number": 3, "branch": "b", "base": "main"},
                   touched_paths=["docs/prd.md"])
        self.assertEqual(self.check().status, "pass")

    def test_an_artifact_that_fails_its_schema_fails_the_unit(self):
        (self.project / "schemas").mkdir()
        (self.project / "schemas/validate.py").write_text("import sys\nprint('missing field: title')\nsys.exit(1)\n")
        (self.run_dir / "artifacts" / "prd.json").write_text("{}")
        self.write(status="pass", outcome="artifact")
        result = self.check()
        self.assertEqual(result.failure_class, "defect")
        self.assertIn("prd.json", result.detail)

    def test_a_script_without_the_execute_bit_runs_through_bash(self):
        from springer_harness.check.mechanical import runnable
        script = self.project / "check.sh"
        script.write_text("echo ok\n")
        self.assertEqual(runnable("check.sh --fast", self.project), "bash check.sh --fast")
        self.assertEqual(runnable("bash check.sh", self.project), "bash check.sh")
        script.chmod(0o755)
        self.assertEqual(runnable("check.sh", self.project), "check.sh")
        self.assertEqual(runnable("npm test", self.project), "npm test")

    def test_a_docs_only_sweep_with_a_product_command_still_runs_it(self):
        """U-0308 wrote only a docs summary, so its 15 product checks were skipped and it
        was marked done."""
        self.write(status="pass", outcome="artifact", touched_paths=["docs/testing/sweep.md"])
        failing = [{"name": "team", "command": "python3 -c \"raise SystemExit(3)\"", "kind": "product"}]
        result = self.check(failing)
        self.assertEqual((result.status, result.failure_class), ("fail", "defect"))
        self.assertIn("team", result.detail)
        tests_only = [{"name": "unit", "command": "python3 -c \"raise SystemExit(3)\"", "kind": "test"}]
        self.assertEqual(self.check(tests_only).status, "pass", "a docs-only unit skips its test commands")

    def test_an_artifact_another_live_unit_s_agent_wrote_is_not_this_unit_s(self):
        """A security session wrote an invalid findings artifact while a builder's Check
        ran, and the builder was sent back for it."""
        (self.project / "schemas").mkdir()
        (self.project / "schemas/validate.py").write_text("import sys\nprint('bad')\nsys.exit(1)\n")
        unit = self.run_dir / "units" / "U-0001"
        unit.mkdir(parents=True)
        (unit / "spec.json").write_text(json.dumps({"agent": "spgr-agent-backend-developer"}))
        (self.run_dir / "artifacts" / "security-findings.json").write_text(
            json.dumps({"producing_agent": "spgr-agent-security"}))
        self.write(status="pass", outcome="artifact")
        self.assertEqual(self.check().status, "pass")
        (self.run_dir / "artifacts" / "api-notes.json").write_text(
            json.dumps({"producing_agent": "spgr-agent-backend-developer"}))
        (self.run_dir / "artifacts" / "unsigned.json").write_text("{not json")
        result = self.check()
        self.assertEqual(result.failure_class, "defect")
        self.assertIn("api-notes.json", result.detail)
        self.assertIn("unsigned.json", result.detail)
        self.assertNotIn("security-findings.json", result.detail)


class CheckEnvTest(unittest.TestCase):
    def test_the_engine_builds_the_check_environment_from_settings_and_the_keychain(self):
        from springer_harness.scheduler.engine import RunEngine
        engine = RunEngine.__new__(RunEngine)
        engine.settings = lambda: {"product_check_env": {"PRODUCT_CHECK_FIXTURES": "tests/fixtures/mock"},
                                   "product_check_secrets": ["PRODUCT_CHECK_EMAIL", "PRODUCT_CHECK_PASSWORD"]}
        stored = {"PRODUCT_CHECK_EMAIL": "qa@example.invalid"}
        engine.check_secret = stored.get
        self.assertEqual(engine._product_check_env(), {"PRODUCT_CHECK_FIXTURES": "tests/fixtures/mock",
                                                       "PRODUCT_CHECK_EMAIL": "qa@example.invalid"})

    def test_a_secret_is_typed_hidden_and_stored_in_the_keychain(self):
        from springer_harness.cli import store_secret
        from springer_harness.providers.secrets import MemorySecrets
        secrets = MemorySecrets()
        self.assertEqual(store_secret("acme", "PRODUCT_CHECK_PASSWORD", prompt=lambda _: "s3cret", secrets=secrets), 0)
        self.assertEqual(secrets.get("acme", "PRODUCT_CHECK_PASSWORD"), "s3cret")
        self.assertEqual(store_secret("acme", "not a name", prompt=lambda _: "x", secrets=secrets), 1)
        self.assertEqual(store_secret("acme", "EMPTY", prompt=lambda _: "", secrets=secrets), 1)

    def test_a_secret_without_a_terminal_is_refused_before_any_prompt(self):
        import io
        from unittest import mock
        from springer_harness.cli import store_secret
        from springer_harness.providers.secrets import MemorySecrets
        secrets = MemorySecrets()
        with mock.patch("sys.stdin", io.StringIO("")), mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(store_secret("acme", "PRODUCT_CHECK_PASSWORD", secrets=secrets), 1)
        self.assertIn("needs a terminal", err.getvalue())
        self.assertIsNone(secrets.get("acme", "PRODUCT_CHECK_PASSWORD"))


class OrchestratorTest(FakeBinCase):
    PLAN = {"done": False, "phase": "requirements", "next_phase": "direction", "rationale": "Start with the PRD.",
            "units": [{"key": "prd", "agent": "spgr-agent-product-manager", "expected_outcome": "a PRD",
                       "brief": "Read docs/brief.md.", "declared_paths": ["docs/"], "depends_on": [],
                       "risk_baseline": "L0", "model_tier": "opus"}], "gates": []}

    def setUp(self):
        super().setUp()
        self.project = self.root / "acme"
        (self.project / ".claude/agents").mkdir(parents=True)
        (self.project / ".claude/agents/spgr-agent-product-manager.md").write_text("---\n---\n")
        (self.project / "runs/acme-1").mkdir(parents=True)
        self.plan_file = self.root / "plan.json"
        os.environ["FAKE_PLAN"] = str(self.plan_file)
        self.planner = OrchestratorPlanner(self.project, "acme-1", "build", str(self.claude))

    def ask(self, snapshot=Snapshot(0, 0, 0, active=0)):
        self.assertIsNone(self.planner.next_batch(snapshot), "the first ask starts the call")
        deadline = time.time() + 10
        while time.time() < deadline:
            time.sleep(0.05)
            if not (self.planner._thread and self.planner._thread.is_alive()):
                return self.planner.next_batch(snapshot)
        self.fail("the plan call never finished")

    def test_the_plan_reads_decisions_as_the_answer_and_the_option_as_a_summary(self):
        artifacts = self.project / "runs/acme-1/artifacts"
        artifacts.mkdir(parents=True)
        decided = {"checkpoint_type": "direction-review", "decision_prompt": "Pick", "holds": [],
                   "response": {"option": "Accept all recommended", "authoritative": "decisions"},
                   "decisions": [{"decision_id": "ARCH", "prompt": "Which option?", "response": "OPT-1"}]}
        plain = {**decided, "response": {"option": "Use the second layout"}, "decisions": []}
        (artifacts / "G-0001.json").write_text(json.dumps({"content": decided}))
        (artifacts / "G-0002.json").write_text(json.dumps({"content": plain}))
        first, second = self.planner.state()["gates"]
        self.assertIn("summary only", first["answer_rule"])
        self.assertNotIn("answer_rule", second)

    def test_the_run_state_keeps_open_work_in_full_and_finished_work_short(self):
        """One run's plan prompt grew from 16k characters to 735k, nearly all of it
        finished units, approved merge gates, and every earlier rationale."""
        run = self.project / "runs/acme-1"
        (run / "artifacts").mkdir(parents=True)
        (run / "plan").mkdir(parents=True)

        def unit(n, state, **spec):
            folder = run / "units" / f"U-{n:04d}" / "sessions" / "S-0001"
            folder.mkdir(parents=True)
            (folder / "return.txt").write_text(f"return of {n}")
            (folder.parents[1] / "spec.json").write_text(json.dumps(
                {"unit_id": f"U-{n:04d}", "agent": "spgr-agent-backend-developer", "expected_outcome": "x" * 400, **spec}))
            (folder.parents[1] / "state.json").write_text(json.dumps({"state": state, "sessions": ["S-0001"]}))

        for n in range(1, 31):
            unit(n, "done")
        unit(31, "done", review_of="U-0030")
        unit(32, "gated")
        unit(33, "running", review_of="U-0032")
        answers = [{"option": "approve"}, {"option": "retry"}, {"option": "approve", "free_text": "split it next time"},
                   {"option": "approve", "rule_change": "low ^docs/"}, None]
        for n, response in enumerate(answers, 1):
            (run / "artifacts" / f"G-{n:04d}.json").write_text(json.dumps({"content": {
                "checkpoint_type": "pr-merge", "decision_prompt": f"gate {n}", "holds": [], "response": response}}))
        (run / "artifacts" / "E-0001.json").write_text("{}")
        (run / "artifacts" / "prd.json").write_text("{}")
        for n in range(1, 9):
            (run / "plan" / f"plan-{n:03d}.json").write_text(json.dumps({"output": {"rationale": f"why {n}"}}))
        state = self.planner.state()
        self.assertEqual([u["unit_id"] for u in state["units"]], ["U-0032", "U-0033"])
        self.assertEqual(state["units"][0]["return"], "return of 32")
        finished = state["finished_units"]
        self.assertEqual(len(finished), 30, "a finished review is left out")
        self.assertNotIn("return", finished[0])
        self.assertLess(len(finished[0]["expected_outcome"]), 200)
        self.assertEqual(finished[-1]["return"], "return of 30")
        self.assertEqual([g["prompt"] for g in state["gates"]], ["gate 3", "gate 4", "gate 5"])
        self.assertEqual(state["artifacts"], ["prd.json"])
        self.assertEqual(state["earlier_plans"], [f"why {n}" for n in range(4, 9)])

    def test_a_unit_joins_only_an_earlier_unit(self):
        lead = {**self.PLAN["units"][0], "key": "api"}
        self.plan_file.write_text(json.dumps({**self.PLAN, "units": [lead, {**lead, "key": "web", "joins": "api"}]}))
        self.assertEqual([u.joins for u in self.ask().units], [None, "api"])
        state = {"keys_used": {}}
        late = {"units": [{**lead, "key": "web", "joins": "api", "gating_commands": []}, {**lead, "gating_commands": []}]}
        self.assertIn("not an earlier unit's key", "; ".join(self.planner.problems(late, state)))

    def test_the_orchestrator_names_the_batch(self):
        self.plan_file.write_text(json.dumps(self.PLAN))
        batch = self.ask()
        self.assertEqual([(u.key, u.agent, u.model_tier) for u in batch.units],
                         [("prd", "spgr-agent-product-manager", "opus")])
        args = self.calls()[-1]["args"]
        self.assertNotIn("--agent", args, "an agent's tool list would hide the structured output tool")
        self.assertIn("--json-schema", args)
        self.assertTrue((self.project / "runs/acme-1/plan/plan-001.json").exists())
        self.assertFalse(self.planner.finished())

    def test_a_unit_names_the_stories_it_builds(self):
        unit = {**self.PLAN["units"][0], "story_ids": ["STORY-2026-001"]}
        self.plan_file.write_text(json.dumps({**self.PLAN, "units": [unit]}))
        self.assertEqual(self.ask().units[0].story_ids, ("STORY-2026-001",))
        self.plan_file.write_text(json.dumps(self.PLAN))

    def test_the_prompt_lets_work_stack_on_an_open_pr(self):
        from springer_harness.scheduler.orchestrator import PROMPT
        self.assertIn("depends_on its key", PROMPT)
        self.assertIn("starts from the open PR's branch", PROMPT)
        self.assertIn("sets joins to that unit's key", PROMPT)

    def test_the_prompt_routes_the_server_half_of_a_story_first(self):
        """Two stories went out as web-only units whose criteria needed a route and a column."""
        from springer_harness.scheduler.orchestrator import PROMPT
        self.assertIn("gets a backend unit first, and the client unit depends_on it", PROMPT)

    def test_nothing_is_asked_while_work_can_move(self):
        self.assertIsNone(self.planner.next_batch(Snapshot(1, 1, 0, active=1)))
        self.assertEqual(self.calls(), [])

    def test_an_empty_answer_is_not_asked_again_until_the_state_changes(self):
        self.plan_file.write_text(json.dumps({**self.PLAN, "units": []}))
        self.assertIsNone(self.ask())
        before = len(self.calls())
        self.assertIsNone(self.planner.next_batch(Snapshot(0, 0, 1, active=0)))
        time.sleep(0.2)
        self.assertEqual(len(self.calls()), before)

    def test_an_empty_answer_is_idle_and_names_its_plan(self):
        """An empty not-done plan left a run silent. The engine asks the person, once per plan."""
        self.plan_file.write_text(json.dumps({**self.PLAN, "units": []}))
        self.assertIsNone(self.ask())
        self.assertEqual(self.planner.idle(), "plan-001")
        self.plan_file.write_text(json.dumps({**self.PLAN, "units": [], "done": True}))
        (self.project / "runs/acme-1/plan/plan-001.json").write_text(json.dumps({"output": {"done": True}}))
        self.assertIsNone(self.planner.idle())

    def test_the_state_lists_the_open_backlog_stories(self):
        """A planner whose script to read the backlog was refused carried over an old reading
        and never routed two MVP features."""
        backlog = {"epics": [{"features": [
            {"feature_id": "FEAT-19", "mvp": True, "stories": [
                {"story_id": "STORY-2026-078", "title": "Candidate page", "unit_ids": []},
                {"story_id": "STORY-2026-077", "title": "Email", "closed": {"at": "x"}}]},
            {"feature_id": "F-DEFERRED", "mvp": True, "deferred": True, "stories": [
                {"story_id": "DEFERRED-1", "title": "Later"}]}]}]}
        (self.project / "runs/_backlog.json").write_text(json.dumps(backlog))
        stories = self.planner.state()["open_stories"]
        self.assertEqual([(s["story_id"], s["feature_id"], s["mvp"]) for s in stories],
                         [("STORY-2026-078", "FEAT-19", True), ("DEFERRED-1", "F-DEFERRED", False)])

    def test_the_planner_is_asked_with_a_backlog_that_just_landed(self):
        artifacts = self.project / "runs/acme-1/artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        (artifacts / "BACKLOG-0001.json").write_text(json.dumps({
            "artifact_type": "prioritized-backlog",
            "content": {"backlog": [{"story_id": "STORY-2026-002", "title": "Held export"}]}}))
        self.plan_file.write_text(json.dumps(self.PLAN))
        self.ask()
        self.assertIn("Held export", json.loads((self.project / "runs/acme-1/plan/plan-001.json").read_text())["prompt"])

    def test_a_batch_naming_an_unknown_agent_is_refused_and_logged(self):
        self.plan_file.write_text(json.dumps({**self.PLAN, "units": [{**self.PLAN["units"][0], "agent": "nobody"}]}))
        self.assertIsNone(self.ask())
        error = json.loads((self.project / "runs/acme-1/plan/error-001.json").read_text())
        self.assertIn("nobody is not an agent", error["error"])

    def test_a_build_unit_without_a_test_command_is_refused_and_the_next_ask_says_why(self):
        """The reference run's scaffold had no test runner, so its unit failed Check twice.
        The plan is refused instead, and the planner reads why when it is asked again."""
        (self.project / ".claude/agents/spgr-agent-frontend-developer.md").write_text("---\n---\n")
        build = {**self.PLAN["units"][0], "key": "skeleton", "agent": "spgr-agent-frontend-developer",
                 "gating_commands": [{"name": "build", "command": "npm run build", "kind": "check"}]}
        self.plan_file.write_text(json.dumps({**self.PLAN, "units": [build]}))
        self.assertIsNone(self.ask())
        error = json.loads((self.project / "runs/acme-1/plan/error-001.json").read_text())
        self.assertIn("names no test gating command", error["error"])
        fixed = {**build, "gating_commands": build["gating_commands"] + [
            {"name": "unit", "command": "npm test", "kind": "test"}]}
        self.plan_file.write_text(json.dumps({**self.PLAN, "units": [fixed]}))
        self.planner._error_at = 0
        batch = self.ask()
        self.assertEqual([g["name"] for g in batch.units[0].gating_commands], ["build", "unit"])
        prompt = " ".join(self.calls()[-1]["args"])
        self.assertIn("Your last answer was refused", prompt)
        self.assertIn("names no test gating command", prompt)

    def test_a_gating_command_needs_a_kebab_name_a_command_and_a_kind(self):
        for bad in ({"name": "Unit Tests", "command": "npm test", "kind": "test"},
                    {"name": "unit", "command": "", "kind": "test"},
                    {"name": "unit", "command": "npm test", "kind": "suite"}):
            with self.subTest(bad):
                output = {**self.PLAN, "units": [{**self.PLAN["units"][0], "gating_commands": [bad]}]}
                problems = self.planner.problems(output, {"keys_used": {}})
                self.assertTrue(any("gating command" in p for p in problems), problems)

    def test_a_batch_written_as_text_is_read_with_defaults(self):
        from springer_harness.providers.claude_code import json_from_text
        from springer_harness.scheduler.orchestrator import normalize
        text = 'Here:\n```json\n{"units": [{"key": "prd", "agent": "a", "brief": "b"}], "done": false}\n```\nPRD first.'
        found = normalize(json_from_text(text), text)
        self.assertEqual((found["phase"], found["rationale"], found["units"][0]["model_tier"]),
                         ("planning", "PRD first.", "sonnet"))

    def test_a_gate_may_name_work_not_planned_yet(self):
        gate = {"checkpoint_type": "direction-review", "prompt": "Pick a direction.", "holds": ["skeleton"],
                "options": [{"option": "accept", "consequence": "The skeleton is planned next."}]}
        self.plan_file.write_text(json.dumps({**self.PLAN, "units": [], "gates": [gate]}))
        batch = self.ask()
        self.assertEqual([(g.checkpoint_type, g.holds) for g in batch.gates], [("direction-review", ())])

    def test_done_with_no_units_finishes_the_run(self):
        self.plan_file.write_text(json.dumps({**self.PLAN, "done": True, "units": []}))
        self.ask()
        self.assertTrue(self.planner.finished())


class RestackTest(unittest.TestCase):
    """A stacked branch keeps only its own commits after its parent is squash-merged."""

    ENV = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.project = git_project(root / "acme")
        from springer_harness.scheduler.worktrees import Worktrees
        self.trees = Worktrees(root / "home", "acme", self.project)

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *self.ENV, *args], capture_output=True, text=True)

    def commit(self, cwd, files):
        for rel, text in files.items():
            (cwd / rel).write_text(text)
        self.git(cwd, "add", "-A")
        self.git(cwd, "commit", "-qm", "work")

    def test_a_rewritten_unit_branch_is_pushed_over_only_its_own_old_tip(self):
        """A build run wedged for 25 hours: a session rebased a unit branch after pushing it, and
        the PR push was a plain git push that origin refused as non-fast-forward."""
        from springer_harness.providers.github import _push_rewritten
        origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        self.git(self.project, "remote", "add", "origin", str(origin))
        branch = "unit/acme-1/U-0001"
        self.git(self.project, "checkout", "-qb", branch)
        self.commit(self.project, {"f.txt": "first\n"})
        self.assertEqual(self.git(self.project, "push", "-q", "origin", branch).returncode, 0)
        self.git(self.project, "commit", "-q", "--amend", "-m", "rewritten")
        self.assertNotEqual(self.git(self.project, "push", "-q", "origin", branch).returncode, 0)
        self.assertIsNone(_push_rewritten(self.project, "feat/x"), "only harness unit branches")
        self.assertEqual(_push_rewritten(self.project, branch).returncode, 0)
        local = self.git(self.project, "rev-parse", branch).stdout
        self.assertEqual(self.git(origin, "rev-parse", branch).stdout, local)
        other = Path(self.tmp.name) / "other"
        subprocess.run(["git", "clone", "-q", "-b", branch, str(origin), str(other)], check=True)
        self.commit(other, {"g.txt": "someone else\n"})
        self.git(other, "push", "-q", "origin", branch)
        self.git(self.project, "commit", "-q", "--amend", "-m", "again")
        self.assertIsNone(_push_rewritten(self.project, branch), "a tip this branch never held is kept")

    def test_a_push_sends_a_later_commit_to_the_branch_s_pull_request(self):
        from springer_harness.providers.github import GitHubSourceHost
        origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        self.git(self.project, "remote", "add", "origin", str(origin))
        branch = "unit/acme-1/U-0001"
        self.git(self.project, "checkout", "-qb", branch)
        self.commit(self.project, {"f.txt": "first\n"})
        host = GitHubSourceHost(lambda project: self.project)
        host.push("acme", branch)
        self.commit(self.project, {"f.txt": "the fix\n"})
        host.push("acme", branch)
        self.assertEqual(self.git(origin, "rev-parse", branch).stdout, self.git(self.project, "rev-parse", branch).stdout)

    def test_changed_paths_are_the_branch_s_diff_against_its_base(self):
        self.commit(self.project, {"f.txt": "a\n"})
        tree, _ = self.trees.claim("U-0001", "main")
        (tree / "packages" / "db" / "migrations").mkdir(parents=True)
        self.commit(tree, {"packages/db/migrations/0041.sql": "create\n"})
        self.commit(tree, {"app.ts": "fix\n"})
        self.assertEqual(sorted(self.trees.changed_paths("U-0001", "main")),
                         ["app.ts", "packages/db/migrations/0041.sql"])
        self.assertEqual(self.trees.changed_paths("U-0001", "no-such-base"), [])

    def test_the_declared_files_a_shell_less_session_wrote_are_committed_and_the_run_store_is_not(self):
        """An Auth consultation wrote its docs copy, could not commit it with no shell, and
        failed seven sessions in a row saying so."""
        self.commit(self.project, {"f.txt": "a\n"})
        tree, _ = self.trees.claim("U-0001", "main")
        (tree / "docs" / "c").mkdir(parents=True)
        (tree / "docs" / "c" / "auth.md").write_text("verdict\n")
        (tree / "notes.md").write_text("not declared\n")
        committed = self.trees.commit_declared("U-0001", ["runs/acme-1/artifacts/x.json", "docs/c/auth.md"], "docs: c")
        self.assertEqual(committed, ["docs/c/auth.md"])
        self.assertEqual(self.git(tree, "show", "--name-only", "--format=", "HEAD").stdout.split(), ["docs/c/auth.md"])
        self.assertIn("notes.md", self.git(tree, "status", "--porcelain").stdout, "an undeclared file is left alone")
        self.assertEqual(self.trees.commit_declared("U-0001", ["docs/c/auth.md"], "docs: c"), [], "nothing twice")

    def test_a_ruling_reaches_every_worktree_and_a_withdrawn_one_leaves(self):
        """The hook reads runs/_config-unlock.json from the session's own tree, and git
        does not carry the run store, so a ruling the human made once reached no unit."""
        self.commit(self.project, {"f.txt": "a\n"})
        rulings = self.project / "runs" / "_config-unlock.json"
        rulings.parent.mkdir(parents=True)
        rulings.write_text('{"paths": [{"path": "tsconfig.json", "reason": "ruled at G-0002"}]}')
        tree, _ = self.trees.claim("U-0001", "main")
        self.assertEqual((tree / "runs" / "_config-unlock.json").read_text(), rulings.read_text())
        rulings.write_text('{"paths": []}')
        tree, _ = self.trees.claim("U-0001", "main")
        self.assertEqual((tree / "runs" / "_config-unlock.json").read_text(), '{"paths": []}', "a retry reads the latest")
        rulings.unlink()
        tree, _ = self.trees.claim("U-0001", "main")
        self.assertFalse((tree / "runs" / "_config-unlock.json").exists())

    def test_a_worktree_gets_the_project_node_modules_when_the_lockfile_matches(self):
        """git carries no node_modules, so every session of a polish run either ran npm ci
        or failed its checks with tsc not found and was redispatched."""
        self.commit(self.project, {".gitignore": "node_modules/\n", "package-lock.json": '{"v": 1}\n'})
        (self.project / "node_modules" / ".bin").mkdir(parents=True)
        (self.project / "node_modules" / ".bin" / "tsc").write_text("#!/bin/sh\n")
        tree, _ = self.trees.claim("U-0001", "main")
        self.assertTrue((tree / "node_modules" / ".bin" / "tsc").is_file())
        self.assertFalse((tree / "node_modules").is_symlink(), "a copy the unit can change without touching the person's")
        self.assertEqual(self.git(tree, "status", "--porcelain").stdout, "")

    def test_a_hosted_project_s_worktree_gets_installs_and_env_from_the_person_s_checkout(self):
        """A hosted project runs in the daemon's own clone, which never had an install or
        a .env, so a polish unit's worktree had neither and could not lint, compile, or
        test, while the person's checkout had both."""
        self.commit(self.project, {".gitignore": "node_modules/\n.env\n", "package-lock.json": '{"v": 1}\n'})
        clone = Path(self.tmp.name) / "clone"
        subprocess.run(["git", "clone", "-q", str(self.project), str(clone)], check=True)
        (self.project / "node_modules" / ".bin").mkdir(parents=True)
        (self.project / "node_modules" / ".bin" / "tsc").write_text("#!/bin/sh\n")
        (self.project / ".env").write_text("API_URL=http://localhost\n")
        from springer_harness.scheduler.worktrees import Worktrees
        trees = Worktrees(Path(self.tmp.name) / "home2", "acme", clone, local=self.project)
        tree, _ = trees.claim("U-0001", "main")
        self.assertTrue((tree / "node_modules" / ".bin" / "tsc").is_file())
        self.assertEqual((tree / ".env").read_text(), "API_URL=http://localhost\n")
        self.assertFalse((clone / "node_modules").exists(), "the clone itself is left alone")

    def test_a_different_lockfile_leaves_the_install_to_the_session(self):
        self.commit(self.project, {".gitignore": "node_modules/\n", "package-lock.json": '{"v": 1}\n'})
        (self.project / "node_modules").mkdir()
        self.git(self.project, "switch", "-qc", "deps")
        self.commit(self.project, {"package-lock.json": '{"v": 2}\n'})
        self.git(self.project, "switch", "-q", "main")
        tree, _ = self.trees.claim("U-0001", "deps")
        self.assertFalse((tree / "node_modules").exists())

    def test_the_carried_rulings_never_keep_a_worktree_but_a_session_s_work_does(self):
        """Every reference-run worktree was kept because the rulings copy sat untracked in it."""
        self.commit(self.project, {"f.txt": "a\n"})
        rulings = self.project / "runs" / "_config-unlock.json"
        rulings.parent.mkdir(parents=True)
        rulings.write_text('{"paths": []}')
        tree, _ = self.trees.claim("U-0001", "main")
        self.assertIsNone(self.trees.release("U-0001"))
        self.assertFalse(tree.exists())
        tree, _ = self.trees.claim("U-0002", "main")
        (tree / "notes.txt").write_text("half done")
        self.assertIsNotNone(self.trees.release("U-0002"), "a session's loose work keeps its worktree")
        self.assertTrue(tree.exists())

    def test_a_merged_branch_is_deleted_here_and_on_origin(self):
        origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        self.git(self.project, "remote", "add", "origin", str(origin))
        self.git(self.project, "branch", "unit/U-0001")
        self.git(self.project, "push", "-q", "origin", "main", "unit/U-0001")
        self.assertEqual(self.trees.delete_branch("unit/U-0001"), ["unit/U-0001", "origin/unit/U-0001"])
        self.assertEqual(self.git(self.project, "ls-remote", "--heads", "origin", "unit/U-0001").stdout, "")
        self.assertEqual(self.trees.delete_branch("unit/U-0001"), [], "a second pass finds nothing")

    def test_the_default_branch_fast_forwards_from_origin_when_clean(self):
        origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.project), str(origin)], check=True)
        self.git(self.project, "remote", "add", "origin", str(origin))
        other = Path(self.tmp.name) / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        self.commit(other, {"pushed.txt": "from another machine\n"})
        self.git(other, "push", "-q", "origin", "main")
        (self.project / "README.md").write_text("edited\n")
        self.assertIn("uncommitted", self.trees.sync_default())
        self.git(self.project, "checkout", "-q", "--", "README.md")
        (self.project / "runs").mkdir(exist_ok=True)
        (self.project / "runs" / "loose.json").write_text("{}")
        self.assertIsNone(self.trees.sync_default(), "the run store does not block it")
        self.assertTrue((self.project / "pushed.txt").exists())

    def test_the_daemon_s_own_records_replay_onto_a_moved_origin(self):
        """A record commit made while a PR merged on GitHub left the clone's main ahead
        and behind for good: the push was refused, the fast-forward was refused, and
        every later run started from a base without the merged work."""
        origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.project), str(origin)], check=True)
        self.git(self.project, "remote", "add", "origin", str(origin))
        self.git(self.project, "fetch", "-q", "origin")
        other = Path(self.tmp.name) / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        self.commit(other, {"merged.txt": "a PR merged on the host\n"})
        self.git(other, "push", "-q", "origin", "main")
        (self.project / "runs").mkdir(exist_ok=True)
        (self.project / "runs" / "_reconcile.jsonl").write_text("{}\n")
        self.git(self.project, "add", "runs")
        self.git(self.project, "-c", "user.name=Springer", "-c", "user.email=springer@local",
                 "commit", "-qm", "chore(runs): reconcile")
        self.assertIsNone(self.trees.sync_default())
        self.assertTrue((self.project / "merged.txt").exists())
        self.git(self.project, "fetch", "-q", "origin")
        self.assertEqual(self.git(self.project, "rev-list", "--count", "main...origin/main").stdout.strip(), "0",
                         "the record is on origin and nothing is left behind")

    def test_a_person_s_unpushed_commit_is_never_replayed(self):
        origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.project), str(origin)], check=True)
        self.git(self.project, "remote", "add", "origin", str(origin))
        other = Path(self.tmp.name) / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        self.commit(other, {"merged.txt": "a PR merged on the host\n"})
        self.git(other, "push", "-q", "origin", "main")
        self.commit(self.project, {"mine.txt": "a person's local work\n"})
        before = self.git(self.project, "rev-parse", "HEAD").stdout
        self.assertIn("not the daemon's", self.trees.sync_default())
        self.assertEqual(self.git(self.project, "rev-parse", "HEAD").stdout, before)

    def test_each_run_names_its_own_branches_and_worktrees(self):
        """Unit ids restart at U-0001 in every run, and a later run's U-0001 shared the
        earlier run's branch and worktree."""
        from springer_harness.scheduler.worktrees import Worktrees
        root = Path(self.tmp.name)
        first = Worktrees(root / "home", "acme", self.project, "acme-1")
        second = Worktrees(root / "home", "acme", self.project, "acme-2")
        a, _ = first.claim("U-0001", "main")
        self.commit(a, {"one.txt": "first run\n"})
        b, _ = second.claim("U-0001", "main")
        self.assertNotEqual(a, b)
        self.assertEqual((first.branch("U-0001"), second.branch("U-0001")), ("unit/acme-1/U-0001", "unit/acme-2/U-0001"))
        self.assertFalse((b / "one.txt").exists(), "the second run starts from main, not the first run's branch")
        self.assertEqual(first.claimed(), ["U-0001"])

    @unittest.skipUnless(HAVE_JSONSCHEMA, "jsonschema not installed in this interpreter")
    def test_a_run_folder_links_the_project_venv(self):
        """validate.py looks for .venv in a worktree's parent, which is now the run folder."""
        from springer_harness.scheduler.worktrees import Worktrees
        trees = Worktrees(Path(self.tmp.name) / "home", "acme", self.project, "acme-1")
        (trees.base / ".venv" / "bin").mkdir(parents=True)
        (trees.base / ".venv" / "bin" / "python").symlink_to(sys.executable)
        self.assertIsNone(trees.ensure_venv())
        self.assertEqual((trees.root / ".venv").resolve(), (trees.base / ".venv").resolve())

    def test_a_run_begun_on_the_old_names_keeps_them(self):
        from springer_harness.daemon import _legacy_names
        units = self.project / "runs" / "acme-1" / "units" / "U-0001"
        units.mkdir(parents=True)
        (units / "state.json").write_text('{"pr": {"branch": "unit/U-0001"}}')
        self.assertTrue(_legacy_names(self.project, "acme-1"))
        self.assertFalse(_legacy_names(self.project, "acme-2"))

    def test_a_stacked_branch_merges_cleanly_after_its_parent_was_squashed(self):
        self.commit(self.project, {"f.txt": "a\nb\n"})
        parent, _ = self.trees.claim("U-0001", "main")
        self.commit(parent, {"f.txt": "A\nb\n"})
        child, _ = self.trees.claim("U-0002", "unit/U-0001")
        self.commit(child, {"f.txt": "A\nB\n", "g.txt": "child"})
        self.git(self.project, "merge", "--squash", "unit/U-0001")
        self.git(self.project, "commit", "-qm", "squash of U-0001")
        probe = self.git(self.project, "merge-tree", "--write-tree", "main", "unit/U-0002")
        self.assertNotEqual(probe.returncode, 0, "without a restack the squash conflicts")
        self.trees.release("U-0002")
        self.assertIsNone(self.trees.restack("unit/U-0002", "unit/U-0001", "main"))
        self.assertEqual(self.git(self.project, "merge", "--no-edit", "unit/U-0002").returncode, 0)
        self.assertEqual(((self.project / "f.txt").read_text(), (self.project / "g.txt").read_text()),
                         ("A\nB\n", "child"))
        self.assertEqual(self.trees.restack("unit/U-0002", "unit/U-0001", "main"), "nothing to restack")

    def test_a_stacked_branch_restacks_after_its_parent_moved_on_and_was_squashed(self):
        """A parent's builder merged main into its branch to clear a conflict after the
        child was cut from it. The parent's head was then no ancestor of the child's, the
        restack said nothing to restack, and the child's PR reached main carrying the
        parent's unsquashed commits: a 133-file diff, conflicting, gated L2 on paths the
        child never touched. The child's own commits start at the fork point."""
        self.commit(self.project, {"f.txt": "a\nb\n"})
        parent, _ = self.trees.claim("U-0001", "main")
        self.commit(parent, {"f.txt": "A\nb\n"})
        child, _ = self.trees.claim("U-0002", "unit/U-0001")
        self.commit(child, {"g.txt": "child"})
        self.commit(self.project, {"h.txt": "main moved"})
        self.git(parent, "merge", "--no-edit", "main")
        self.commit(parent, {"f.txt": "A2\nb\n"})
        self.git(self.project, "merge", "--squash", "unit/U-0001")
        self.git(self.project, "commit", "-qm", "squash of U-0001")
        self.trees.release("U-0002")
        self.assertIsNone(self.trees.restack("unit/U-0002", "unit/U-0001", "main"))
        own = self.git(self.project, "log", "--format=%s", "main..unit/U-0002").stdout.split()
        self.assertEqual(len(own), 1, "only the child's own commit is left past main")
        self.assertEqual(self.git(self.project, "diff", "--name-only", "main...unit/U-0002").stdout.split(),
                         ["g.txt"])
        self.assertEqual(self.trees.restack("unit/U-0002", "unit/U-0001", "main"), "nothing to restack")

    def test_a_restack_replays_only_the_branch_s_own_commits_not_the_base_it_merged_in(self):
        """A child's builder merged main in to clear a conflict. The rebase replayed main's
        commits from that merge against main's later version of the same file and
        conflicted, though the child's own five commits applied cleanly."""
        self.commit(self.project, {"f.txt": "a\n", "m.txt": "m1\n"})
        parent, _ = self.trees.claim("U-0001", "main")
        self.commit(parent, {"p.txt": "parent"})
        child, _ = self.trees.claim("U-0002", "unit/U-0001")
        self.commit(child, {"g.txt": "child"})
        self.commit(self.project, {"m.txt": "m2\n"})
        self.git(child, "merge", "--no-edit", "main")
        self.commit(child, {"g.txt": "child 2"})
        self.commit(self.project, {"m.txt": "m3\n"})
        self.git(self.project, "merge", "--squash", "unit/U-0001")
        self.git(self.project, "commit", "-qm", "squash of U-0001")
        self.trees.release("U-0002")
        self.assertIsNone(self.trees.restack("unit/U-0002", "unit/U-0001", "main"))
        self.assertEqual(self.git(self.project, "diff", "--name-only", "main...unit/U-0002").stdout.split(),
                         ["g.txt"])
        self.assertEqual(self.git(self.project, "show", "unit/U-0002:m.txt").stdout, "m3\n")

    def test_a_grandchild_restacks_to_its_own_commits_after_its_stack_was_squashed(self):
        """A stack of three. The first merged as a squash and the second was restacked onto
        main, rewriting it, while the third still carried the second's and the first's
        original commits. When the second merged, the third's restack said nothing to
        restack, and its PR reached main conflicting with both squashes."""
        self.commit(self.project, {"f.txt": "a\n"})
        first, _ = self.trees.claim("U-0001", "main")
        self.commit(first, {"f.txt": "first\n"})
        second, _ = self.trees.claim("U-0002", "unit/U-0001")
        self.commit(second, {"s.txt": "second\n"})
        third, _ = self.trees.claim("U-0003", "unit/U-0002")
        self.commit(third, {"t.txt": "third\n"})
        for unit in ("U-0001", "U-0002", "U-0003"):
            self.trees.release(unit)
        self.git(self.project, "merge", "--squash", "unit/U-0001")
        self.git(self.project, "commit", "-qm", "squash of U-0001")
        self.assertIsNone(self.trees.restack("unit/U-0002", "unit/U-0001", "main"))
        self.git(self.project, "merge", "--squash", "unit/U-0002")
        self.git(self.project, "commit", "-qm", "squash of U-0002")
        self.assertIsNone(self.trees.restack("unit/U-0003", "unit/U-0002", "main"))
        self.assertEqual(self.git(self.project, "diff", "--name-only", "main...unit/U-0003").stdout.split(),
                         ["t.txt"])
        self.assertEqual(self.git(self.project, "merge", "--no-edit", "unit/U-0003").returncode, 0)
        self.assertEqual(self.trees.restack("unit/U-0003", "unit/U-0002", "main"), "nothing to restack",
                         "a branch already on the base with only its own commits is left alone")

    def test_a_grandchild_follows_its_parent_s_restack_while_the_parent_is_still_open(self):
        """The first of three squash-merged and the second was restacked onto main. The
        third still sat on the second's old commits, so its PR against the second showed
        the first's files, and an L0 change gated at L2. Replayed onto the second's new
        head, its diff is its own."""
        self.commit(self.project, {"f.txt": "a\n"})
        first, _ = self.trees.claim("U-0001", "main")
        self.commit(first, {"auth.ts": "first\n"})
        second, _ = self.trees.claim("U-0002", "unit/U-0001")
        self.commit(second, {"s.txt": "second\n"})
        third, _ = self.trees.claim("U-0003", "unit/U-0002")
        self.commit(third, {"t.txt": "third\n"})
        for unit in ("U-0001", "U-0002", "U-0003"):
            self.trees.release(unit)
        self.commit(self.project, {"m.txt": "main moved\n"})
        self.git(self.project, "merge", "--squash", "unit/U-0001")
        self.git(self.project, "commit", "-qm", "squash of U-0001")
        self.assertIsNone(self.trees.restack("unit/U-0002", "unit/U-0001", "main"))
        self.assertIn("auth.ts", self.git(self.project, "diff", "--name-only",
                                          "unit/U-0002...unit/U-0003").stdout.split(), "stranded before")
        self.assertIsNone(self.trees.restack("unit/U-0003", "unit/U-0002", "unit/U-0002"))
        self.assertEqual(self.git(self.project, "diff", "--name-only", "unit/U-0002...unit/U-0003").stdout.split(),
                         ["t.txt"])
        self.assertEqual(self.trees.restack("unit/U-0003", "unit/U-0002", "unit/U-0002"), "nothing to restack")

    def test_a_restack_that_conflicts_leaves_the_branch_where_it_was(self):
        self.commit(self.project, {"f.txt": "a\n"})
        parent, _ = self.trees.claim("U-0001", "main")
        self.commit(parent, {"f.txt": "parent\n"})
        child, _ = self.trees.claim("U-0002", "unit/U-0001")
        self.commit(child, {"f.txt": "child\n"})
        self.commit(self.project, {"f.txt": "main moved\n"})
        before = self.git(self.project, "rev-parse", "unit/U-0002").stdout
        self.trees.release("U-0002")
        self.assertIn("CONFLICT", self.trees.restack("unit/U-0002", "unit/U-0001", "main"))
        self.assertEqual(self.git(self.project, "rev-parse", "unit/U-0002").stdout, before)
        self.assertEqual([p.name for p in self.trees.root.iterdir() if p.name.startswith("_restack")], [])


class LocalHostTest(unittest.TestCase):
    """The default source host: changes merge off the project checkout, then main is pushed."""

    ENV = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project = git_project(self.root / "acme")
        from springer_harness.providers.local import LocalSourceHost
        from springer_harness.scheduler.worktrees import Worktrees
        self.host = LocalSourceHost(lambda slug: self.project, self.root / "home" / "changes")
        self.trees = Worktrees(self.root / "home", "acme", self.project)

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *self.ENV, *args], capture_output=True, text=True)

    def unit(self, unit_id, files, base="main"):
        path, branch = self.trees.claim(unit_id, base)
        for rel, text in files.items():
            (path / rel).write_text(text)
        self.git(path, "add", "-A")
        self.git(path, "commit", "-qm", f"{unit_id} work")
        return branch

    def test_a_change_merges_with_a_merge_commit_and_main_is_pushed(self):
        remote = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        self.git(self.project, "remote", "add", "origin", str(remote))
        branch = self.unit("U-0001", {"app.ts": "one"})
        number = self.host.open("acme", branch, "main", "the counter")
        self.assertEqual(self.host.open("acme", branch, "main"), number, "a retry reuses its change")
        self.assertIn("app.ts", self.host.diff("acme", number))
        self.assertEqual(self.host.mergeable("acme", number), "mergeable")
        sha = self.host.merge("acme", number)
        self.assertEqual(self.host.pr_state("acme", number), "merged")
        parents = self.git(self.project, "rev-list", "--parents", "-n", "1", sha).stdout.split()
        self.assertEqual(len(parents), 3, "a merge commit has two parents")
        self.assertEqual(self.git(remote, "rev-parse", "main").stdout.strip(), sha)

    def test_a_stacked_change_merges_after_its_parent_with_no_restack(self):
        parent = self.unit("U-0001", {"f.txt": "A\nb\n"})
        child = self.unit("U-0002", {"f.txt": "A\nB\n"}, base=parent)
        first, second = self.host.open("acme", parent, "main"), self.host.open("acme", child, parent)
        self.host.merge("acme", first)
        self.host.retarget("acme", second, "main")
        self.assertEqual(self.host.mergeable("acme", second), "mergeable")
        self.host.merge("acme", second)
        self.assertEqual((self.project / "f.txt").read_text(), "A\nB\n")

    def test_a_conflict_is_refused_and_leaves_main_alone(self):
        from springer_harness.providers.local import LocalMergeError
        branch = self.unit("U-0001", {"f.txt": "unit"})
        (self.project / "f.txt").write_text("main")
        self.git(self.project, "add", "-A")
        self.git(self.project, "commit", "-qm", "main moved")
        number = self.host.open("acme", branch, "main")
        self.assertEqual(self.host.mergeable("acme", number), "conflicting")
        before = self.git(self.project, "rev-parse", "HEAD").stdout
        with self.assertRaises(LocalMergeError):
            self.host.merge("acme", number)
        self.assertEqual(self.git(self.project, "rev-parse", "HEAD").stdout, before)
        self.assertEqual(self.git(self.project, "status", "--porcelain").stdout, "")

    def test_a_persons_unrelated_edit_does_not_refuse_the_merge_and_is_kept(self):
        """The reference run's merges were refused for a modified run log and an
        uncommitted brief. The merge is made off the checkout, and git keeps the edit."""
        branch = self.unit("U-0001", {"app.ts": "one"})
        number = self.host.open("acme", branch, "main")
        (self.project / "notes.md").write_text("a person's edit")
        sha = self.host.merge("acme", number)
        self.assertEqual(self.git(self.project, "rev-parse", "HEAD").stdout.strip(), sha)
        self.assertEqual((self.project / "app.ts").read_text(), "one")
        self.assertEqual((self.project / "notes.md").read_text(), "a person's edit")
        self.assertEqual(self.git(self.project, "status", "--porcelain").stdout, "?? notes.md\n")

    def test_an_edit_the_merge_would_overwrite_is_refused_and_kept(self):
        from springer_harness.providers.local import LocalMergeError
        (self.project / "app.ts").write_text("zero")
        self.git(self.project, "add", "-A")
        self.git(self.project, "commit", "-qm", "app")
        branch = self.unit("U-0001", {"app.ts": "one"})
        number = self.host.open("acme", branch, "main")
        before = self.git(self.project, "rev-parse", "HEAD").stdout
        (self.project / "app.ts").write_text("a person's edit")
        with self.assertRaisesRegex(LocalMergeError, "overwrite uncommitted work"):
            self.host.merge("acme", number)
        self.assertEqual(self.git(self.project, "rev-parse", "HEAD").stdout, before)
        self.assertEqual((self.project / "app.ts").read_text(), "a person's edit")

    def test_a_checkout_on_another_branch_does_not_refuse_the_merge(self):
        branch = self.unit("U-0001", {"app.ts": "one"})
        number = self.host.open("acme", branch, "main")
        self.git(self.project, "checkout", "-q", "-b", "experiment")
        sha = self.host.merge("acme", number)
        self.assertEqual(self.git(self.project, "rev-parse", "main").stdout.strip(), sha)
        self.assertEqual(self.git(self.project, "symbolic-ref", "--short", "HEAD").stdout.strip(), "experiment")
        self.assertFalse((self.project / "app.ts").exists(), "the person's checkout is not touched")

    def test_the_session_contract_follows_the_source_host(self):
        from springer_harness.providers.claude_code import PR_STEPS
        self.assertIn("Do not push", PR_STEPS["local"])
        self.assertIn("Do not push", PR_STEPS["joins"])
        self.assertIn("spgr-create-pr", PR_STEPS["github"])
        self.assertIn("Do not push", PR_STEPS["bitbucket"])


class GitHubTest(FakeBinCase):
    def test_merge_reads_the_sha_and_retarget_and_state_go_through_gh(self):
        project = git_project(self.root / "acme")
        host = GitHubSourceHost(lambda slug: project)
        self.assertEqual(host.merge("acme", 7), "abc123")
        self.assertEqual(host.pr_state("acme", 7), "merged")
        self.assertEqual(host.mergeable("acme", 7), "conflicting")
        host.retarget("acme", 8, "main")
        calls = [c for c in self.calls() if isinstance(c, list)]
        self.assertIn(["pr", "merge", "7", "--squash"], calls)
        self.assertIn(["pr", "edit", "8", "--base", "main"], calls)

    def test_a_conflict_a_local_merge_does_not_confirm_waits_then_stands(self):
        """PR 244 read CONFLICTING ten seconds after a restack whose local merge was
        clean, and its builder was sent a conflict that did not exist."""
        origin = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        project = git_project(self.root / "acme")
        git = lambda *a: subprocess.run(["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@t",
                                         "-c", "commit.gpgsign=false", *a], check=True, capture_output=True)
        git("remote", "add", "origin", str(origin))
        for branch, name, body in (("clean", "new.md", "new\n"), ("clash", "README.md", "theirs\n")):
            git("checkout", "-q", "-b", branch, "main")
            (project / name).write_text(body)
            git("add", name)
            git("commit", "-qm", branch)
            git("checkout", "-q", "main")
        (project / "README.md").write_text("ours\n")
        git("commit", "-qam", "main moved")
        git("push", "-q", "origin", "main", "clean", "clash")
        host = GitHubSourceHost(lambda slug: project)
        os.environ.update(FAKE_BASE="main", FAKE_HEAD="clash")
        self.assertEqual(host.mergeable("acme", 7), "conflicting", "a real conflict is reported at once")
        os.environ["FAKE_HEAD"] = "clean"
        self.assertEqual(host.mergeable("acme", 7), "unknown", "GitHub is still recomputing")
        from springer_harness.providers import github
        with mock.patch.object(github.time, "monotonic", return_value=time.monotonic() + github.STALE_CONFLICT_GRACE + 1):
            self.assertEqual(host.mergeable("acme", 7), "conflicting", "after the grace GitHub's word stands")

    def test_reopen_closes_and_reopens_the_pr(self):
        host = GitHubSourceHost(lambda slug: self.root)
        host.reopen("acme", 9)
        calls = [c for c in self.calls() if isinstance(c, list)]
        self.assertEqual(calls[-2:], [["pr", "close", "9"], ["pr", "reopen", "9"]])


    def test_a_draft_pr_is_marked_ready_before_it_merges(self):
        """An approved PR the builder opened as draft refused to merge and opened a
        gate that a retry session could not clear."""
        from springer_harness.providers import github
        project = git_project(self.root / "acme")
        host = GitHubSourceHost(lambda slug: project)
        calls = []

        def run(cmd, cwd, timeout=120):
            calls.append(cmd[1:])
            if "isDraft" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"isDraft": True}), "")
            if "mergeCommit" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"mergeCommit": {"oid": "abc"}}), "")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(github, "_run", side_effect=run), mock.patch.object(host, "sync"):
            self.assertEqual(host.merge("acme", 7), "abc")
        self.assertLess(calls.index(["pr", "ready", "7"]), calls.index(["pr", "merge", "7", "--squash"]))

    def test_a_failed_run_s_log_is_read_and_its_failed_jobs_rerun_once_per_run(self):
        project = git_project(self.root / "acme")
        host = GitHubSourceHost(lambda slug: project)
        self.assertIn("Reached heap limit", host.failure_log("acme", 7))
        self.assertEqual(host.rerun("acme", 7), ["451"])
        calls = [c for c in self.calls() if isinstance(c, list)]
        self.assertIn(["run", "view", "451", "--log-failed"], calls)
        self.assertIn(["run", "rerun", "451", "--failed"], calls)
        self.assertNotIn(["run", "rerun", "452", "--failed"], calls)

    def test_a_failure_while_other_checks_run_waits_for_the_run_to_finish(self):
        """GitHub serves a failed log only once the run is over, so a failure read
        mid-run reached the builder with no log."""
        from springer_harness.providers import github
        project = git_project(self.root / "acme")
        host = GitHubSourceHost(lambda slug: project)
        out = json.dumps([{"name": "build", "bucket": "fail"}, {"name": "acceptance", "bucket": "pending"}])
        with mock.patch.object(github, "_run", return_value=subprocess.CompletedProcess([], 0, out, "")):
            status, detail = host.checks("acme", 7)
        self.assertEqual(status, "pending")
        self.assertIn("failed: build", detail)

    def test_a_job_that_failed_with_every_step_green_reads_as_a_runner_fault(self):
        from springer_harness.providers import github
        from springer_harness.scheduler.engine import INFRA_FAILURE
        project = git_project(self.root / "acme")
        host = GitHubSourceHost(lambda slug: project)
        jobs = {"jobs": [{"name": "build", "conclusion": "failure",
                          "steps": [{"name": "Lint", "conclusion": "success"}]},
                         {"name": "acceptance", "conclusion": "success", "steps": []}]}

        def run(cmd, cwd):
            if cmd[:3] == ["gh", "pr", "checks"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(
                    [{"bucket": "fail", "link": "https://github.com/o/r/actions/runs/9/job/1"}]), "")
            if "--json" in cmd and "jobs" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(jobs), "")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(github, "_run", side_effect=run):
            log = host.failure_log("acme", 7)
        self.assertIn("build: the job failed with every step green", log)
        self.assertTrue(INFRA_FAILURE.search(log))

    def test_a_failed_tool_install_step_is_the_runner_s_and_a_dependency_install_is_not(self):
        """An image scan failed at Install Grype, a download, before any image was read,
        and would have cost the builder a retry it could not use."""
        from springer_harness.providers import github
        from springer_harness.scheduler.engine import INFRA_FAILURE
        project = git_project(self.root / "acme")
        host = GitHubSourceHost(lambda slug: project)
        jobs = {"jobs": [{"name": "worker image", "conclusion": "failure",
                          "steps": [{"name": "Build worker image", "conclusion": "success"},
                                    {"name": "Install Grype", "conclusion": "failure"},
                                    {"name": "Grype gate", "conclusion": "skipped"}]},
                         {"name": "build", "conclusion": "failure",
                          "steps": [{"name": "Install dependencies", "conclusion": "failure"}]},
                         {"name": "lint", "conclusion": "failure",
                          "steps": [{"name": "Lint", "conclusion": "failure"}]}]}

        def run(cmd, cwd):
            if cmd[:3] == ["gh", "pr", "checks"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(
                    [{"bucket": "fail", "link": "https://github.com/o/r/actions/runs/9/job/1"}]), "")
            if "--json" in cmd and "jobs" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(jobs), "")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(github, "_run", side_effect=run):
            log = host.failure_log("acme", 7)
        self.assertIn("worker image: a tool install step failed before anything was checked (Install Grype)", log)
        self.assertNotIn("build: a tool install", log, "the project's own install can fail on the change")
        self.assertNotIn("lint: ", log.split("Install Grype")[0])
        self.assertTrue(INFRA_FAILURE.search(log))

    def test_a_label_is_created_and_added_to_the_pr(self):
        project = git_project(self.root / "acme")
        GitHubSourceHost(lambda slug: project).label("acme", 7, "springer:hosted-ci")
        calls = [c for c in self.calls() if isinstance(c, list)]
        self.assertTrue(any(c[:3] == ["label", "create", "springer:hosted-ci"] for c in calls))
        self.assertIn(["pr", "edit", "7", "--add-label", "springer:hosted-ci"], calls)


class SetupTest(FakeBinCase):
    def test_doctor_passes_with_a_subscription_login_and_names_the_api_key(self):
        found = {f.name: f for f in setup.checks(dict(setup.DEFAULTS))}
        self.assertTrue(found["claude login"].ok)
        self.assertIn("subscription", found["claude login"].detail)
        self.assertIn("still run on the subscription", found["api key"].detail)
        self.assertTrue(found["gh login"].ok)

    def test_an_api_key_login_fails_the_check(self):
        os.environ["FAKE_AUTH"] = "api_key"
        self.addCleanup(os.environ.pop, "FAKE_AUTH", None)
        found = {f.name: f for f in setup.checks(dict(setup.DEFAULTS))}
        self.assertFalse(found["claude login"].ok)

    def test_onboard_saves_the_config_and_a_daemon_reads_it(self):
        home = self.root / "home"
        with mock.patch("springer_harness.cli.ensure_daemon", return_value={"port": 1}), \
                mock.patch("springer_harness.cli.stop_daemon"):
            self.assertEqual(setup.onboard(home, assume_yes=True), 0)
        self.assertEqual(setup.load_config(home)["provider"], "claude-code")
        from springer_harness.cli import build_daemon
        daemon = build_daemon(home)
        self.assertEqual((daemon.provider.name, daemon.source_host.name), ("claude-code", "github"))

    def test_without_onboarding_the_daemon_runs_the_mock(self):
        from springer_harness.cli import build_daemon
        self.assertEqual(build_daemon(self.root / "fresh").provider.name, "mock")

    def test_doctor_removes_a_stale_daemon_record(self):
        home = self.root / "home"
        home.mkdir()
        (home / "daemon.json").write_text(json.dumps({"port": 1, "pid": 999999}))
        self.assertEqual(setup.repair(home, {}), ["removed a stale daemon record"])

    def test_doctor_names_a_hosted_project_without_a_clone(self):
        home = self.root / "home"
        hosted = {"path": str(self.root / "acme"), "settings": {"source_host": "github"}}
        found = setup.check_clones(home, {"acme": hosted, "local": {"path": "/x", "settings": {}}})
        self.assertEqual([(f.name, f.ok, f.required) for f in found], [("clone acme", False, False)])
        clone = self.root / "clone"
        (clone / ".git").mkdir(parents=True)
        found = setup.check_clones(home, {"acme": {**hosted, "clone": str(clone)}})
        self.assertEqual([(f.name, f.ok, f.detail) for f in found], [("clone acme", True, str(clone))])


if __name__ == "__main__":
    unittest.main()


class ReviewPackageTest(unittest.TestCase):
    """The daemon cuts the reviewer's package and checks its tag dispositions."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = git_project(Path(self.tmp.name) / "acme")
        script = self.project / ".claude/skills/spgr-run-harness/scripts/review-package.py"
        script.parent.mkdir(parents=True)
        shutil.copy(REPO / "runtime/skills/spgr-run-harness/scripts/review-package.py", script)
        env = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(self.project), "checkout", "-qb", "unit/U-0001"], check=True)
        (self.project / "eslint.config.js").write_text("export default [];\n")
        subprocess.run(["git", "-C", str(self.project), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.project), *env, "commit", "-qm", "loosen lint"], check=True)

    def test_the_package_is_cut_and_a_skipped_tag_is_refused(self):
        from springer_harness.check import review
        out = Path(self.tmp.name) / "U-0002" / "review" / "package.md"
        self.assertIsNone(review.cut_package(self.project, "main", "unit/U-0001", out))
        self.assertIn("eslint.config.js", out.read_text())
        tags = Path(str(out) + ".tags.json")
        self.assertTrue(tags.exists())
        code_review = Path(self.tmp.name) / "code-review.json"
        code_review.write_text(json.dumps({"content": {"gate_tags": []}}))
        self.assertIsNotNone(review.dispositions(self.project, tags, code_review), "an unanswered tag fails")
        self.assertIsNotNone(review.dispositions(self.project, tags, None), "no artifact cannot be checked")

    def test_a_range_that_does_not_exist_is_reported(self):
        from springer_harness.check import review
        self.assertIsNotNone(review.cut_package(self.project, "main", "unit/U-9999", Path(self.tmp.name) / "p.md"))


class IntegrateTest(unittest.TestCase):
    """An artifact unit's branch lands on the default branch, merged off the main checkout."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.project = git_project(root / "acme")
        from springer_harness.scheduler.worktrees import Worktrees
        self.trees = Worktrees(root / "home", "acme", self.project)
        self.path, _ = self.trees.claim("U-0001", "main")

    def commit(self, rel, text):
        (self.path / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.path / rel).write_text(text)
        env = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(self.path), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.path), *env, "commit", "-qm", "unit work"], check=True)

    def test_docs_land_and_an_identical_run_store_copy_does_not_block(self):
        self.commit("docs/prd.md", "PRD")
        self.commit("runs/acme-1/artifacts/prd.json", "{}")
        (self.project / "runs/acme-1/artifacts").mkdir(parents=True)
        (self.project / "runs/acme-1/artifacts/prd.json").write_text("{}")
        self.assertIsNone(self.trees.integrate("U-0001"))
        self.assertEqual((self.project / "docs/prd.md").read_text(), "PRD")

    def test_a_differing_untracked_copy_is_never_overwritten(self):
        self.commit("runs/acme-1/artifacts/prd.json", "{}")
        (self.project / "runs/acme-1/artifacts").mkdir(parents=True)
        (self.project / "runs/acme-1/artifacts/prd.json").write_text('{"newer": true}')
        self.assertIn("would be overwritten", self.trees.integrate("U-0001"))
        self.assertEqual((self.project / "runs/acme-1/artifacts/prd.json").read_text(), '{"newer": true}')

    def test_a_dirty_checkout_does_not_refuse_an_integration(self):
        self.commit("docs/prd.md", "PRD")
        (self.project / "notes.md").write_text("a person's edit")
        self.assertIsNone(self.trees.integrate("U-0001"))
        self.assertEqual((self.project / "docs/prd.md").read_text(), "PRD")
        self.assertEqual((self.project / "notes.md").read_text(), "a person's edit")
        self.assertEqual(self.trees.claimed(), ["U-0001"], "the merge scratch tree is gone")

    def test_only_unit_worktrees_count_as_claimed(self):
        (self.trees.root / ".venv").mkdir()
        self.assertEqual(self.trees.claimed(), ["U-0001"])

    def test_code_paths_name_what_is_not_an_artifact(self):
        self.commit("docs/prd.md", "PRD")
        self.commit("design/variants-1/a.html", "<p>")
        self.assertEqual(self.trees.code_paths("U-0001"), [])
        self.commit("src/Hero.tsx", "export {}")
        self.assertEqual(self.trees.code_paths("U-0001"), ["src/Hero.tsx"])

    def test_nothing_committed_is_nothing_to_integrate(self):
        self.assertEqual(self.trees.integrate("U-0001"), "nothing to integrate")

    def test_two_units_that_both_wrote_the_docs_index_merge_it(self):
        index = "# Project documentation\n\nCopies of runs/.\n\n## {h}\n\n- [{a}]({a}.md)\n"
        self.commit("docs/README.md", index.format(h="Product", a="brief"))
        other, _ = self.trees.claim("U-0002", "main")
        (other / "docs").mkdir()
        (other / "docs/README.md").write_text(index.format(h="Design", a="directions"))
        env = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(other), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(other), *env, "commit", "-qm", "other"], check=True)
        self.assertIsNone(self.trees.integrate("U-0001"))
        self.assertIsNone(self.trees.integrate("U-0002"))
        merged = (self.project / "docs/README.md").read_text()
        self.assertEqual(merged, "# Project documentation\n\nCopies of runs/.\n\n## Product\n\n- [brief](brief.md)\n\n"
                                 "## Design\n\n- [directions](directions.md)\n")
        status = subprocess.run(["git", "-C", str(self.project), "status", "--porcelain"], capture_output=True, text=True)
        self.assertEqual(status.stdout, "")

    def test_a_conflict_beyond_the_docs_index_is_refused(self):
        self.commit("docs/prd.md", "one")
        other, _ = self.trees.claim("U-0002", "main")
        (other / "docs").mkdir()
        (other / "docs/prd.md").write_text("two")
        env = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(other), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(other), *env, "commit", "-qm", "other"], check=True)
        self.assertIsNone(self.trees.integrate("U-0001"))
        self.assertIn("CONFLICT", self.trees.integrate("U-0002"))
        self.assertEqual((self.project / "docs/prd.md").read_text(), "one")
