"""The git half of a hosted source host: pushing a unit's branch, probing a merge of two
origin tips, and keeping the daemon's checkout level with origin. It is the same on every
host, and each host adds its own pull request calls."""

import subprocess

NO_CHECKS = "no checks have reported yet"


class HostError(RuntimeError):
    pass


def _run(args, cwd, timeout=120):
    return subprocess.run(args, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)


def _push_rewritten(path, branch):
    """A harness unit branch that a rebase or restack rewrote after it was pushed is
    rejected as non-fast-forward. Origin's tip is pushed over only when this branch
    once held it (it is in the branch's reflog), so the rewrite is this checkout's own
    and no commit someone else pushed is lost. The lease names that tip, so a push that
    lands in between still wins. None when the push does not qualify."""
    if not branch.startswith("unit/"):
        return None
    listed = _run(["git", "ls-remote", "origin", f"refs/heads/{branch}"], path)
    tip = (listed.stdout.split() or [""])[0]
    if listed.returncode or not tip:
        return None
    held = _run(["git", "reflog", "show", "--format=%H", f"refs/heads/{branch}"], path)
    if tip not in held.stdout.split():
        return None
    return _run(["git", "push", "--quiet", "-u", f"--force-with-lease={branch}:{tip}", "origin", branch], path)


class GitRemoteHost:
    error = HostError

    def __init__(self, project_path_of):
        self.project_path_of = project_path_of

    def push(self, project, branch):
        """Send a unit branch's commits to its pull request. A retry commits its fix
        without pushing, and CI and the reviewer read only what the host has."""
        path = self.project_path_of(project)
        pushed = _run(["git", "push", "--quiet", "-u", "origin", branch], path)
        if pushed.returncode:
            pushed = _push_rewritten(path, branch) or pushed
        if pushed.returncode:
            raise self.error(f"git push {branch} failed: {pushed.stderr.strip()[-400:]}")

    def _merges_clean(self, project, base, head):
        """True when the two origin tips merge with no conflict, False when they do not
        or it cannot be told."""
        return self._merge_probe(project, base, head) == 0

    def _merge_probe(self, project, base, head):
        """git merge-tree's exit code on the two origin tips: 0 clean, 1 conflicting,
        None when a tip could not be fetched."""
        if not base or not head:
            return None
        path = self.project_path_of(project)
        if _run(["git", "fetch", "--quiet", "origin", base, head], path).returncode:
            return None
        return _run(["git", "merge-tree", "--write-tree", f"origin/{base}", f"origin/{head}"], path).returncode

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
