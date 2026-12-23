"""The Bitbucket Cloud source host, through its REST API. The harness is the only merger,
so merge lives here. Bitbucket has no CLI to lean on, so the daemon holds the token, read
from the keychain at each call, and no session ever sees it: a session commits, and the
harness pushes the branch and opens the pull request. Pushes use the person's own git
credentials, as they do on GitHub."""

import json
import re
import time
from pathlib import Path

import httpx

from .git_remote import NO_CHECKS, GitRemoteHost, HostError, _run

API = "https://api.bitbucket.org/2.0"
SETTINGS_FILE = "bitbucket.json"
SECRET_SCOPE = "_harness"
TOKEN = "bitbucket-token"
SETUP = "Run: springer bitbucket setup"
# SSH, HTTPS, SSH over 443, and an SSH config alias such as bitbucket.org-work.
ORIGIN = re.compile(r"(?:^|@|//)(?:altssh\.)?bitbucket\.org(?:-[\w.-]+)?(?::\d+)?[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$")
PIPELINE_URL = re.compile(r"/pipelines/.*?results/(\d+)")
# Bitbucket allows about a thousand calls an hour, and an approved pull request is read
# on every tick, so an answer that only means "wait" is held this long.
WAIT_TTL = 30
# How long a merge Bitbucket could not finish (a queue, a moved ref, its own timeout) is
# tried again before a person is asked.
MERGE_BUSY_GRACE = 1800
MERGE_POLLS = 10
MERGE_POLL_SECONDS = 2
BUSY = (409, 429, 503, 555)


class BitbucketError(HostError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def parse_origin(url):
    """(workspace, repository) of a Bitbucket Cloud remote, or None."""
    match = ORIGIN.search((url or "").strip())
    return (match.group(1), match.group(2)) if match else None


def origin_of(path):
    found = _run(["git", "remote", "get-url", "origin"], path)
    return found.stdout.strip() if found.returncode == 0 else None


def _detail(response):
    try:
        error = response.json().get("error") or {}
        parts = [error.get("message"), error.get("detail")]
        return " ".join(p if isinstance(p, str) else json.dumps(p) for p in parts if p)[:400] or response.reason_phrase
    except (ValueError, AttributeError):
        return (response.text or response.reason_phrase)[:400]


class BitbucketSourceHost(GitRemoteHost):
    name = "bitbucket"
    error = BitbucketError
    retrigger = "starting its pipeline by hand"

    def __init__(self, project_path_of, settings, token, transport=None, sleep=time.sleep, clock=time.monotonic):
        """settings and token are read at each call, so springer bitbucket setup takes
        effect with no daemon restart."""
        super().__init__(project_path_of)
        self._settings, self._token = settings, token
        self._client = httpx.Client(timeout=30, follow_redirects=True, transport=transport)
        self._sleep, self._clock = sleep, clock
        self._waits = {}
        self._busy = {}

    # --- the API ---

    def _request(self, method, path, **kwargs):
        token = self._token()
        if not token:
            raise BitbucketError(f"no Bitbucket token is stored. {SETUP}", 401)
        headers = {"Authorization": f"Bearer {token}", **kwargs.pop("headers", {})}
        try:
            response = self._client.request(method, API + path, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise BitbucketError(f"{method} {path} failed: {type(exc).__name__}") from exc
        if response.status_code == 401:
            raise BitbucketError(f"Bitbucket refused the token, which may have expired. {SETUP}", 401)
        if response.status_code >= 400:
            raise BitbucketError(f"{method} {path} failed with {response.status_code}: {_detail(response)}",
                                 response.status_code)
        return response

    def _repo(self, project):
        origin = origin_of(self.project_path_of(project))
        found = parse_origin(origin)
        if not found:
            raise BitbucketError("the project's origin is not a Bitbucket Cloud repository")
        return "/repositories/{}/{}".format(*found)

    def _pr(self, project, number):
        return self._request("GET", f"{self._repo(project)}/pullrequests/{number}").json()

    def _edit(self, project, pr, **changes):
        """An update carries the title, text, and reviewers the pull request has, so a
        field left out of the request is never read as cleared."""
        body = {"title": pr["title"], "description": (pr.get("summary") or {}).get("raw") or pr.get("description") or "",
                "reviewers": [{"uuid": r["uuid"]} for r in pr.get("reviewers") or [] if r.get("uuid")], **changes}
        return self._request("PUT", f"{self._repo(project)}/pullrequests/{pr['id']}", json=body).json()

    def _tip(self, project, branch):
        """The branch's full commit on origin. The API abbreviates hashes, and a pull
        request can lag a push."""
        listed = _run(["git", "ls-remote", "origin", f"refs/heads/{branch}"], self.project_path_of(project))
        return (listed.stdout.split() or [""])[0] if listed.returncode == 0 else ""

    def _forget(self, project, number):
        self._waits = {k: v for k, v in self._waits.items() if k[1:] != (project, number)}

    def _held(self, kind, project, number):
        at, answer = self._waits.get((kind, project, number), (None, None))
        return answer if at is not None and self._clock() - at < WAIT_TTL else None

    def _hold(self, kind, project, number, answer):
        self._waits[(kind, project, number)] = (self._clock(), answer)
        return answer

    # --- setup ---

    def ready(self, checkout):
        """Why a project cannot use this host, or None."""
        if self._settings() is None:
            return f"Bitbucket is not set up. {SETUP}"
        if not self._token():
            return f"no Bitbucket token is stored. {SETUP}"
        origin = origin_of(checkout)
        if origin and not parse_origin(origin):
            return "the project's origin is not a Bitbucket Cloud repository. Point origin at one first"
        return None

    def ensure_remote(self, project, private=True):
        """A project with no origin gets a Bitbucket repository of its own name in the
        configured workspace. An empty repository of that name is used, and one with
        commits is refused. Returns the URL, or None when an origin was already there."""
        path = Path(self.project_path_of(project))
        if origin_of(path):
            return None
        settings = self._settings()
        if settings is None:
            raise BitbucketError(f"Bitbucket is not set up. {SETUP}")
        slug = re.sub(r"[^a-z0-9_.-]+", "-", path.name.lower()).strip("-")
        repo = f"/repositories/{settings['workspace']}/{slug}"
        try:
            if self._request("GET", repo).json().get("mainbranch"):
                raise BitbucketError(f"{settings['workspace']}/{slug} already exists and has commits. "
                                     "Add it as origin yourself if it is this project")
        except BitbucketError as exc:
            if exc.status != 404:
                raise
            body = {"scm": "git", "is_private": private}
            if settings.get("project_key"):
                body["project"] = {"key": settings["project_key"]}
            self._request("POST", repo, json=body)
        prefix = "https://bitbucket.org/" if settings.get("protocol") == "https" else "git@bitbucket.org:"
        url = f"{prefix}{settings['workspace']}/{slug}.git"
        _run(["git", "remote", "add", "origin", url], path)
        pushed = _run(["git", "push", "--quiet", "-u", "origin", "HEAD"], path, timeout=300)
        if pushed.returncode:
            _run(["git", "remote", "remove", "origin"], path)  # so the next try starts here again
            raise BitbucketError(f"git push to {url} failed: {pushed.stderr.strip()[-400:]}")
        return url

    # --- pull requests ---

    def pr_url(self, project, number):
        found = parse_origin(origin_of(self.project_path_of(project)))
        return "https://bitbucket.org/{}/{}/pull-requests/{}".format(*found, number) if found else None

    def pr_state(self, project, number):
        return {"OPEN": "open", "MERGED": "merged", "DECLINED": "closed",
                "SUPERSEDED": "closed"}.get(self._pr(project, number).get("state"), "open")

    def _create(self, project, branch, base, title, body):
        return self._request("POST", f"{self._repo(project)}/pullrequests", json={
            "title": title, "description": body, "source": {"branch": {"name": branch}},
            "destination": {"branch": {"name": base}}, "close_source_branch": False}).json()

    def open_pr(self, project, branch, base, title, body):
        """Open a pull request the daemon made itself (e.g. a run prune). Returns its URL."""
        return self._create(project, branch, base, title, body)["links"]["html"]["href"]

    def open(self, project, branch, base, title=""):
        """Push a branch and return the number of its open pull request, opening one when
        the branch has none. A retry reuses the one it has."""
        self.push(project, branch)
        quoted = branch.replace("\\", "\\\\").replace('"', '\\"')
        found = self._request("GET", f"{self._repo(project)}/pullrequests",
                              params={"q": f'source.branch.name="{quoted}" AND state="OPEN"'}).json().get("values")
        if found:
            self._forget(project, int(found[0]["id"]))
            return int(found[0]["id"])
        return int(self._create(project, branch, base, title or branch,
                                f"Opened by the Springer harness for {branch}. The unit's result.md in the run "
                                "store carries what changed and why.")["id"])

    def retarget(self, project, number, base):
        pr = self._pr(project, number)
        if pr["destination"]["branch"]["name"] != base:
            self._edit(project, pr, destination={"branch": {"name": base}})
        self._forget(project, number)

    def diff(self, project, number):
        return self._request("GET", f"{self._repo(project)}/pullrequests/{number}/diff").text

    def merge(self, project, number):
        """Squash merge. The message ends with the pull request's number, which is how
        the reconciler knows the commit for the harness's own. A merge Bitbucket has
        queued or could not finish raises, and mergeable then reads unknown, so the
        engine tries again on a later tick."""
        key = (project, number)
        self._forget(project, number)
        first, last = self._busy.get(key, (None, None))
        if last is not None and self._clock() - last < WAIT_TTL:
            raise BitbucketError(f"pull request {number} is still merging")
        pr = self._pr(project, number)
        if pr["state"] != "MERGED":
            if pr.get("draft"):
                pr = self._edit(project, pr, draft=False)
            try:
                response = self._request("POST", f"{self._repo(project)}/pullrequests/{number}/merge", json={
                    "type": "pullrequest_merge_parameters", "merge_strategy": "squash", "close_source_branch": False,
                    "message": f"{pr['title']} (#{number})"})
                pr = self._landed(response) if response.status_code == 202 else response.json()
            except BitbucketError as exc:
                if exc.status in BUSY:
                    self._busy[key] = (first if first is not None else self._clock(), self._clock())
                raise
        self._busy.pop(key, None)
        self.sync(project)
        short = (pr.get("merge_commit") or {}).get("hash") or ""
        full = _run(["git", "rev-parse", "--verify", "--quiet", f"{short}^{{commit}}"], self.project_path_of(project))
        return full.stdout.strip() or short

    def _landed(self, response):
        """Follow a merge Bitbucket took on as a task."""
        where = response.headers.get("Location") or ""
        if not where.startswith(API + "/"):
            raise BitbucketError("Bitbucket queued the merge and named no task to follow", 503)
        for _ in range(MERGE_POLLS):
            task = self._request("GET", where[len(API):]).json()
            if task.get("task_status") == "SUCCESS":
                return task["merge_result"]
            self._sleep(MERGE_POLL_SECONDS)
        raise BitbucketError("the merge is still queued on Bitbucket", 503)

    def mergeable(self, project, number):
        """conflicting, mergeable, or unknown. Bitbucket computes conflicts on its own
        time, so the answer is a local merge-tree of the two origin tips."""
        held = self._held("mergeable", project, number)
        if held:
            return held
        first, _ = self._busy.get((project, number), (None, None))
        if first is not None:
            if self._clock() - first < MERGE_BUSY_GRACE:
                return "unknown"
            self._busy.pop((project, number))
        try:
            pr = self._pr(project, number)
            probe = self._merge_probe(project, pr["destination"]["branch"]["name"], pr["source"]["branch"]["name"])
        except (BitbucketError, KeyError, TypeError):
            return "unknown"
        if probe == 1:
            return "conflicting"
        return self._hold("mergeable", project, number, "mergeable") if probe == 0 else "unknown"

    # --- CI ---

    def checks(self, project, number):
        """("pass" | "pending" | "fail", detail) over the build statuses on the pull
        request's head: Pipelines, or any CI that reports to Bitbucket. No status at all
        is pending, because a configured CI signal that never reports is not green. A
        refused token raises, so it is told to a person rather than waited on."""
        held = self._held("checks", project, number)
        if held:
            return held
        try:
            status, detail = self._read_checks(project, number)
        except BitbucketError as exc:
            if exc.status in (401, 403):
                raise
            status, detail = "pending", str(exc)[-300:]
        return self._hold("checks", project, number, (status, detail)) if status == "pending" else (status, detail)

    def _read_checks(self, project, number):
        source = self._pr(project, number)["source"]
        head = self._tip(project, source["branch"]["name"])
        if not head:
            return "pending", "the branch could not be read from origin"
        if not head.startswith(source["commit"]["hash"]):
            return "pending", "Bitbucket has not read the last push yet"
        statuses = self._pages(f"{self._repo(project)}/commit/{head}/statuses", pagelen=100)
        if not statuses:
            return "pending", NO_CHECKS
        failed = [s for s in statuses if s["state"] in ("FAILED", "STOPPED")]
        pending = any(s["state"] == "INPROGRESS" for s in statuses)
        if failed:
            failed, rerunning = self._current(project, head, failed)
            pending = pending or rerunning
        names = ", ".join(s.get("name") or s["key"] for s in failed)
        if failed and pending:
            return "pending", f"failed: {names}, waiting for the other checks to finish"
        if failed:
            return "fail", f"failed: {names}"
        if pending:
            return "pending", "checks still running"
        return "pass", f"{len(statuses)} check(s) green"

    def _pages(self, path, **params):
        found, page = [], 1
        while page <= 10:
            data = self._request("GET", path, params={**params, "page": page}).json()
            found += data.get("values") or []
            if not data.get("next"):
                break
            page += 1
        return found

    def _pipelines(self, project, head):
        """The newest pipeline of each definition that ran on a commit, and the build
        number of the newest for every older one it replaced. A rerun is a new pipeline,
        and the failed one keeps its red status on the commit."""
        newest, replaced = {}, {}
        for pipeline in sorted(self._pages(f"{self._repo(project)}/pipelines", **{"target.commit.hash": head, "pagelen": 50}),
                               key=lambda p: -p["build_number"]):
            target = pipeline.get("target") or {}
            selector = target.get("selector") or {}
            definition = (selector["type"], selector.get("pattern")) if selector.get("type") in ("custom", "pull-requests") \
                else ("ref", target.get("ref_name"))
            current = newest.setdefault(definition, pipeline)
            replaced[pipeline["build_number"]] = current
        return list(newest.values()), replaced

    @staticmethod
    def _outcome(pipeline):
        """SUCCESSFUL, FAILED, ERROR, STOPPED, or None while it runs. A pipeline waiting at
        a manual step has passed everything before it, and Bitbucket reports it green."""
        state = pipeline.get("state") or {}
        if state.get("name") == "IN_PROGRESS" and (state.get("stage") or {}).get("name") == "PAUSED":
            return "SUCCESSFUL"
        return (state.get("result") or {}).get("name") if state.get("name") == "COMPLETED" else None

    def _current(self, project, head, failed):
        """The failed statuses that still stand, and whether a replacement is running."""
        numbers = {id(s): int(m.group(1)) for s in failed if (m := PIPELINE_URL.search(s.get("url") or ""))}
        if not numbers:
            return failed, False
        _, replaced = self._pipelines(project, head)
        standing, rerunning = [], False
        for status in failed:
            number = numbers.get(id(status))
            current = replaced.get(number)
            if current is None or current["build_number"] == number:
                standing.append(status)
                continue
            outcome = self._outcome(current)
            rerunning = rerunning or outcome is None
            if outcome not in (None, "SUCCESSFUL"):
                standing.append(status)
        return standing, rerunning

    def _failed_pipelines(self, project, number):
        head = self._tip(project, self._pr(project, number)["source"]["branch"]["name"])
        if not head:
            return []
        return [p for p in self._pipelines(project, head)[0] if self._outcome(p) not in (None, "SUCCESSFUL")]

    def failure_log(self, project, number, limit=3000):
        """The tail of each failed pipeline's failed steps, with the error Bitbucket gives
        for a step it stopped itself (e.g. over its memory limit)."""
        tails = []
        try:
            for pipeline in self._failed_pipelines(project, number):
                tails.append(self._error_of(pipeline))
                base = f"{self._repo(project)}/pipelines/{pipeline['uuid']}/steps"
                for step in self._pages(base, pagelen=100):
                    if self._outcome(step) in (None, "SUCCESSFUL", "NOT_RUN"):
                        continue
                    tails.append(self._error_of(step))
                    try:
                        tails.append(self._request("GET", f"{base}/{step['uuid']}/log",
                                                   headers={"Range": f"bytes=-{limit * 4}"}).text[-limit:])
                    except BitbucketError:
                        continue  # a step stopped before it wrote anything has no log
        except BitbucketError as exc:
            tails.append(f"the pipeline's log could not be read: {exc}")
        return "\n".join(t for t in tails if t)[-limit * 2:]

    @staticmethod
    def _error_of(item):
        error = (((item.get("state") or {}).get("result") or {}).get("error") or {}).get("message")
        return f"{item.get('name') or 'pipeline'}: {error}" if error else ""

    def _start(self, project, target):
        return self._request("POST", f"{self._repo(project)}/pipelines", json={"target": target}).json()

    def rerun(self, project, number):
        """Run the failed pipelines again on the same commit. Bitbucket has no call for
        its failed steps alone. Returns the new build numbers."""
        started = []
        for pipeline in self._failed_pipelines(project, number):
            old = pipeline["target"]
            target = {k: old[k] for k in ("type", "ref_type", "ref_name", "source", "destination") if old.get(k)}
            for k in ("commit", "destination_commit"):
                if (old.get(k) or {}).get("hash"):
                    target[k] = {"type": "commit", "hash": old[k]["hash"]}
            if (old.get("pullrequest") or {}).get("id"):
                target["pullrequest"] = {"id": str(old["pullrequest"]["id"])}
            selector = old.get("selector") or {}
            if selector.get("type") in ("custom", "pull-requests"):
                target["selector"] = {k: selector[k] for k in ("type", "pattern") if selector.get(k)}
            started.append(self._start(project, target)["build_number"])
        self._forget(project, number)
        return started

    def reopen(self, project, number):
        """Start CI for a head that got none. A declined pull request cannot be reopened
        on Bitbucket, so its pull request pipeline is started directly."""
        pr = self._pr(project, number)
        source, destination = pr["source"], pr["destination"]
        self._start(project, {
            "type": "pipeline_pullrequest_target", "source": source["branch"]["name"],
            "destination": destination["branch"]["name"], "destination_commit": {"hash": destination["commit"]["hash"]},
            "commit": {"hash": source["commit"]["hash"]}, "pullrequest": {"id": str(number)},
            "selector": {"type": "pull-requests", "pattern": "**"}})
        self._forget(project, number)
