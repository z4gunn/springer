"""The GitHub source host, through the gh CLI the person is logged into. The harness is
the only merger, so merge lives here, and after a merge the main checkout is moved
forward so the next worktree starts from what was merged."""

import json
import subprocess
from pathlib import Path


def _run(args, cwd, timeout=120):
    return subprocess.run(args, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)


class GitHubError(RuntimeError):
    pass


class GitHubSourceHost:
    name = "github"

    def __init__(self, project_path_of):
        self.project_path_of = project_path_of

    def _gh(self, project, *args):
        done = _run(["gh", *args], self.project_path_of(project))
        if done.returncode:
            raise GitHubError(f"gh {' '.join(args[:3])} failed: {done.stderr.strip()[-400:]}")
        return done.stdout

    def pr_state(self, project, number):
        state = json.loads(self._gh(project, "pr", "view", str(number), "--json", "state"))["state"]
        return {"OPEN": "open", "MERGED": "merged", "CLOSED": "closed"}.get(state, "open")

    def open_pr(self, project, branch, base, title, body):
        """Open a pull request the daemon made itself (e.g. a run prune). Returns its URL."""
        return self._gh(project, "pr", "create", "--base", base, "--head", branch, "--title", title,
                        "--body", body).strip().splitlines()[-1]

    def open(self, project, branch, base, title=""):
        """Push a branch and return the number of its open PR, opening one when the
        session reported a PR outcome without opening it. A PR the branch already has
        is reused, so a retry never opens a second."""
        path = self.project_path_of(project)
        pushed = _run(["git", "push", "--quiet", "-u", "origin", branch], path)
        if pushed.returncode and not self._replace_rewritten(path, branch, pushed.stderr):
            raise GitHubError(f"git push {branch} failed: {pushed.stderr.strip()[-400:]}")
        found = json.loads(self._gh(project, "pr", "list", "--head", branch, "--state", "open",
                                    "--json", "number") or "[]")
        if found:
            return int(found[0]["number"])
        self._gh(project, "pr", "create", "--base", base, "--head", branch, "--title", title or branch,
                 "--body", f"Opened by the Springer harness for {branch}: the session reported a pull "
                           "request without opening one. The unit's result.md in the run store carries "
                           "what changed and why.")
        return int(json.loads(self._gh(project, "pr", "view", branch, "--json", "number"))["number"])

    @staticmethod
    def _replace_rewritten(path, branch, error):
        """A restack rewrites a stacked unit's commits, so origin holds the old copies and a
        plain push is refused as non-fast-forward, which once wedged a run for a day. A
        harness-owned unit branch is replaced, leased to the tip just fetched, but only when
        every commit origin has is already in the local branch as an equivalent patch, so
        nothing pushed by anyone else is lost. True when the branch was replaced."""
        if not branch.startswith("unit/") or "non-fast-forward" not in error and "rejected" not in error:
            return False
        if _run(["git", "fetch", "--quiet", "origin", branch], path).returncode:
            return False
        tip = _run(["git", "rev-parse", f"origin/{branch}"], path).stdout.strip()
        cherry = _run(["git", "cherry", branch, f"origin/{branch}"], path)
        if not tip or cherry.returncode or any(line.startswith("+") for line in cherry.stdout.splitlines()):
            return False
        return _run(["git", "push", "--quiet", f"--force-with-lease={branch}:{tip}", "-u", "origin", branch],
                    path).returncode == 0

    def review_pr(self, project, branch, base, title, body):
        """Push a run branch and return the URL of its draft PR for review, opening one
        when it has none. GitHub closes it as merged once the branch lands on base."""
        path = self.project_path_of(project)
        pushed = _run(["git", "push", "--quiet", "-u", "origin", branch], path)
        if pushed.returncode:
            raise GitHubError(f"git push {branch} failed: {pushed.stderr.strip()[-400:]}")
        found = json.loads(self._gh(project, "pr", "list", "--head", branch, "--state", "open",
                                    "--json", "url") or "[]")
        if found:
            return found[0]["url"]
        return self._gh(project, "pr", "create", "--draft", "--base", base, "--head", branch, "--title", title,
                        "--body", body).strip().splitlines()[-1]

    def merge(self, project, number):
        self._gh(project, "pr", "merge", str(number), "--squash")
        sha = json.loads(self._gh(project, "pr", "view", str(number), "--json", "mergeCommit"))["mergeCommit"]["oid"]
        self.sync(project)
        return sha

    def mergeable(self, project, number):
        """conflicting, mergeable, or unknown while GitHub is still computing it."""
        try:
            value = json.loads(self._gh(project, "pr", "view", str(number), "--json", "mergeable"))["mergeable"]
        except (GitHubError, ValueError, KeyError):
            return "unknown"
        return {"CONFLICTING": "conflicting", "MERGEABLE": "mergeable"}.get(value, "unknown")

    def checks(self, project, number):
        """("pass" | "pending" | "fail", detail) over every check on the PR. A PR with
        no checks at all is pending, because a configured CI signal that never reports
        is not green."""
        done = _run(["gh", "pr", "checks", str(number), "--json", "name,bucket"], self.project_path_of(project))
        try:
            checks = json.loads(done.stdout or "[]")
        except ValueError:
            return "pending", (done.stderr or "gh pr checks returned nothing").strip()[-300:]
        if not checks:
            return "pending", "no checks have reported yet"
        failed = [c["name"] for c in checks if c.get("bucket") in ("fail", "cancel")]
        if failed:
            return "fail", "failed: " + ", ".join(failed)
        if any(c.get("bucket") == "pending" for c in checks):
            return "pending", "checks still running"
        return "pass", f"{len(checks)} check(s) green"

    def retarget(self, project, number, base):
        self._gh(project, "pr", "edit", str(number), "--base", base)

    def diff(self, project, number):
        return self._gh(project, "pr", "diff", str(number))

    def sync(self, project):
        """Bring the main checkout's default branch up to origin after a merge, replaying
        the daemon's own unpushed records, and leaving a dirty one alone."""
        from ..scheduler.worktrees import catch_up
        return catch_up(self.project_path_of(project))

    def publish(self, project, branch):
        """Push a branch the harness moved itself (e.g. an integrated artifact unit)."""
        path = self.project_path_of(project)
        if _run(["git", "remote", "get-url", "origin"], path).returncode == 0:
            if _run(["git", "push", "--quiet", "origin", branch], path).returncode and branch == "HEAD":
                # Origin moved under a record commit: replay it onto origin, which pushes.
                from ..scheduler.worktrees import catch_up
                catch_up(path)

    def ensure_remote(self, project, private=True):
        """A project with no origin gets a GitHub repository of its own name. Returns
        the URL, or None when one was already there."""
        path = Path(self.project_path_of(project))
        if _run(["git", "remote", "get-url", "origin"], path).returncode == 0:
            return None
        done = _run(["gh", "repo", "create", path.name, "--private" if private else "--public", "--source", str(path),
                     "--remote", "origin", "--push"], path, timeout=300)
        if done.returncode:
            raise GitHubError(f"gh repo create failed: {done.stderr.strip()[-400:]}")
        return done.stdout.strip()
