"""Unit worktrees, one per in-flight unit under ~/.springer/worktrees/<project>/.

A removal git refuses is logged and left for the human, never forced.
"""

DOCS_INDEX = "docs/README.md"
RULINGS = "runs/_config-unlock.json"
# What an artifact unit may land with no PR: the run store, rendered docs, and design
# variants. Anything else is code, and code reaches the default branch only through a gate.
ARTIFACT_PATHS = ("runs/", "docs/", "design/")
# Git-ignored project state a unit reads but git does not carry: the impeccable surface
# notes the design and frontend briefs cite, and the local environment file tests and
# product checks read. Copied in, never linked, so a unit cannot change the person's
# copy. A project names more in its carried_ignored setting (e.g. real test fixtures).
CARRIED_IGNORED = (".impeccable", ".env", ".env.local")

import shutil
import subprocess
import sys
from pathlib import Path

from ..merge import merge_off_checkout


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)


# The identity the daemon commits its own records under. A commit on the default branch
# that is not on origin and carries it is bookkeeping (a brief, a record, a reconcile),
# safe to replay onto origin. Anyone else's is a person's, and is left alone.
OWN_EMAIL = "springer@local"
IDENTITY = ("-c", "user.name=Springer", "-c", f"user.email={OWN_EMAIL}")
NPM_CI_TIMEOUT = 900  # a cold install of a workspace monorepo, off the tick on the gating thread


def catch_up(path):
    """Fast-forward the checkout's default branch from origin. When the daemon's own
    records were committed while origin moved (a merge on GitHub), so a fast-forward
    is refused and every later push is rejected, replay them onto origin and push.
    A checkout with changes outside the run store, or a person's commit that origin
    lacks, is left alone. Returns None, or the reason it stayed behind."""
    if _git(path, "remote", "get-url", "origin").returncode:
        return None
    branch = _git(path, "symbolic-ref", "--short", "HEAD").stdout.strip() or "main"
    if _git(path, "fetch", "--quiet", "origin", branch).returncode:
        return f"could not fetch {branch} from origin"
    dirty = [l for l in _git(path, "status", "--porcelain").stdout.splitlines()
             if not l[3:].startswith(("runs/", ".worktrees/"))]
    if dirty:
        return f"the checkout has uncommitted changes, so {branch} was not updated"
    if _git(path, "merge", "--ff-only", "--quiet", f"origin/{branch}").returncode == 0:
        return None
    authors = _git(path, "log", "--format=%ae", f"origin/{branch}..{branch}").stdout.split()
    if any(a != OWN_EMAIL for a in authors):
        return f"{branch} has diverged from origin with commits that are not the daemon's, so it was not updated"
    if _git(path, *IDENTITY, "rebase", "--quiet", "--autostash", f"origin/{branch}").returncode:
        _git(path, "rebase", "--abort")
        return f"{branch} has diverged from origin and the daemon's records did not replay onto it"
    if _git(path, "push", "--quiet", "origin", branch).returncode:
        return f"{branch} caught up with origin but the daemon's records could not be pushed"
    return None


class Worktrees:
    def __init__(self, home, project_slug, project_path, run_id=None, carried=None, local=None):
        # Unit ids restart at U-0001 in every run, so a run's branches and worktrees are
        # named for the run. Without it a later run's U-0001 could pick up the branch an
        # earlier run's U-0001 left behind.
        self.base = Path(home) / "worktrees" / project_slug
        self.root = self.base / run_id if run_id else self.base
        self.project = Path(project_path)
        self.run_id = run_id
        # The project's own carried_ignored setting, read at each claim so a change
        # reaches the next unit without a restart.
        self.carried = carried or (lambda: [])
        # Where installed dependencies and git-ignored files come from. A hosted project
        # runs in the daemon's own clone, which never had an install or a .env, so they
        # come from the person's checkout. A local project is its own source.
        self.local = Path(local) if local else self.project

    def path(self, unit_id):
        return self.root / unit_id

    def branch(self, unit_id):
        return f"unit/{self.run_id}/{unit_id}" if self.run_id else f"unit/{unit_id}"

    def ensure_venv(self):
        """schemas/validate.py looks for a .venv in the repo root or its parent, and a
        worktree's parent is this folder, so one venv with jsonschema serves every unit
        of the project. None when ready, else why it could not be made."""
        python = self.base / ".venv" / "bin" / "python"
        if not (python.exists() and subprocess.run([str(python), "-c", "import jsonschema"],
                                                   capture_output=True).returncode == 0):
            self.base.mkdir(parents=True, exist_ok=True)
            for step in ([sys.executable, "-m", "venv", str(self.base / ".venv")],
                         [str(python), "-m", "pip", "install", "--quiet", "jsonschema"]):
                done = subprocess.run(step, capture_output=True, text=True, timeout=600)
                if done.returncode:
                    return (done.stderr or done.stdout).strip()[-300:]
        if self.root != self.base and not (self.root / ".venv").exists():
            # A run's worktrees sit one folder deeper, so the run folder links the one venv.
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root / ".venv").symlink_to(self.base / ".venv")
        return None

    def default_branch(self):
        return _git(self.project, "symbolic-ref", "--short", "HEAD").stdout.strip() or "main"

    def _intact(self, path):
        return path.is_dir() and _git(path, "rev-parse", "--is-inside-work-tree").returncode == 0

    def claim(self, unit_id, base):
        """Reuse the unit's worktree when the branch is intact, otherwise rebuild it."""
        path, branch = self.path(unit_id), self.branch(unit_id)
        if self._intact(path):
            # A retry reuses the worktree. When the unit has committed nothing yet, it
            # moves up to the base, so it reads what landed since (e.g. the brief).
            # Fast-forward only, so no work is ever lost.
            _git(path, "merge", "--ff-only", "--quiet", base)
            self._carry_rulings(path)
            self._provide_node_modules(path)
            self._provide_local_state(path)
            return path, branch
        _git(self.project, "worktree", "prune")
        path.parent.mkdir(parents=True, exist_ok=True)
        if _git(self.project, "rev-parse", "--verify", f"refs/heads/{branch}").returncode == 0:
            done = _git(self.project, "worktree", "add", str(path), branch)
        else:
            done = _git(self.project, "worktree", "add", "-b", branch, str(path), base)
        if done.returncode:
            raise OSError(f"git worktree add failed for {unit_id}: {done.stderr.strip()}")
        self._carry_rulings(path)
        self._provide_node_modules(path)
        self._provide_local_state(path)
        return path, branch

    def _provide_local_state(self, path):
        """A unit's tree gets .venv, linked to the harness's own venv (jsonschema for
        schemas/validate.py), so `.venv/bin/python` resolves as the runtime says it does,
        and the carried git-ignored files. A linked .venv shows as untracked even where
        .venv/ is ignored, so the shared exclude names it."""
        path, venv, harness_venv = Path(path), Path(path) / ".venv", self.base / ".venv"
        if not venv.exists() and not venv.is_symlink() and (harness_venv / "bin" / "python").exists():
            self._exclude("/.venv")
            venv.symlink_to(harness_venv)
        self._carry_ignored(path)

    def carried_paths(self):
        """CARRIED_IGNORED plus the project's own, each repository-relative. A path that
        is absolute or climbs out of the repository is dropped."""
        extra = [str(p).strip() for p in (self.carried() or []) if str(p).strip()]
        return [p for p in dict.fromkeys([*CARRIED_IGNORED, *extra])
                if not Path(p).is_absolute() and ".." not in Path(p).parts]

    def _carry_ignored(self, path):
        """Copy each git-ignored file under a carried path into the tree, file by file,
        so a directory git half tracks (a .gitkeep beside ignored fixtures) still gets
        its ignored files. A tracked file is never listed, and a file the tree already
        has is kept, so a retry never undoes what the unit changed."""
        clone = ["cp", "-c"] if sys.platform == "darwin" else ["cp", "--reflink=auto"]
        for rel in self.carried_paths():
            listed = _git(self.local, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--", rel)
            for name in filter(None, listed.stdout.split("\0")):
                source, target = self.local / name, Path(path) / name
                if target.exists() or target.is_symlink() or not source.is_file():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                done = subprocess.run([*clone, str(source), str(target)], capture_output=True, text=True)
                if done.returncode:
                    target.unlink(missing_ok=True)
                    sys.stderr.write(f"could not copy {name} into {path}: {done.stderr.strip()[:300]}\n")

    def _exclude(self, pattern):
        """Add a pattern to the repository's shared info/exclude, once."""
        common = _git(self.project, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        if not common:
            return
        exclude = Path(common) / "info" / "exclude"
        lines = exclude.read_text().splitlines() if exclude.exists() else []
        if pattern not in lines:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            exclude.write_text("\n".join([*lines, pattern]) + "\n")

    def _provide_node_modules(self, path, source=None):
        """git carries no node_modules, so a fresh worktree cannot build, test, or run a
        product check, and each session either installed them or failed on it. When the
        worktree's lockfile is the project's and the project has them installed, they
        are cloned in (a copy-on-write clone on APFS, a few seconds for hundreds of MB):
        the root folder and each workspace package's own, such as packages/web/node_modules,
        which a workspace install leaves beside the package when versions conflict.
        A different lockfile, or a failed clone, leaves the install to the session.
        source names another tree to clone them from, such as a unit's worktree.
        Returns True when the worktree has the root folder."""
        path = Path(path)
        lock = path / "package-lock.json"
        if not lock.is_file():
            return (path / "node_modules").exists()
        # The person's checkout can lag main by months (one was 205 commits behind with an
        # October lockfile), so a unit cut from main found no match there and a QA sweep's
        # product checks failed on missing modules. The daemon's own clone tracks main.
        candidates = [Path(source)] if source else list(dict.fromkeys([self.local, self.project]))
        origin = next((c for c in candidates if (c / "package-lock.json").is_file()
                       and (c / "package-lock.json").read_bytes() == lock.read_bytes()
                       and (c / "node_modules").is_dir()), None)
        if origin is None:
            return (path / "node_modules").exists()
        clone = ["cp", "-cR"] if sys.platform == "darwin" else ["cp", "-R", "--reflink=auto"]
        for rel in [Path("node_modules"), *self._package_node_modules(origin)]:
            source, target = origin / rel, path / rel
            if target.exists() or not source.is_dir() or not target.parent.is_dir():
                continue
            done = subprocess.run([*clone, str(source), str(target)], capture_output=True, text=True)
            if done.returncode:
                shutil.rmtree(target, ignore_errors=True)
                sys.stderr.write(f"could not clone {rel} into {path}: {done.stderr.strip()[:300]}\n")
        return (path / "node_modules").exists()

    def _package_node_modules(self, origin=None):
        """The node_modules folders one or two levels down (web/, packages/web/) in origin,
        the project by default, outside hidden folders and outside node_modules itself. A
        folder whose package the worktree does not have is skipped by the caller."""
        origin, found = origin or self.local, []
        for pattern in ("*/node_modules", "*/*/node_modules"):
            for source in sorted(origin.glob(pattern)):
                rel = source.relative_to(origin)
                if source.is_dir() and not any(part.startswith(".") or part == "node_modules"
                                               for part in rel.parts[:-1]):
                    found.append(rel)
        return found

    def scratch_at(self, sha, also=()):
        """A detached worktree at sha with node_modules and the carried ignored files, for
        running a gating command on a unit's base. Without the same files the unit had,
        the base fails for a reason the unit's change did not cause, and that failure
        would mask a real one. node_modules come from the first tree whose lockfile is the
        base's: the person's checkout, then each of also (the unit's own worktree, which
        tracks main while the person's checkout can lag it), else an npm ci. None when
        git refuses the tree."""
        path = self.root / f"_base-{sha[:12]}"
        if not self._intact(path):
            _git(self.project, "worktree", "prune")
            path.parent.mkdir(parents=True, exist_ok=True)
            if _git(self.project, "worktree", "add", "--quiet", "--detach", str(path), sha).returncode:
                return None
        provided = self._provide_node_modules(path)
        for source in also:
            if provided:
                break
            if source and Path(source).is_dir():
                provided = self._provide_node_modules(path, source)
        if not provided and (path / "package-lock.json").is_file() and shutil.which("npm"):
            try:
                done = subprocess.run(["npm", "ci", "--prefer-offline", "--no-audit", "--no-fund"], cwd=path,
                                      capture_output=True, text=True, timeout=NPM_CI_TIMEOUT)
            except subprocess.TimeoutExpired:
                sys.stderr.write(f"npm ci timed out in {path}\n")
            else:
                if done.returncode:
                    sys.stderr.write(f"npm ci failed in {path}: {(done.stdout + done.stderr).strip()[-300:]}\n")
        self._carry_ignored(path)
        return path

    def drop_scratch(self, path):
        """A scratch tree holds only the base's code and what a command built in it."""
        _git(self.project, "worktree", "remove", "--force", str(path))
        shutil.rmtree(path, ignore_errors=True)

    def _carry_rulings(self, path):
        """The config-unlock rulings live in the project's run store, which git does not
        carry, and the protection hook reads them from the session's own tree. Without
        this copy a ruling the human made reaches no unit. A withdrawn ruling is removed."""
        source, target = self.project / RULINGS, Path(path) / RULINGS
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        elif target.exists():
            target.unlink()

    def changed_paths(self, unit_id, base):
        """The paths the unit's own commits change against the base its PR targets. A retry
        session reports only the files it touched, and a PR scored from that lost the
        migration its first session added. A stacked branch carries its parent's commits
        until it is restacked, and scored on the whole diff a docs unit gated for the
        parent's auth files. So only commits made since the branch was created count,
        merges and anything the base or the default branch holds left out. A branch
        whose reflog no longer records its creation is scored on the whole diff."""
        branch = self.branch(unit_id)
        done = _git(self.project, "diff", "--name-only", f"{base}...{branch}")
        full = [] if done.returncode else [p for p in done.stdout.splitlines() if p]
        created = self.created_at(branch)
        if not created or not full:
            return full
        held = [f"^{ref}" for ref in dict.fromkeys([base, self.default_branch(), f"origin/{self.default_branch()}"])
                if _git(self.project, "rev-parse", "--verify", "--quiet", ref).returncode == 0]
        own = _git(self.project, "log", "--no-merges", "--format=", "--name-only", f"{created}..{branch}", *held)
        if own.returncode:
            return full
        mine = set(own.stdout.splitlines())
        return [p for p in full if p in mine]

    def join(self, unit_id, lead_id):
        """Land the unit's commits on the branch of the pull request it joins, as a
        fast-forward, so one pull request carries a feature's units. When that branch
        moved on while the unit ran (another unit joined first), it is merged into the
        unit's branch first, in the unit's own worktree. Returns None, or why it could
        not, worded for the session that has to resolve it."""
        mine, theirs = self.branch(unit_id), self.branch(lead_id)
        if _git(self.project, "merge-base", "--is-ancestor", theirs, mine).returncode:
            tree = self.path(unit_id)
            if not self._intact(tree):
                return f"{theirs} moved on and this unit's worktree is gone, so it cannot be merged in"
            done = _git(tree, "-c", "user.name=Springer", "-c", "user.email=springer@local",
                        "merge", "--no-edit", "--quiet", theirs)
            if done.returncode:
                _git(tree, "merge", "--abort")
                return (f"this branch conflicts with {theirs}, the pull request it joins, which moved on while "
                        f"this unit ran. Merge {theirs} into this branch, resolve the conflicts, and commit")
        lead_tree = self.path(lead_id)
        if self._intact(lead_tree):
            done = _git(lead_tree, "merge", "--ff-only", "--quiet", mine)
        else:
            done = _git(self.project, "fetch", "--quiet", ".", f"{mine}:{theirs}")
        return None if done.returncode == 0 else f"{theirs} could not take this branch: {done.stderr.strip()[-300:]}"

    def commit_declared(self, unit_id, declared, message):
        """Commit the declared repo files a session wrote and left uncommitted. An agent
        with no shell can write a docs file but cannot commit it. Run-store paths are the
        run's, never the branch's. Returns the paths committed."""
        tree = self.path(unit_id)
        paths = [p for p in declared if p and not p.startswith("runs/")]
        if not paths or not tree.exists():
            return []
        status = _git(tree, "status", "--porcelain", "--untracked-files=all", "--", *paths).stdout
        changed = [line[3:].strip() for line in status.splitlines() if line.strip()]
        if not changed:
            return []
        if _git(tree, "add", "--", *changed).returncode:
            return []
        if _git(tree, "commit", "--quiet", "-m", message, "--", *changed).returncode:
            return []
        return changed

    def code_paths(self, unit_id):
        """The paths the unit's branch changes against the default branch that are not
        artifacts. A branch stacked on an unmerged parent carries the parent's code too,
        so this is not empty for it either."""
        changed = _git(self.project, "diff", "--name-only", f"{self.default_branch()}...{self.branch(unit_id)}").stdout
        return [p for p in changed.splitlines() if p and not p.startswith(ARTIFACT_PATHS)]

    def own_commits(self, unit_id, base):
        """The commits the unit's branch has past the base it was cut from. A unit stacked
        on an open change to read it, such as an audit, has none of its own."""
        count = _git(self.project, "rev-list", "--count", f"{base}..{self.branch(unit_id)}").stdout.strip()
        return int(count) if count.isdigit() else 0

    def integrate(self, unit_id):
        """Merge the unit's branch into the default branch, off the person's checkout.
        Returns None, "nothing to integrate", or why it was refused. Their uncommitted
        work is kept, and the merge is refused only when it would overwrite it."""
        branch, base = self.branch(unit_id), self.default_branch()
        ahead = _git(self.project, "rev-list", "--count", f"{base}..{branch}").stdout.strip()
        if not ahead or ahead == "0":
            return "nothing to integrate"
        _, problem = merge_off_checkout(self.project, branch, base, f"chore: integrate {branch}", self.root,
                                        resolve=self._resolve_docs_index,
                                        clear=lambda error: self._clear_identical_copies(branch, error))
        return problem

    def _resolve_docs_index(self, tree):
        """Parallel units each rebuild the docs index from what their branch has, so two
        of them collide on it. The index only ever gains links, so the two sides merge
        by heading. True when that was the only conflict and it is now resolved."""
        conflicted = _git(tree, "diff", "--name-only", "--diff-filter=U").stdout.split()
        if conflicted != [DOCS_INDEX]:
            return False
        ours, theirs = (_git(tree, "show", f":{stage}:{DOCS_INDEX}") for stage in (2, 3))
        if ours.returncode or theirs.returncode:
            return False
        (Path(tree) / DOCS_INDEX).write_text(merge_index(ours.stdout, theirs.stdout))
        return _git(tree, "add", DOCS_INDEX).returncode == 0

    def _clear_identical_copies(self, branch, error):
        """git refuses a merge that would overwrite untracked files. A session that
        wrote the run store and also committed a copy leaves exactly that, and when
        each file is byte for byte the branch's copy, removing it loses nothing.
        Returns True when it cleared every blocking file."""
        if "untracked working tree files would be overwritten" not in error:
            return False
        paths = [line.strip() for line in error.splitlines() if line.startswith(("\t", "        "))]
        if not paths:
            return False
        for rel in paths:
            ours = (self.project / rel)
            theirs = subprocess.run(["git", "-C", str(self.project), "show", f"{branch}:{rel}"], capture_output=True)
            if theirs.returncode or not ours.is_file() or ours.read_bytes() != theirs.stdout:
                return False
        for rel in paths:
            (self.project / rel).unlink()
        return True

    def restack(self, branch, upstream, onto):
        """Replay the commits a stacked branch added on top of upstream onto the base,
        after upstream was squash-merged there and its own commits would otherwise
        conflict with the squash. The replay runs in a detached scratch worktree, so a
        unit worktree is never touched, and the push is leased to the old head, so work
        pushed since is never overwritten. Returns None, or why it did nothing.

        Only the branch's own commits are replayed: no merge commit, nothing the base
        holds, nothing upstream holds or holds a copy of, and nothing from before the
        branch was created, read from its reflog. A builder that merged the base in left
        base commits on the branch, upstream may have been restacked or moved on since
        the branch was cut, and a branch cut from a stack carries every commit below it,
        which the base holds only as squashes. A branch that already sits on the base
        with only its own commits past it has nothing to restack."""
        old = _git(self.project, "rev-parse", "--verify", f"refs/heads/{branch}").stdout.strip()
        tip = _git(self.project, "rev-parse", "--verify", f"refs/heads/{upstream}").stdout.strip()
        if not old or not tip:
            return "a branch is missing"
        remote = _git(self.project, "remote", "get-url", "origin").returncode == 0
        if remote:
            _git(self.project, "fetch", "--quiet", "origin", onto)
        target = f"origin/{onto}" if remote else onto
        excluded = [f"^{target}"]
        created = self.created_at(branch)
        if created:
            excluded.append(f"^{created}")
        own = _git(self.project, "rev-list", "--reverse", "--no-merges", "--cherry-pick", "--right-only",
                   f"{tip}...{old}", *excluded).stdout.split()
        if not own:
            return "nothing to restack"
        on_base = _git(self.project, "merge-base", "--is-ancestor", target, old).returncode == 0
        if on_base and set(_git(self.project, "rev-list", "--no-merges", old, f"^{target}").stdout.split()) == set(own):
            return "nothing to restack"
        scratch = self.root / f"_restack-{branch.replace('/', '-')}"
        _git(self.project, "worktree", "remove", "--force", str(scratch))
        self.root.mkdir(parents=True, exist_ok=True)
        if _git(self.project, "worktree", "add", "--detach", str(scratch), target).returncode:
            return "could not make a scratch worktree"
        try:
            done = _git(scratch, "-c", "user.name=Springer", "-c", "user.email=springer@local",
                        "cherry-pick", "--empty=drop", *own)
            if done.returncode:
                _git(scratch, "cherry-pick", "--abort")
                said = [line for line in (done.stdout + done.stderr).splitlines() if line and not line.startswith("hint:")]
                return " ".join(said)[-300:] or "git cherry-pick failed"
            new = _git(scratch, "rev-parse", "HEAD").stdout.strip()
            if _git(self.project, "update-ref", f"refs/heads/{branch}", new, old).returncode:
                return "the branch moved during the restack"
            if remote:
                pushed = _git(self.project, "push", "--quiet", f"--force-with-lease={branch}:{old}", "origin", branch)
                if pushed.returncode:
                    _git(self.project, "update-ref", f"refs/heads/{branch}", old, new)
                    return pushed.stderr.strip()[-300:] or "git push failed"
            return None
        finally:
            _git(self.project, "worktree", "remove", "--force", str(scratch))

    def created_at(self, branch):
        """The commit a branch was created at, from the oldest entry of its reflog, or
        None when the reflog no longer records the creation."""
        done = _git(self.project, "reflog", "show", "--format=%H %gs", f"refs/heads/{branch}")
        lines = [line for line in done.stdout.splitlines() if line]
        if done.returncode or not lines:
            return None
        sha, _, said = lines[-1].partition(" ")
        return sha if said.startswith("branch: Created from") else None

    def release(self, unit_id):
        """Returns None on success, or git's reason for refusing. The rulings copy the
        harness carried in is its own, so it never keeps a worktree. Anything else left
        uncommitted is a session's, and git keeps the worktree for a person."""
        path = self.path(unit_id)
        if not path.exists():
            return None
        loose = [line[3:] for line in _git(path, "status", "--porcelain", "-uall").stdout.splitlines()]
        force = ["--force"] if loose and all(p == RULINGS for p in loose) else []
        done = _git(self.project, "worktree", "remove", *force, str(path))
        return done.stderr.strip() or "git refused" if done.returncode else None

    def delete_branch(self, branch):
        """Delete a merged unit's branch here and on origin. Returns what was deleted."""
        deleted = []
        if _git(self.project, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
            if _git(self.project, "branch", "-D", branch).returncode == 0:
                deleted.append(branch)
        if _git(self.project, "remote", "get-url", "origin").returncode == 0 and \
                _git(self.project, "ls-remote", "--exit-code", "--heads", "origin", branch).returncode == 0:
            if _git(self.project, "push", "--quiet", "origin", "--delete", branch).returncode == 0:
                deleted.append(f"origin/{branch}")
        return deleted

    def sync_default(self):
        """Bring the checkout's default branch up to origin, so a run never starts on a
        stale base. The reason is returned when it could not be."""
        return catch_up(self.project)

    def claimed(self):
        """Unit worktrees only. The shared .venv and a restack scratch tree live here too."""
        if not self.root.is_dir():
            return []
        return sorted(p.name for p in self.root.iterdir() if p.is_dir() and p.name.startswith("U-"))


def merge_index(ours, theirs):
    """Both versions of a Markdown index, merged: every section either side has, in
    the order first seen, each with the union of its lines and no line twice."""
    order, sections = [], {}
    for text in (ours, theirs):
        heading = ""
        for line in text.splitlines():
            if line.startswith("#"):
                heading = line
            if heading not in sections:
                order.append(heading)
                sections[heading] = []
            if line == heading or (line.strip() and line in sections[heading]):
                continue
            sections[heading].append(line)
    out = []
    for heading in order:
        body = sections[heading]
        while body and not body[-1].strip():
            body.pop()
        while body and not body[0].strip():
            body.pop(0)
        if out:
            out.append("")
        if heading:
            out.extend([heading, ""] if body else [heading])
        out.extend(body)
    return "\n".join(out) + "\n"
