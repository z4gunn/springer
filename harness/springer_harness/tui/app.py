"""The Springer TUI: five screens over the daemon API."""

import asyncio
import calendar
import time
import uuid
import webbrowser

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.containers import Horizontal, Vertical
from textual.widgets import ContentSwitcher, DataTable, Static

from .chat import ChatBar, ChatPane
from .client import ApiError, ConnectionLost, run_path
from .dialogs import ConfirmDialog
from .panes import BacklogPane, BriefPane, ProjectsPane, RunPane
from .theme import C, STONES, THEME, chip, join, mark, paint, stones_laid

REFRESH_SECONDS = 0.25
IDLE_REFRESH_SECONDS = 5
BUSY_AFTER_SECONDS = 1.0
RETRY_SECONDS = 1
LOST = "Lost the daemon. What you see may be stale. Retrying."
QUIET_EVENTS = {"heartbeat"}


class SpringerApp(App):
    TITLE = "Springer"
    CSS = """
    Screen { background: $background; }
    #topbar { height: 4; padding: 0 2; margin-bottom: 1; }
    #mark { width: 14; height: 4; }
    #header { width: 1fr; height: 2; margin-top: 1; }
    .header-row { height: 1; }
    #brand, #where { width: 1fr; height: 1; }
    #nav, #progress { width: auto; height: 1; }
    #banner { height: auto; background: $error 20%%; color: $error; padding: 0 2; display: none; }
    #banner.lost { display: block; }
    #panes { height: 1fr; }
    .title { height: auto; padding: 0 2; }
    .section { height: 1; padding: 0 2; margin-top: 1; }
    .hint { height: auto; padding: 0 2; }
    #chat-log { height: 1fr; padding: 0 2; scrollbar-size-vertical: 1; scrollbar-color: %(border)s;
                scrollbar-color-hover: %(dim)s; scrollbar-color-active: %(dim)s; scrollbar-background: $background; }
    .chat-row { height: auto; margin-bottom: 1; }
    .chat-who { width: 6; height: 1; }
    .chat-row > Static, .chat-tools, .chat-note { height: auto; }
    .chat-row > Static { width: 1fr; }
    .chat-row > .chat-who { width: 6; }
    .chat-tools { margin: 0 0 1 6; }
    .chat-note { margin-bottom: 1; }
    .chat-row Markdown { width: 1fr; padding: 0; margin: 0; background: $background; }
    .chat-row Markdown MarkdownBlock > .code_inline { background: %(card)s; color: %(text)s; }
    .chat-row Markdown > MarkdownBlock:last-child { margin-bottom: 0; }
    .chat-row MarkdownHeader { color: %(text)s; background: $background; text-style: bold; content-align: left top; margin: 0 0 1 0; }
    .chat-row MarkdownBullet { color: %(dim)s; }
    .chat-row MarkdownFence { background: %(card)s; margin: 0 0 1 0; }
    .chat-row MarkdownFence > Label { padding: 0 1; }
    .chat-row MarkdownBlockQuote { background: $background; border-left: outer %(border)s; }
    .chat-row MarkdownTableContent > .header { color: %(dim)s; }
    .chat-row MarkdownTableContent > .markdown-table--header { color: %(dim)s; }
    #chat-needs-you { height: 1; padding: 0 2; display: none; }
    #chat-card { height: auto; max-height: 16; margin: 0 2 1 2; padding: 0 1; border-left: thick %(you_bar)s;
                 background: %(card)s; display: none; }
    #chat-card:focus { background: %(selected)s; }
    #chat-attached { height: 1; padding: 0 2; display: none; }
    #chat-commands { height: auto; padding: 0 4; display: none; }
    #chat-bar { height: auto; }
    #prompt { height: auto; border-top: solid %(border)s; border-bottom: solid %(border)s; padding: 0 2; }
    #prompt-mark { width: 2; height: 1; }
    #chat { height: auto; min-height: 1; width: 1fr; border: none; padding: 0; background: $background;
            scrollbar-size-vertical: 1; scrollbar-color: %(border)s; scrollbar-background: $background; }
    #chat:focus { border: none; background: $background; background-tint: transparent; }
    #chat-status { height: 1; padding: 0 2; margin-bottom: 1; display: none; }
    #chat-facts { width: 1fr; height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    #chat-keys { width: auto; height: 1; margin-left: 2; }
    #chat-bar.open #chat-status { display: block; }
    #sessions-list { height: auto; max-height: 20; border: none; background: %(card)s; }
    #footer { dock: bottom; height: 1; }
    #statusline { height: 1; padding: 0 2; }
    DataTable { height: auto; max-height: 1fr; background: $background; margin: 0 1; }
    DataTable:focus { background-tint: transparent; }
    DataTable > .datatable--header { background: $background; color: %(dim)s; text-style: none; }
    DataTable > .datatable--cursor { background: %(selected)s; color: %(text)s; }
    DataTable:focus > .datatable--cursor { background: %(selected)s; color: %(text)s; text-style: none; }
    DataTable > .datatable--hover { background: $background; }
    DataTable > .datatable--header-hover, DataTable > .datatable--header-cursor { background: $background; color: %(dim)s; }
    #projects, #backlog { height: 1fr; }
    #project-notes { height: auto; padding: 0 2; }
    #runs-list { height: auto; max-height: 20; border: none; background: %(card)s; }
    #board { height: 1fr; padding: 0 2; }
    #gates-box { height: auto; max-height: 50%%; background: %(card)s; border-left: thick %(you_bar)s; padding: 0 2; margin: 0 2; }
    #gates { height: auto; }
    #routine { height: auto; padding: 0 2; margin-top: 1; }
    #unit-cards { height: 7; padding: 0 2; margin-top: 1; display: none; }
    .unit-card { width: 1fr; max-width: 44; height: 7; border: round %(border)s; padding: 0 1; margin-right: 1; }
    .unit-card.tier-haiku { border: round %(haiku)s; }
    .unit-card.tier-sonnet { border: round %(sonnet)s; }
    .unit-card.tier-opus { border: round %(opus)s; }
    #unit-cards:focus .unit-card.picked { background: %(selected)s; }
    #run-log { dock: bottom; height: 7; padding: 0 2; border-top: solid %(border)s; }
    #brief-main { height: 1fr; margin: 1 2 0 2; }
    #rail { width: 28; height: 100%%; border: none; padding: 0; background: $background; }
    #rail:focus { border: none; background-tint: transparent; }
    #rail > .option-list--option-highlighted { background: %(selected)s; color: %(text)s; text-style: none; }
    #rail:focus > .option-list--option-highlighted { background: %(selected)s; color: %(text)s; text-style: none; }
    #brief-editor { width: 1fr; height: 100%%; border-left: solid %(border)s; padding: 0 1; }
    #editor { height: 1fr; border: none; padding: 0; background: $background; }
    #editor:focus { border: none; background-tint: transparent; }
    #items { height: 1fr; border: none; padding: 0; background: $background; display: none; }
    #items:focus { border: none; background-tint: transparent; }
    #items > .option-list--option-highlighted { background: %(selected)s; color: %(text)s; text-style: none; }
    #items:focus > .option-list--option-highlighted { background: %(selected)s; color: %(text)s; text-style: none; }
    #proposal { height: auto; display: none; }
    #facts { width: 32; height: 100%%; padding: 0 1; border-left: solid %(border)s; }
    #recommendation { height: auto; padding: 0 2; }
    #critique { height: auto; max-height: 8; padding: 0 2; margin-top: 1; }
    ConfirmDialog, FormDialog, TextDialog, EditDialog, FlowDialog, FieldsDialog, FactsDialog, SettingsDialog, AdoptDialog, StartDialog,
    RunsDialog, SessionsDialog { align: center middle; background: $background 60%%; }
    .dialog { width: 70; height: auto; max-height: 80%%; background: %(card)s; border-left: thick %(you_bar)s; padding: 1 2; }
    .dialog.wide { width: 90%%; height: 80%%; }
    .dialog-title { text-style: bold; color: %(text)s; margin-bottom: 1; }
    .dialog Label { color: %(dim)s; }
    .dialog Input { border: none; border-bottom: solid %(border)s; height: 2; padding: 0; background: %(card)s; margin-bottom: 1; }
    .dialog Input:focus { border: none; border-bottom: solid %(you_bar)s; background: %(card)s; background-tint: transparent; }
    #dialog-editor { height: 1fr; border: none; background: %(card)s; }
    .form { max-height: 100%%; }
    .form-row { height: 1; }
    .form-row.steps { height: 5; margin: 1 0; }
    .form-row Label { width: 10; color: %(dim)s; }
    .dialog .form-row Input { height: 1; border: none; margin: 0; padding: 0; background: %(selected)s; width: 1fr; }
    .dialog .form-row Input:focus { border: none; background: %(selected)s; }
    .form-row Select { width: 1fr; }
    .form-row TextArea { height: 5; width: 1fr; background: %(selected)s; }
    #flow-critical { width: 1fr; }
    #flow-critical:focus { background: %(selected)s; }
    #flow-error, #form-error { height: auto; color: $error; }
    .form-fields { height: auto; max-height: 18; scrollbar-color: %(border)s; scrollbar-color-hover: %(dim)s;
                   scrollbar-color-active: %(dim)s; scrollbar-background: %(card)s; scrollbar-size-vertical: 1; }
    FactsDialog .form-row Label { width: 13; }
    .form-label { color: %(dim)s; margin-top: 1; }
    .dialog .form-line { height: 1; border: none; margin: 0; padding: 0; background: %(selected)s; }
    .dialog .form-line:focus { border: none; background: %(selected)s; }
    .form-text { height: 4; background: %(selected)s; }
    .surface { width: auto; margin-right: 2; }
    .surface:focus, #fact-live:focus { background: %(selected)s; }
    #fact-live { width: 1fr; }
    """ % C
    BINDINGS = [Binding("p", "show('projects')", "projects"), Binding("b", "show('brief')", "brief"),
                Binding("k", "show('backlog')", "backlog"), Binding("r", "show('run')", "run"),
                Binding("slash", "chat", "chat"), Binding("q", "ask_quit", "quit"),
                Binding("ctrl+c", "quit", "quit", priority=True)]

    def __init__(self, client, open_url=webbrowser.open):
        super().__init__()
        self.client = client
        self.open_url = open_url
        self.project = None
        self.run_id = None
        self.dirty = True
        self.connected = True
        self._refreshing = False
        self._run_watch = None
        self._idle = 0.0
        self._main_screen = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="topbar"):
            yield Static(mark(), id="mark", markup=False)
            with Vertical(id="header"):
                with Horizontal(classes="header-row"):
                    yield Static(paint("springer", "text", bold=True), id="brand", markup=False)
                    yield Static("", id="nav", markup=False)
                with Horizontal(classes="header-row"):
                    yield Static("", id="where", markup=False)
                    yield Static("", id="progress", markup=False)
        yield Static(LOST, id="banner", markup=False)
        with ContentSwitcher(initial="projects", id="panes"):
            yield ProjectsPane(id="projects-pane")
            yield BriefPane(id="brief-pane")
            yield BacklogPane(id="backlog-pane")
            yield RunPane(id="run-pane")
            yield ChatPane(id="chat-pane")
        yield ChatBar(id="chat-bar")
        with Vertical(id="footer"):
            yield Static("", id="statusline", markup=False)

    def on_mount(self):
        self.register_theme(THEME)
        self.theme = THEME.name
        self._main_screen = self.screen
        self.main.query_one("#panes", ContentSwitcher).current = "projects-pane"
        self.set_interval(REFRESH_SECONDS, self._tick)
        self.run_worker(self._watch("/v1/events"), name="daemon-stream")
        self.main.query_one("#projects").focus()

    def on_resize(self, event):
        for bar in self._main_screen.query(ChatBar) if self._main_screen else ():
            bar.cap(event.size.height)

    @property
    def main(self):
        """The screen the panes live on. App.query_one searches the screen on top, which
        is a dialog whenever one is open, and the panes must keep working under it."""
        return self._main_screen

    def spawn(self, coroutine):
        """Run a key's work in the background. A worker that raises would close the whole
        app, so a refusal or a lost daemon is shown on the screen here instead."""

        async def guarded():
            try:
                await coroutine
            except ApiError as exc:
                self.notify(self._explain(exc), severity="error")
            except ConnectionLost:
                self._set_connected(False)
                self.notify("The daemon did not answer, so nothing changed.", severity="error")
            except NoMatches:
                pass  # the screen is closing under this work

        return self.run_worker(guarded())

    # --- navigation ---

    def _pane(self, name=None):
        switcher = self.main.query_one("#panes", ContentSwitcher)
        return self.main.query_one(f"#{name}-pane") if name else self.main.query_one(f"#{switcher.current}")

    @property
    def showing(self):
        return self.main.query_one("#panes", ContentSwitcher).current.removesuffix("-pane")

    def show(self, name):
        self.main.query_one("#panes", ContentSwitcher).current = f"{name}-pane"
        self.main.query_one("#chat-bar").set_class(name == "chat", "open")
        self._pane(name).focus_main()
        self.mark_dirty()

    def action_ask_quit(self):
        """q is one key, beside the keys that change screens, so it asks. ctrl+c and quit
        typed in chat are meant, and leave at once."""
        self.spawn(self._ask_quit())

    async def _ask_quit(self):
        says = ["The daemon keeps running, so a run in progress carries on."]
        if self._pane("brief").unsaved():
            says.append("The text you have not saved in the brief is lost.")
        if self._pane("chat").unsent():
            says.append("The message you have not sent in chat is lost.")
        if await self.push_screen_wait(ConfirmDialog({"summary": "Quit Springer?", "consequences": says})):
            self.exit()

    def action_show(self, name):
        self.show(name)

    def action_chat(self):
        """Put the cursor in the input. The screen stays until something is typed."""
        self._pane("chat").focus_main()

    def chat_focused(self):
        """From the projects list, chat is about the highlighted project. It is opened before
        anything is typed, so a draft for the last project does not go to this one."""
        if self.showing == "projects":
            slug = self._pane().table_key(self.main.query_one("#projects", DataTable))
            if slug and slug != self.project:
                self._enter_project(slug)
                self.spawn(self.open_project(slug, show=False))

    def open_chat(self):
        """The conversation, with what was selected on the screen it was opened from."""
        self._pane("chat").opened_from(self.showing, self._pane().selection())
        self.show("chat")

    def leave_input(self):
        self._pane().focus_main()

    def select_run(self, run_id):
        self.run_id = run_id
        if self._run_watch:
            self._run_watch.cancel()
            self._run_watch = None
        try:
            self._pane("run").reset_log()
        except NoMatches:
            pass  # not mounted yet
        if run_id:
            path = run_path(self.project, run_id) + "/events"
            self._run_watch = self.run_worker(self._watch(path, resume=True), name="run-stream")

    def _enter_project(self, slug):
        if slug != self.project:
            self._pane("chat").leave_project()
            self.project = slug
            self.select_run(None)

    async def open_project(self, slug, show=True):
        self._enter_project(slug)
        project = await self.client.get(f"/v1/projects/{slug}")
        run = project["active_run"]
        runs = await self.client.get(f"/v1/projects/{slug}/runs")
        run_id = run["run_id"] if run else (runs[0]["run_id"] if runs else None)
        self.select_run(run_id)
        if show:
            self.show("run" if run_id else "brief")

    async def open_design(self):
        session = await self.client.get(f"/v1/projects/{self.project}/design-session")
        self.open_url(session["url"])

    # --- writes: one path, with the confirmation flow ---

    async def apply(self, kind, args=None, project=None, run_id=None, reraise=False, reviewed=False, busy=None):
        """Send an operation. A change that needs confirming shows the API's preview,
        and on yes is sent again with its token. reviewed means the person already
        confirmed a fuller review of this exact change (e.g. the adopt screen), so the
        generic preview is not shown a second time. busy is said when the daemon takes
        longer than a moment, so a slow change never looks like nothing happened.
        Returns the outcome, or None."""
        op_id = str(uuid.uuid4())
        try:
            outcome = await self._slow(busy, self.client.op(kind, args, project, run_id, op_id=op_id))
            if outcome["status"] == "needs_confirmation":
                if not reviewed and not await self.push_screen_wait(ConfirmDialog(outcome["preview"])):
                    return None
                outcome = await self._slow(busy, self.client.op(kind, args, project, run_id,
                                                                confirm_token=outcome["confirm_token"], op_id=op_id))
        except ApiError as exc:
            if reraise:
                raise
            self.notify(self._explain(exc), severity="error")
            return None
        except ConnectionLost:
            self._set_connected(False)
            self.notify("The daemon did not answer, so nothing changed.", severity="error")
            return None
        self.mark_dirty()
        return outcome

    async def _slow(self, busy, request):
        timer = self.set_timer(BUSY_AFTER_SECONDS, lambda: self.notify(busy or "Working on it.", timeout=8))
        try:
            return await request
        finally:
            timer.stop()

    def _explain(self, exc):
        if exc.code == "critique_errors":
            return "Start is blocked: " + "; ".join(e["message"] for e in exc.details["critique"]["errors"])
        return exc.message

    # --- refresh ---

    def mark_dirty(self):
        self.dirty = True

    async def _tick(self):
        self._idle += REFRESH_SECONDS
        if self._idle >= IDLE_REFRESH_SECONDS:
            self.dirty = True  # elapsed times move with no event
        if self.dirty and not self._refreshing:
            self.dirty = False
            self._idle = 0.0
            self._refreshing = True
            self.run_worker(self._refresh(), exclusive=False, name="refresh")

    async def _refresh(self):
        try:
            await self._refresh_topbar()
            await self._pane().load()
            self._set_connected(True)
        except ConnectionLost:
            self._set_connected(False)
        except ApiError as exc:
            self.notify(exc.message, severity="error")
        except NoMatches:
            pass  # the screen is closing under this refresh
        finally:
            self._refreshing = False

    async def _refresh_topbar(self):
        state = await self.client.get("/v1/daemon")
        usage = await self.client.get("/v1/usage")
        status = []
        if usage:
            used = usage[0]["used_fraction"]
            resets = calendar.timegm(time.strptime(usage[0]["resets_at"], "%Y-%m-%dT%H:%M:%SZ"))
            status += [chip("window", "unknown" if used is None else f"{used:.0%}"),
                       chip("resets", time.strftime("%H:%M", time.localtime(resets)))]
        where = " · ".join(x for x in (self.project, self.run_id) if x)
        self.main.query_one("#where", Static).update(paint(where, "dim"))
        current = self.showing
        tabs = []
        for key, name in (("p", "projects"), ("b", "brief"), ("k", "backlog"), ("r", "run"), ("/", "chat"), ("q", "quit")):
            tabs += [paint("  " if tabs else "")]
            tabs += [paint(f"{key} ", "dim"), paint(name, "text" if name == current else "dim", bold=name == current)]
        progress = paint("")
        if self.run_id and self.project:
            path = run_path(self.project, self.run_id)
            run = await self.client.get(path)
            metrics = await self.client.get(path + "/metrics")
            total = sum(run["units"].values())
            status += [chip("running", str(len(run["in_flight"]))), chip("done", f"{run['units'].get('done', 0)}/{total}"),
                       chip("list price", f"${metrics['list_price_spend_usd']:.2f}")]
            progress = self._progress(run)
        status.append(chip("daemon", state["state"]))
        self.main.query_one("#nav", Static).update(join(*tabs))
        self.main.query_one("#progress", Static).update(progress)
        separated = []
        for index, part in enumerate(status):
            separated += [paint("  ·  ", "dim")] if index else []
            separated.append(part)
        self.main.query_one("#statusline", Static).update(join(*separated))

    def _progress(self, run):
        """Phase, stones, and any state that changes what the run is doing."""
        complete = run.get("complete", False)
        laid = stones_laid(run["active_phase"], complete)
        cancelled = run["active_phase"] == "cancelled"
        parts = [paint("cancelled" if cancelled else "complete" if complete else run["active_phase"], "stone")]
        if laid is not None and not cancelled:
            parts.append(paint(f"  ·  {laid} of {STONES} stones laid", "dim"))
        if run["paused"]:
            parts.append(paint("  ·  PAUSED", "text", bold=True))
        if run["waiting_on"] == "usage_window":
            parts.append(paint("  ·  waiting on usage window", "stone"))
        elif run["waiting_on"] == "provisioning":
            parts.append(paint("  ·  waiting on provisioning", "you"))
        return join(*parts)

    def _set_connected(self, connected):
        if connected != self.connected:
            self.connected = connected
            # A query and not query_one: this runs inside except clauses, and a screen
            # closing under it must not raise from there.
            self.main.query("#banner").set_class(not connected, "lost")
            if connected:
                self.mark_dirty()

    async def _watch(self, path, resume=False):
        """Follow a stream for the life of the app. Any frame means something changed,
        and a drop reconnects at the last cursor, so nothing is missed."""
        cursor = None
        while True:
            try:
                kwargs = {"params": {"after": cursor}} if resume and cursor else {}
                async for event, _, frame_id in self.client.stream(path, **kwargs):
                    self._set_connected(True)
                    if frame_id:
                        cursor = frame_id
                    if event not in QUIET_EVENTS:
                        self.mark_dirty()
                await asyncio.sleep(RETRY_SECONDS)
            except ConnectionLost:
                self._set_connected(False)
                await asyncio.sleep(RETRY_SECONDS)
            except ApiError:
                await asyncio.sleep(RETRY_SECONDS)
            except NoMatches:
                return  # the screen is closing under this stream
