"""The Bitbucket source host against a fake API and a real git origin, its setup command,
and the settings that opt a project into it."""

import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "harness"))

from springer_harness import bitbucket_setup, setup  # noqa: E402
from springer_harness.daemon import settings_from  # noqa: E402
from springer_harness.providers import bitbucket  # noqa: E402
from springer_harness.providers.bitbucket import BitbucketError, BitbucketSourceHost, parse_origin  # noqa: E402
from springer_harness.providers.git_remote import NO_CHECKS  # noqa: E402
from springer_harness.providers.secrets import MemorySecrets  # noqa: E402

IDENTITY = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
TOKEN = "a-token"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *IDENTITY, *args], capture_output=True, text=True, check=True).stdout.strip()


class FakeBitbucket:
    """Just the endpoints the host calls, holding the state a test scripts."""

    def __init__(self, origin):
        self.origin = origin
        self.calls, self.prs, self.statuses, self.pipelines = [], {}, [], []
        self.steps, self.logs, self.started = {}, {}, []
        self.merge_reply, self.tasks, self.repos = None, [], {"shop": {"mainbranch": {"name": "main"}}}
        self.status = None  # answer every call with this status

    def tip(self, branch):
        return git(self.origin, "rev-parse", branch)

    def view(self, pr):
        ends = {end: {"branch": {"name": pr[end]}, "commit": {"hash": pr.get("lag") or self.tip(pr[end])[:12]}}
                for end in ("source", "destination")}
        return {**pr, **ends, "links": {"html": {"href": f"https://bitbucket.org/acme/shop/pull-requests/{pr['id']}"}}}

    def land(self, pr):
        work = self.origin.parent / f"land-{pr['id']}"
        git(self.origin.parent, "clone", "-q", str(self.origin), str(work))
        git(work, "merge", "-q", "--squash", f"origin/{pr['source']}")
        git(work, "commit", "-qm", pr["message"])
        git(work, "push", "-q", "origin", "HEAD:main")
        pr.update(state="MERGED", merge_commit={"hash": git(work, "rev-parse", "HEAD")[:12]})
        return self.view(pr)

    def __call__(self, request):
        path = request.url.path.removeprefix("/2.0/repositories/acme/")
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        if self.status:
            return httpx.Response(self.status, json={"error": {"message": "no"}})
        repo, _, rest = path.partition("/")
        if not rest:
            if request.method == "POST":
                self.repos[repo] = {}
            return httpx.Response(200, json=self.repos[repo]) if repo in self.repos else httpx.Response(404, json={})
        if rest == "pullrequests":
            if request.method == "POST":
                number = len(self.prs) + 1
                self.prs[number] = {"id": number, "state": "OPEN", "title": body["title"], "description": body["description"],
                                    "source": body["source"]["branch"]["name"], "reviewers": [{"uuid": "{r}"}],
                                    "destination": body["destination"]["branch"]["name"]}
                return httpx.Response(201, json=self.view(self.prs[number]))
            branch = re.search(r'source\.branch\.name="([^"]+)"', request.url.params["q"]).group(1)
            return httpx.Response(200, json={"values": [self.view(p) for p in self.prs.values()
                                                        if p["source"] == branch and p["state"] == "OPEN"]})
        if match := re.fullmatch(r"pullrequests/(\d+)", rest):
            pr = self.prs[int(match.group(1))]
            if request.method == "PUT":
                pr.update({k: v for k, v in body.items() if k != "destination"})
                if "destination" in body:
                    pr["destination"] = body["destination"]["branch"]["name"]
            return httpx.Response(200, json=self.view(pr))
        if match := re.fullmatch(r"pullrequests/(\d+)/merge", rest):
            pr = self.prs[int(match.group(1))]
            if pr.get("draft"):
                return httpx.Response(400, json={"error": {"message": "a draft cannot merge"}})
            pr["message"] = body["message"]
            return self.merge_reply or httpx.Response(200, json=self.land(pr))
        if "/merge/task-status/" in rest:
            return httpx.Response(200, json=self.tasks.pop(0)() if self.tasks else {"task_status": "PENDING"})
        if re.fullmatch(r"commit/[0-9a-f]{40}/statuses", rest):
            return httpx.Response(200, json={"values": self.statuses})
        if rest == "pipelines":
            if request.method == "POST":
                self.started.append(body["target"])
                return httpx.Response(201, json={"build_number": 100 + len(self.started)})
            return httpx.Response(200, json={"values": self.pipelines})
        if match := re.fullmatch(r"pipelines/([^/]+)/steps", rest):
            return httpx.Response(200, json={"values": self.steps.get(match.group(1), [])})
        if match := re.fullmatch(r"pipelines/[^/]+/steps/([^/]+)/log", rest):
            found = self.logs.get(match.group(1))
            return httpx.Response(200, text=found) if found else httpx.Response(404, json={})
        raise AssertionError(f"unexpected call {request.method} {path}")


def status(state, number=None, name="build"):
    url = f"https://bitbucket.org/acme/shop/addon/pipelines/home#!/results/{number}" if number else "https://ci.example/1"
    return {"key": name, "name": name, "state": state, "url": url}


def pipeline(number, result, **target):
    state = {"name": "COMPLETED", "result": {"name": result}} if result else {"name": "IN_PROGRESS"}
    return {"uuid": f"p{number}", "build_number": number, "state": state,
            "target": target or {"type": "pipeline_ref_target", "ref_type": "branch", "ref_name": "unit/U-0001"}}


class BitbucketCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.origin, self.project = self.root / "origin.git", self.root / "shop"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.project)], check=True, capture_output=True)
        git(self.project, "checkout", "-qB", "main")
        self.commit("app.txt", "one\n")
        git(self.project, "push", "-q", "-u", "origin", "main")
        self.fake, self.time = FakeBitbucket(self.origin), 1000.0
        patched = mock.patch.object(bitbucket, "origin_of", return_value="git@bitbucket.org:acme/shop.git")
        self.origin_of = patched.start()
        self.addCleanup(patched.stop)
        self.host = BitbucketSourceHost(lambda slug: self.project, lambda: {"workspace": "acme", "project_key": "WEB"},
                                        lambda: TOKEN, httpx.MockTransport(self.fake), sleep=lambda s: None,
                                        clock=lambda: self.time)

    def commit(self, name, text):
        (self.project / name).write_text(text)
        git(self.project, "add", "-A")
        git(self.project, "commit", "-qm", f"change {name}")

    def opened(self, name="feature.txt", text="new\n"):
        git(self.project, "checkout", "-qb", "unit/U-0001")
        self.commit(name, text)
        git(self.project, "checkout", "-q", "main")
        return self.host.open("shop", "unit/U-0001", "main", "Add the feature")

    def count(self, method, pattern):
        return sum(1 for m, p, _ in self.fake.calls if m == method and re.search(pattern, p))


class PullRequestTest(BitbucketCase):
    def test_open_pushes_the_branch_and_a_retry_reuses_the_pull_request(self):
        number = self.opened()
        self.assertEqual(self.fake.tip("unit/U-0001"), git(self.project, "rev-parse", "unit/U-0001"))
        self.assertEqual(self.host.open("shop", "unit/U-0001", "main"), number)
        self.assertEqual(self.count("POST", "pullrequests$"), 1)

    def test_merge_squashes_marks_a_draft_ready_and_returns_the_full_sha(self):
        number = self.opened()
        self.fake.prs[number]["draft"] = True
        sha = self.host.merge("shop", number)
        self.assertEqual(sha, self.fake.tip("main"))
        self.assertEqual(git(self.project, "rev-parse", "main"), sha, "the checkout follows the merge")
        self.assertEqual(git(self.project, "log", "-1", "--format=%s"), "Add the feature (#1)")
        self.assertEqual(self.host.pr_state("shop", number), "merged")
        self.assertEqual([b["merge_strategy"] for m, p, b in self.fake.calls if p.endswith("/merge")], ["squash"])

    def test_a_merge_taken_on_as_a_task_is_followed_to_its_end(self):
        number = self.opened()
        self.fake.merge_reply = httpx.Response(202, headers={
            "Location": f"{bitbucket.API}/repositories/acme/shop/pullrequests/1/merge/task-status/t1"})
        self.fake.tasks = [lambda: {"task_status": "PENDING"},
                           lambda: {"task_status": "SUCCESS", "merge_result": self.fake.land(self.fake.prs[1])}]
        self.assertEqual(self.host.merge("shop", number), self.fake.tip("main"))

    def test_a_merge_still_queued_waits_and_then_goes_to_a_person(self):
        number = self.opened()
        self.fake.merge_reply = httpx.Response(202, headers={
            "Location": f"{bitbucket.API}/repositories/acme/shop/pullrequests/1/merge/task-status/t1"})
        with self.assertRaises(BitbucketError):
            self.host.merge("shop", number)
        self.assertEqual(self.host.mergeable("shop", number), "unknown", "the engine tries again")
        with self.assertRaises(BitbucketError):
            self.host.merge("shop", number)
        self.assertEqual(self.count("POST", "/merge$"), 1, "the next tick does not ask again at once")
        self.time += bitbucket.MERGE_BUSY_GRACE + 1
        self.assertEqual(self.host.mergeable("shop", number), "mergeable", "a person is asked")

    def test_a_refused_merge_says_why(self):
        number = self.opened()
        self.fake.merge_reply = httpx.Response(400, json={"error": {"message": "2 approvals are required"}})
        with self.assertRaisesRegex(BitbucketError, "2 approvals are required"):
            self.host.merge("shop", number)
        self.assertEqual(self.host.mergeable("shop", number), "mergeable")

    def test_a_conflict_is_read_from_the_two_tips(self):
        number = self.opened("app.txt", "theirs\n")
        self.assertEqual(self.host.mergeable("shop", number), "mergeable")
        self.commit("app.txt", "ours\n")
        git(self.project, "push", "-q", "origin", "main")
        self.time += bitbucket.WAIT_TTL + 1
        self.assertEqual(self.host.mergeable("shop", number), "conflicting")

    def test_retarget_keeps_the_rest_of_the_pull_request(self):
        number = self.opened()
        git(self.project, "push", "-q", "origin", "main:unit/U-0000")
        self.host.retarget("shop", number, "main")
        self.assertEqual(self.count("PUT", "."), 0, "already there")
        self.host.retarget("shop", number, "unit/U-0000")
        pr = self.fake.prs[number]
        self.assertEqual((pr["destination"], pr["title"], pr["reviewers"]),
                         ("unit/U-0000", "Add the feature", [{"uuid": "{r}"}]))

    def test_a_declined_pull_request_reads_closed(self):
        number = self.opened()
        self.fake.prs[number]["state"] = "DECLINED"
        self.assertEqual(self.host.pr_state("shop", number), "closed")


class ChecksTest(BitbucketCase):
    def setUp(self):
        super().setUp()
        self.number = self.opened()

    def checks(self):
        self.time += bitbucket.WAIT_TTL + 1
        return self.host.checks("shop", self.number)

    def test_statuses_map_to_pass_pending_and_fail(self):
        self.assertEqual(self.checks(), ("pending", NO_CHECKS))
        self.fake.statuses = [status("SUCCESSFUL"), status("INPROGRESS", name="e2e")]
        self.assertEqual(self.checks()[0], "pending")
        self.fake.statuses = [status("FAILED"), status("INPROGRESS", name="e2e")]
        self.assertEqual(self.checks()[0], "pending", "a failure is reported once everything finished")
        self.fake.statuses = [status("FAILED"), status("SUCCESSFUL", name="e2e")]
        self.assertEqual(self.checks(), ("fail", "failed: build"))
        self.fake.statuses = [status("SUCCESSFUL")]
        self.assertEqual(self.checks()[0], "pass")

    def test_a_green_status_on_the_commit_before_the_push_does_not_pass(self):
        self.fake.statuses = [status("SUCCESSFUL")]
        self.fake.prs[self.number]["lag"] = "0123456789ab"
        self.assertEqual(self.checks()[0], "pending")

    def test_a_pending_answer_is_held_so_ticks_do_not_spend_the_rate_limit(self):
        self.checks()
        before = len(self.fake.calls)
        self.host.checks("shop", self.number)
        self.assertEqual(len(self.fake.calls), before)

    def test_a_rerun_replaces_the_failed_pipeline_it_reran(self):
        self.fake.statuses = [status("FAILED", 7)]
        self.fake.pipelines = [pipeline(7, "FAILED"), pipeline(8, None)]
        self.assertEqual(self.checks()[0], "pending", "the replacement has no status yet, and no status is not green")
        self.fake.statuses = [status("FAILED", 7), status("SUCCESSFUL", 8)]
        self.fake.pipelines = [pipeline(7, "FAILED"), pipeline(8, "SUCCESSFUL")]
        self.assertEqual(self.checks()[0], "pass")
        self.fake.pipelines[1]["state"] = {"name": "IN_PROGRESS", "stage": {"name": "PAUSED"}}
        self.assertEqual(self.checks()[0], "pass", "waiting at a manual deploy step")
        other = pipeline(8, "SUCCESSFUL", type="pipeline_pullrequest_target", selector={"type": "pull-requests", "pattern": "**"})
        self.fake.pipelines = [pipeline(7, "FAILED"), other]
        self.assertEqual(self.checks()[0], "fail", "a different pipeline does not replace it")

    def test_a_failed_step_s_log_is_read_and_its_pipeline_rerun(self):
        target = {"type": "pipeline_pullrequest_target", "source": "unit/U-0001", "destination": "main",
                  "commit": {"hash": "abc", "links": {}}, "destination_commit": {"hash": "def"},
                  "pullrequest": {"id": 1, "title": "x"}, "selector": {"type": "pull-requests", "pattern": "**"}}
        self.fake.pipelines = [pipeline(7, "FAILED", **target)]
        failed = {"name": "COMPLETED", "result": {"name": "FAILED"}}
        stopped = {"name": "COMPLETED", "result": {"name": "ERROR", "error": {"message": "Container 'Build' exceeded memory limit."}}}
        self.fake.steps = {"p7": [{"uuid": "s1", "name": "Lint", "state": {"name": "COMPLETED", "result": {"name": "SUCCESSFUL"}}},
                                  {"uuid": "s2", "name": "Test", "state": failed},
                                  {"uuid": "s3", "name": "Build", "state": stopped}]}
        self.fake.logs = {"s1": "lint fine", "s2": "1 test failed"}
        log = self.host.failure_log("shop", self.number)
        self.assertIn("1 test failed", log)
        self.assertNotIn("lint fine", log)
        from springer_harness.scheduler.engine import INFRA_FAILURE
        self.assertRegex(log, INFRA_FAILURE)
        self.assertEqual(self.host.rerun("shop", self.number), [101])
        self.assertEqual(self.fake.started[0]["pullrequest"], {"id": "1"})
        self.assertEqual(self.fake.started[0]["selector"], {"type": "pull-requests", "pattern": "**"})

    def test_a_head_with_no_ci_gets_its_pull_request_pipeline_started(self):
        self.host.reopen("shop", self.number)
        self.assertEqual((self.fake.started[0]["type"], self.fake.started[0]["source"]),
                         ("pipeline_pullrequest_target", "unit/U-0001"))

    def test_a_refused_token_is_raised_and_never_named(self):
        self.fake.status = 401
        with self.assertRaisesRegex(BitbucketError, "springer bitbucket setup") as caught:
            self.checks()
        self.assertNotIn(TOKEN, str(caught.exception))
        self.fake.status = 500
        self.assertEqual(self.checks()[0], "pending")


class RemoteTest(BitbucketCase):
    def test_origins(self):
        for url in ("git@bitbucket.org:acme/shop.git", "https://me@bitbucket.org/acme/shop.git", "https://bitbucket.org/acme/shop",
                    "ssh://git@bitbucket.org/acme/shop.git", "ssh://git@altssh.bitbucket.org:443/acme/shop.git",
                    "git@bitbucket.org-work:acme/shop.git"):
            self.assertEqual(parse_origin(url), ("acme", "shop"), url)
        for url in ("git@github.com:acme/shop.git", "/srv/origin.git", "https://bitbucket.example.com/scm/acme/shop.git", None):
            self.assertIsNone(parse_origin(url), url)

    def test_ready_names_what_is_missing(self):
        self.assertIsNone(self.host.ready(self.project))
        self.origin_of.return_value = "git@github.com:acme/shop.git"
        self.assertIn("not a Bitbucket Cloud repository", self.host.ready(self.project))
        self.host._token = lambda: None
        self.assertIn("springer bitbucket setup", self.host.ready(self.project))

    def test_a_repository_is_created_and_one_with_commits_is_refused(self):
        self.origin_of.return_value = None
        with self.assertRaisesRegex(BitbucketError, "already exists"):
            self.host.ensure_remote("shop")
        del self.fake.repos["shop"]
        git(self.project, "remote", "remove", "origin")
        real = bitbucket._run

        def run(args, cwd, **kwargs):
            return subprocess.CompletedProcess(args, 0, "", "") if args[1] == "push" else real(args, cwd, **kwargs)
        with mock.patch.object(bitbucket, "_run", side_effect=run):
            self.assertEqual(self.host.ensure_remote("shop"), "git@bitbucket.org:acme/shop.git")
        self.assertIn(("POST", "shop", {"scm": "git", "is_private": True, "project": {"key": "WEB"}}), self.fake.calls)

    def test_a_failed_first_push_leaves_no_origin(self):
        self.origin_of.return_value = None
        self.fake.repos["shop"] = {}
        git(self.project, "remote", "remove", "origin")
        real = bitbucket._run

        def run(args, cwd, **kwargs):
            return subprocess.CompletedProcess(args, 1, "", "denied") if args[1] == "push" else real(args, cwd, **kwargs)
        with mock.patch.object(bitbucket, "_run", side_effect=run), self.assertRaisesRegex(BitbucketError, "denied"):
            self.host.ensure_remote("shop")
        self.assertEqual(git(self.project, "remote"), "")


class SetupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.secrets = Path(tmp.name), MemorySecrets()

    def run_setup(self, problem=None):
        answers = iter(["acme", "", ""])
        out = io.StringIO()
        with redirect_stdout(out):
            code = bitbucket_setup.setup(self.home, self.secrets, ask=lambda q: next(answers), ask_secret=lambda q: TOKEN,
                                         check=lambda workspace, token: problem)
        return code, out.getvalue()

    def test_setup_keeps_the_token_in_the_keychain_only_and_off_removes_it(self):
        code, out = self.run_setup()
        self.assertEqual(code, 0)
        self.assertEqual(bitbucket_setup.load_settings(self.home), {"workspace": "acme", "project_key": "", "protocol": "ssh"})
        self.assertNotIn(TOKEN, (self.home / bitbucket.SETTINGS_FILE).read_text() + out)
        self.assertEqual(self.secrets.get(bitbucket.SECRET_SCOPE, bitbucket.TOKEN), TOKEN)
        self.assertIsNone(setup.load_config(self.home), "setting up Bitbucket does not count as onboarding")
        with redirect_stdout(io.StringIO()):
            bitbucket_setup.off(self.home, self.secrets)
        self.assertIsNone(bitbucket_setup.load_settings(self.home))
        self.assertIsNone(self.secrets.get(bitbucket.SECRET_SCOPE, bitbucket.TOKEN))

    def test_a_refused_token_saves_nothing(self):
        code, out = self.run_setup("Bitbucket refused the token")
        self.assertEqual(code, 1)
        self.assertIn("Not saved: Bitbucket refused the token.", out)
        self.assertIsNone(bitbucket_setup.load_settings(self.home))

    def test_verify_reads_the_workspace(self):
        for code, problem in ((200, None), (401, "refused"), (403, "read:repository"), (404, "no workspace"), (500, "500")):
            found = bitbucket_setup.verify("acme", TOKEN, httpx.MockTransport(lambda request, code=code: httpx.Response(code)))
            self.assertTrue(found is None if problem is None else problem in found, (code, found))

    def test_a_bitbucket_project_reads_its_ci_by_default(self):
        self.assertEqual(settings_from({"source_host": "bitbucket"})["ci_signal"], "both")

    def test_doctor_names_a_bitbucket_project_with_no_setup(self):
        self.assertEqual(setup.check_bitbucket(self.home, {"a": {"settings": {}}}), [])
        with mock.patch("springer_harness.providers.secrets.KeyringSecrets", return_value=self.secrets):
            found = setup.check_bitbucket(self.home, {"a": {"settings": {"source_host": "bitbucket"}}})
        self.assertEqual([(f.ok, f.required) for f in found], [(False, True)])


if __name__ == "__main__":
    unittest.main()
