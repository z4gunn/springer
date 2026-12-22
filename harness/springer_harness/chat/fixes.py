"""Fixes asked for from chat: a polish run now, or a place in the project's queue when a
run is in progress, and what each run did, posted back to the conversation that asked.

A fix is one issue in the person's words or open backlog items by id. The daemon's tick
starts the first queued fix once the project has no active run, and reports on every
fix it follows: a pull request when one opens, then how the run ended."""

import secrets

from ..common import iso, read_json, write_json
from ..errors import IllegalTransition, InvalidArgs, NotFound
from ..state.backlog import BacklogStore

FINISHED = ("done", "cancelled")
SHOWN = 10  # finished fixes kept in the record, newest last


class Fixes:
    def __init__(self, daemon):
        self.daemon = daemon
        self.root = daemon.home.root / "fixes"

    def _path(self, slug):
        self.daemon.home.project(slug)  # refuses a name that is not a project
        return self.root / f"{slug}.json"

    def _load(self, slug):
        return read_json(self._path(slug), {"fixes": []})

    def _save(self, slug, record):
        live = [f for f in record["fixes"] if f["state"] in ("queued", "started")]
        ended = [f for f in record["fixes"] if f["state"] not in ("queued", "started")][-SHOWN:]
        record["fixes"] = sorted(live + ended, key=lambda f: f["requested_at"])
        write_json(self._path(slug), record)

    def list(self, slug):
        return self._load(slug)["fixes"]

    def queued(self, slug):
        return [f for f in self.list(slug) if f["state"] == "queued"]

    # --- asking ---

    def request(self, slug, issue=None, story_ids=(), session_id=None):
        """Start a polish run on the fix, or queue it behind the run in progress. Returns
        the fix, with run_id when it started and position when it waits."""
        issue = (issue or "").strip() or None
        story_ids = list(dict.fromkeys(story_ids or ()))
        if bool(issue) == bool(story_ids):
            raise InvalidArgs("A fix is one issue in your own words, or open backlog items by id.")
        if story_ids:
            backlog = BacklogStore(self.daemon.project_path(slug))
            doc = backlog.require()
            closed = [s for s in story_ids if backlog.story(doc, s).get("closed")]
            if closed:
                raise IllegalTransition(f"{', '.join(closed)} {'is' if len(closed) == 1 else 'are'} closed already")
        with self.daemon.lock:
            record = self._load(slug)
            fix = {"fix_id": f"X-{secrets.token_hex(3)}", "issue": issue, "story_ids": story_ids,
                   "session_id": session_id, "requested_at": iso(self.daemon.now()), "state": "queued",
                   "run_id": None, "error": None, "told_start": False, "reported_prs": [], "reported_end": False}
            record["fixes"].append(fix)
            self._save(slug, record)
            self._start_next(slug)
            fix = next(f for f in self.list(slug) if f["fix_id"] == fix["fix_id"])
            if fix["state"] == "failed":
                raise IllegalTransition(f"The fix could not start: {fix['error']}")
            return self._shown(slug, fix)

    def follow(self, slug, fix_id, session_id):
        """The conversation that asked hears what the fix does, from where it is now."""
        with self.daemon.lock:
            record = self._load(slug)
            fix = self._find(record, fix_id)
            fix["session_id"] = session_id
            if fix["state"] == "queued":
                shown = self._shown(slug, fix)
                self._tell(slug, fix, f"Queued {self._what(fix)}: it starts when {shown['waits_for']} ends"
                                      + (f", after {shown['position'] - 1} more." if shown["position"] > 1 else "."))
            elif fix["state"] in ("started", "ended") and not fix["told_start"]:
                fix["told_start"] = True
                self._tell(slug, fix, f"Started polish run {fix['run_id']} on {self._what(fix)}.")
            self._save(slug, record)

    def drop(self, slug, fix_id):
        """Take a queued fix out of the queue. A started one is a run: cancel that instead."""
        with self.daemon.lock:
            record = self._load(slug)
            fix = self._find(record, fix_id)
            if fix["state"] != "queued":
                raise IllegalTransition(f"{fix_id} is {fix['state']}, not queued")
            fix["state"] = "dropped"
            self._save(slug, record)
            return self._shown(slug, fix)

    def _find(self, record, fix_id):
        fix = next((f for f in record["fixes"] if f["fix_id"] == fix_id), None)
        if fix is None:
            raise NotFound(f"no fix {fix_id}")
        return fix

    def _shown(self, slug, fix):
        queue = [f["fix_id"] for f in self.queued(slug)]
        return {"fix_id": fix["fix_id"], "state": fix["state"], "run_id": fix["run_id"],
                "position": queue.index(fix["fix_id"]) + 1 if fix["fix_id"] in queue else None,
                "waits_for": self.daemon.active_run(slug) if fix["state"] == "queued" else None}

    # --- the tick ---

    def tick(self):
        """Start what waits, and report what the followed runs did. Runs under the
        daemon's lock, from its tick."""
        for slug, project in self.daemon.home.projects().items():
            if project.get("archived") or not self._path(slug).exists():
                continue
            self._start_next(slug)
            self._report(slug)

    def _start_next(self, slug):
        record = self._load(slug)
        waiting = [f for f in record["fixes"] if f["state"] == "queued"]
        if not waiting or self.daemon.active_run(slug):
            return
        fix = waiting[0]
        try:
            if fix["story_ids"]:
                run_id = self.daemon.start_run(slug, "build", lane="polish", burndown=True, story_ids=fix["story_ids"])
            else:
                run_id = self.daemon.start_run(slug, "build", lane="polish", issue=fix["issue"])
        except Exception as exc:  # noqa: BLE001, one fix that cannot start must not hold the queue
            fix.update(state="failed", error=str(exc)[:400])
            self._save(slug, record)
            self._tell(slug, fix, f"The fix {self._what(fix)} could not start: {fix['error']}", error=True)
            return
        fix.update(state="started", run_id=run_id, told_start=bool(fix["session_id"]))
        self._save(slug, record)
        self._tell(slug, fix, f"Started polish run {run_id} on {self._what(fix)}.")

    def _report(self, slug):
        record = self._load(slug)
        changed = False
        for fix in record["fixes"]:
            if fix["state"] != "started":
                continue
            try:
                engine = self.daemon.engine(slug, fix["run_id"])
            except NotFound:  # pruned
                fix.update(state="ended", reported_end=True)
                changed = True
                continue
            units = [engine.units.state(u) for u in engine.units.ids()]
            for unit in units:
                number = (unit.get("pr") or {}).get("number")
                if number is not None and number not in fix["reported_prs"]:
                    fix["reported_prs"].append(number)
                    changed = True
                    url = self.daemon.pr_url(slug, number)
                    self._tell(slug, fix, f"{fix['run_id']} opened PR #{number}" + (f": {url}" if url else
                                                                                   ", shown on the run screen (r)."),
                               pr=number, url=url)
            if engine.cycles.is_complete() and not fix["reported_end"]:
                fix.update(state="ended", reported_end=True)
                changed = True
                self._tell(slug, fix, self._ending(fix["run_id"], units))
        if changed:
            self._save(slug, record)

    def _ending(self, run_id, units):
        merged = [f"#{u['pr']['number']}" for u in units if u["state"] == "done" and (u.get("pr") or {}).get("number")]
        cancelled = sum(1 for u in units if u["state"] == "cancelled")
        if merged:
            return f"{run_id} finished: {', '.join(merged)} merged."
        if cancelled:
            return f"{run_id} ended with nothing merged: {cancelled} unit{'s' if cancelled != 1 else ''} cancelled."
        return f"{run_id} finished with nothing to merge. Its units are on the run screen (r)."

    def _what(self, fix):
        if fix["story_ids"]:
            return ", ".join(fix["story_ids"])
        issue = " ".join(fix["issue"].split())
        return f'"{issue[:80]}{"..." if len(issue) > 80 else ""}"'

    def _tell(self, slug, fix, text, error=False, **extra):
        if fix.get("session_id"):
            self.daemon.chats.tell(slug, fix["session_id"], text, error=error, fix_id=fix["fix_id"], **extra)
