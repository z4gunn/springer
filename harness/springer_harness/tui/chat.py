"""Chat: an input under every screen, which grows with what is typed, and a screen that is
the conversation, which opens at the first character. A reply is shown as it is written. The
daemon keeps the conversation, so this holds only what is on screen and the drafts not yet
sent."""

import asyncio
import base64
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

from pygments.token import Token
from textual.app import ComposeResult
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.highlight import HighlightTheme, highlight
from textual.message import Message
from textual.widgets import Input, Markdown, OptionList, Select, Static, TextArea
from textual.widgets.markdown import MarkdownFence
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from .client import ApiError, ConnectionLost, run_path
from .dialogs import Dialog
from .panes import Pane
from .theme import TIERS, chip, join, keys, lines, paint

COMMANDS = {
    "/help": "what chat can do, and its keys",
    "/new": "start a new conversation",
    "/sessions": "open an earlier conversation",
    "/bug": "file a bug: describe it, and attach a screenshot",
    "/feature": "request a feature",
    "/fix": "get a problem fixed: chat proposes a polish run, which opens a PR",
    "/attach": "attach a file by its path: an image, or text such as a log",
    "/model": "haiku, sonnet, or opus, for this conversation",
    "/stop": "stop the reply being written",
    "/quit": "leave springer",
}
QUIT_WORDS = {"q", "quit", "exit", "/q", "/quit", "/exit"}
EMPTY = ("Ask about the code, the run, or the backlog. For example:\n\n"
         "  How does sign-in work here?\n  Why is the run waiting?\n  What is left above the MVP line?\n\n"
         "Chat reads the project. It files a bug or a feature request, or starts a fix, when you\n"
         "confirm its card, and ctrl+v attaches a screenshot. /help lists the rest.")
HELP = ("Chat answers from the project's files and the run's records. When you confirm its card, it files\n"
        "a bug or a feature request, or starts a fix: a polish run that writes the change and opens a PR,\n"
        "and waits in a queue while another run is in progress. Chat changes nothing else itself.\n\n"
        + "\n".join(f"  {name:10} {what}" for name, what in COMMANDS.items())
        + "\n\n  enter      send\n  ctrl+j     new line\n  ctrl+v     attach the image on the clipboard\n"
          "             (dragging a file in, or pasting its path, attaches it too)\n"
          "  backspace  on an empty input, removes the last attachment\n"
          "  tab        to the card chat proposed, and back\n  ctrl+o     show or fold what was read\n"
          "  page up    scroll back, page down forward\n  esc        stop the reply, or leave chat when there is none")
UNREAD = object()  # no project is named this, so the next load reads the conversation again
CARD_TITLES = {"backlog.add_bug": "File a bug", "backlog.add_story": "Request a feature", "run.fix": "Start a fix",
               "run.drop_fix": "Take a fix out of the queue"}
CARD_VERBS = {"backlog.add_bug": "file it", "backlog.add_story": "file it", "run.fix": "start it",
              "run.drop_fix": "drop it"}
PROPOSAL_START = "```springer-proposal"
PICTURED = 200  # the entries drawn when a conversation opens, newest kept
VERBS = {"Read": ("read", "file"), "Grep": ("ran", "search"), "Glob": ("listed", "pattern")}


def tools_line(tools):
    """Several lookups as one line: read 4 files, searched "exportRows"."""
    parts = []
    for name in dict.fromkeys(t["name"] for t in tools):
        mine = [t["detail"] for t in tools if t["name"] == name]
        if name == "Grep" and len(mine) == 1:
            parts.append(f'searched "{mine[0][:40]}"')
            continue
        verb, noun = VERBS.get(name, (f"used {name}", "time"))
        plural = "" if len(mine) == 1 else "es" if noun.endswith("ch") else "s"
        parts.append(f"{verb} {len(mine)} {noun}{plural}")
    return ", ".join(parts)


def clipboard_image():
    """The image on the clipboard as PNG bytes, or None. Terminals paste only text, so the
    image is read from the system: osascript on macOS, wl-paste or xclip elsewhere."""
    if sys.platform == "darwin":
        done = subprocess.run(["osascript", "-e", "the clipboard as «class PNGf»"], capture_output=True, text=True,
                              timeout=10)
        found = re.search(r"«data PNGf([0-9A-Fa-f]+)»", done.stdout)
        return bytes.fromhex(found.group(1)) if found else None
    for command in (["wl-paste", "--type", "image/png"], ["xclip", "-selection", "clipboard", "-t", "image/png", "-o"]):
        if shutil.which(command[0]):
            done = subprocess.run(command, capture_output=True, timeout=10)
            if done.returncode == 0 and done.stdout.startswith(b"\x89PNG"):
                return done.stdout
    return None


def pasted_files(text):
    """The files a paste names, when it is nothing but paths: what a terminal pastes when a
    file is dragged onto it (quoted, or with escaped spaces, or a file:// URL). None when
    the paste is ordinary text."""
    text = text.strip()
    if not text or "\n" in text or len(text) > 4000:
        return None
    try:
        words = shlex.split(text)
    except ValueError:
        return None
    paths = []
    for word in words:
        if word.startswith("file://"):
            word = unquote(urlparse(word).path)
        path = Path(word).expanduser()
        if not path.is_absolute() or not path.is_file():
            return None
        paths.append(path)
    return paths or None


def card_title(args):
    """What a card is about, in one line: a title, or a fix's items or issue."""
    if args.get("title"):
        return args["title"]
    if args.get("story_ids"):
        return ", ".join(args["story_ids"])
    if args.get("fix_id"):
        return args["fix_id"]
    issue = next((line.strip() for line in (args.get("issue") or "").splitlines() if line.strip()), "")
    return issue if len(issue) <= 80 else issue[:80] + "…"


def proposed_line(entry):
    said = {"open": "waiting for you below", "applied": "done", "dismissed": "dismissed"}[entry["state"]]
    result = entry.get("result") or {}
    if result.get("story_id"):
        said = f"filed as {result['story_id']}"
    elif result.get("fix_id"):
        said = {"dropped": "dropped"}.get(result.get("state")) or \
            (f"started {result['run_id']}" if result.get("run_id") else "queued")
    return join(paint(f"proposed: {CARD_TITLES.get(entry['op'], entry['op']).lower()}, ", "dim"),
                paint(card_title(entry["args"]), "text"), paint(f"  ({said})", "dim"))


class ChatInput(TextArea):
    """Enter sends and ctrl+j breaks the line. shift+enter breaks it too, in a terminal
    that tells the two apart."""

    class Sent(Message):
        pass

    AWAY = "/ to ask about this project"
    HERE = "Ask about this project. / for commands."

    def on_focus(self):
        self.placeholder = self.HERE
        self.app.chat_focused()

    def on_blur(self):
        try:
            here = self.app.showing == "chat"
        except NoMatches:
            return  # the app is closing
        self.placeholder = "tab to type" if here else self.AWAY

    async def _on_key(self, event):
        pane = self.screen.query_one(ChatPane)
        act = {"ctrl+j": lambda: self.insert("\n"), "shift+enter": lambda: self.insert("\n"),
               "ctrl+v": pane.attach_clipboard}
        if event.key == "backspace" and not self.text and pane.attached:
            act["backspace"] = pane.detach_last
        if self.app.showing == "chat":
            act |= {"enter": lambda: self.post_message(self.Sent()), "escape": pane.action_leave, "tab": pane.complete,
                    "ctrl+o": pane.action_tools, "pageup": lambda: pane.scroll(-1), "pagedown": lambda: pane.scroll(1)}
        else:  # under another screen: enter opens the conversation, and the rest goes back to that screen
            act |= {"enter": self.app.open_chat, "escape": self.app.leave_input, "tab": self.app.leave_input}
        act = act.get(event.key)
        if act is None:
            await super()._on_key(event)
            return
        event.stop()
        event.prevent_default()
        act()

    async def _on_paste(self, event):
        files = pasted_files(event.text)
        if files is None:
            return  # TextArea's own handler, which Textual calls next, types it
        event.stop()
        event.prevent_default()
        self.screen.query_one(ChatPane).attach_files(files)


class ChatBar(Vertical):
    """The input, under every screen. The first character typed opens the conversation."""

    def compose(self) -> ComposeResult:
        yield Static("", id="chat-commands", markup=False)
        yield Static("", id="chat-attached", markup=False)
        with Horizontal(id="prompt"):
            yield Static(paint("› ", "you", bold=True), id="prompt-mark")
            yield ChatInput(id="chat", highlight_cursor_line=False, placeholder=ChatInput.AWAY)
        with Horizontal(id="chat-status"):
            yield Static("", id="chat-facts", markup=False)
            yield Static("", id="chat-keys", markup=False)

    def on_mount(self):
        self.cap(self.app.size.height)

    def cap(self, rows):
        """Two fifths of the terminal at most, then the input scrolls. Both heights are set
        because a frame that fits its content does not see the content's own limit."""
        most = max(3, rows * 2 // 5)
        self.query_one(ChatInput).styles.max_height = most
        self.query_one("#prompt").styles.max_height = most + 2  # its two rules

    def on_text_area_changed(self, _):
        box = self.query_one(ChatInput)
        self.screen.query_one(ChatPane).typed()
        if box.has_focus and box.text and self.app.showing != "chat":
            self.app.open_chat()

    def on_chat_input_sent(self, _):
        self.screen.query_one(ChatPane).submit()


class StoneTheme(HighlightTheme):
    """Code in stone. The stock theme paints keywords in the accent, which here would
    read as needing you."""

    STYLES = {Token.Comment: "$foreground 55%", Token.Keyword: "$secondary", Token.Literal.String: "$success",
              Token.Literal.Number: "$foreground", Token.Name: "$foreground"}


class Fence(MarkdownFence):
    @classmethod
    def highlight(cls, code, language, ansi=False, dark=False):
        return highlight(code, language=language or None, theme=StoneTheme)


class Reply(Markdown):
    BLOCKS = {**Markdown.BLOCKS, "fence": Fence, "code_block": Fence}


class Row(Horizontal):
    """One entry: who, then what."""

    def __init__(self, who, body, color="dim", **kwargs):
        super().__init__(classes=f"chat-row {kwargs.pop('classes', '')}".strip(), **kwargs)
        self.who, self.body, self.color = who, body, color

    def compose(self) -> ComposeResult:
        yield Static(paint(self.who, self.color), classes="chat-who")
        yield self.body


class ToolRow(Static):
    def __init__(self, tools, expanded):
        super().__init__("", classes="chat-tools", markup=False)
        self.tools, self.expanded = list(tools), expanded

    def on_mount(self):
        self.draw()

    def draw(self):
        head = join(paint("▾ " if self.expanded else "▸ ", "stone"), paint(tools_line(self.tools), "dim"))
        rows = [paint(f"    {t['name'].lower()}  {t['detail']}", "dim") for t in self.tools] if self.expanded else []
        self.update(lines([head, *rows]))


class ProposalCard(Static, can_focus=True):
    """What chat proposes, waiting for the person's key. Its keys work only while it has
    the cursor, so a y typed in a message never files anything."""

    BINDINGS = [Binding("y", "apply", "file"), Binding("e", "edit", "edit"), Binding("n", "dismiss", "dismiss"),
                Binding("escape", "back", "back", show=False), Binding("tab", "back", "back", show=False)]

    def __init__(self, **kwargs):
        super().__init__("", markup=False, **kwargs)
        self.proposal, self.waiting = None, 0

    def show(self, proposal, waiting):
        self.proposal, self.waiting = proposal, waiting
        self.display = proposal is not None
        self._draw(self.has_focus)

    def _draw(self, focused):
        proposal = self.proposal
        if proposal is None:
            return
        args = proposal["args"]
        head = [paint(CARD_TITLES.get(proposal["op"], proposal["op"]), "you", bold=True)]
        if args.get("severity"):
            head.append(paint(f"  {args['severity']}", "text"))
        if self.waiting > 1:
            head.append(paint(f"  1 of {self.waiting}", "dim"))
        pane = self.screen.query_one(ChatPane)
        if proposal["op"] == "run.fix":
            body = [join(*head)]
            if args.get("story_ids"):
                body.append(paint("fixes " + ", ".join(args["story_ids"]), "text", bold=True))
            running = pane.running
            body.append(paint(f"waits for {running} to end, then a polish run writes it and opens a PR" if running
                              else "a polish run writes it and opens a PR", "dim"))
            description = (args.get("issue") or "").strip().splitlines()
        elif proposal["op"] == "run.drop_fix":
            body = [join(*head), paint(args["fix_id"], "text", bold=True),
                    paint("it never starts. A fix already started is a run: cancel it on the run screen (r)", "dim")]
            description = []
        else:
            body = [join(*head), paint(args["title"], "text", bold=True)]
            description = args.get("description", "").strip().splitlines()
        body += [paint(line, "stone") for line in description[:8]]
        if len(description) > 8:
            body.append(paint(f"… {len(description) - 8} more lines, e shows them", "dim"))
        attached = pane.names(args.get("attachments") or [])
        if attached:
            body.append(paint("attaches " + ", ".join(attached), "dim"))
        verb = "queue it" if proposal["op"] == "run.fix" and pane.running else CARD_VERBS.get(proposal["op"], "apply it")
        hint = keys(("y", verb), ("e", "edit"), ("n", "dismiss"), ("tab", "back to typing")) if focused \
            else keys(("tab", "to this card"))
        self.update(lines([*body, paint(""), hint]))

    def on_focus(self):
        self._draw(True)

    def on_blur(self):
        self._draw(False)

    def action_apply(self):
        self.screen.query_one(ChatPane).decide(self.proposal, "apply")

    def action_dismiss(self):
        self.screen.query_one(ChatPane).decide(self.proposal, "dismiss")

    def action_edit(self):
        pane = self.screen.query_one(ChatPane)
        if self.proposal["op"] == "run.drop_fix":
            self.app.notify("There is nothing to edit: y drops it, n keeps it.")
            return
        self.app.spawn(pane.edit(self.proposal))

    def action_back(self):
        self.screen.query_one(ChatPane).input.focus()


class ProposalDialog(Dialog):
    """A card's fields, to change before filing. Returns the args, or None."""

    BINDINGS = [Binding("ctrl+s", "save", "file", priority=True), Binding("escape", "cancel", "cancel")]

    def __init__(self, proposal):
        super().__init__()
        self.proposal = proposal

    def compose(self) -> ComposeResult:
        args = self.proposal["args"]
        with Vertical(classes="dialog wide"):
            yield Static(CARD_TITLES.get(self.proposal["op"], self.proposal["op"]), classes="dialog-title", markup=False)
            if self.proposal["op"] == "run.fix":
                if args.get("story_ids"):
                    yield Input(" ".join(args["story_ids"]), id="card-items", placeholder="backlog item ids")
                else:
                    yield TextArea(args.get("issue") or "", id="dialog-editor")
                yield Static(keys(("tab", "next field"), ("ctrl+s", "start it"), ("esc", "cancel")), classes="hint")
                return
            yield Input(args["title"], id="card-title", placeholder="one specific sentence")
            if "severity" in args:
                yield Select([(s, s) for s in ("critical", "high", "medium", "low")], value=args["severity"],
                             id="card-severity", allow_blank=False, compact=True)
            yield TextArea(args.get("description", ""), id="dialog-editor")
            yield Static(keys(("tab", "next field"), ("ctrl+s", "file it"), ("esc", "cancel")), classes="hint")

    def action_save(self):
        if self.proposal["op"] == "run.fix":
            self._save_fix()
            return
        args = {**self.proposal["args"], "title": self.query_one("#card-title", Input).value.strip(),
                "description": self.query_one("#dialog-editor", TextArea).text.strip()}
        if "severity" in args:
            args["severity"] = self.query_one("#card-severity", Select).value
        if not args["title"]:
            self.app.notify("Give it a title first.")
            return
        self.dismiss(args)

    def _save_fix(self):
        if self.proposal["args"].get("story_ids"):
            items = self.query_one("#card-items", Input).value.replace(",", " ").split()
            args = {"issue": None, "story_ids": items}
        else:
            args = {"issue": self.query_one("#dialog-editor", TextArea).text.strip() or None, "story_ids": []}
        if not (args["issue"] or args["story_ids"]):
            self.app.notify("Say what to fix first.")
            return
        self.dismiss(args)


class SessionsDialog(Dialog):
    """The project's conversations. Returns a session id, "" for a new one, or None."""

    def __init__(self, sessions):
        super().__init__()
        self.sessions = sessions

    def compose(self) -> ComposeResult:
        options = [Option(paint("new conversation", "stone"), id="new")]
        options += [Option(join(paint(s["title"], "text"), paint(f"  {s['updated_at'][:16].replace('T', ' ')} UTC  "
                                                                 f"{s['model']}  ${s['cost_usd']:.2f}", "dim")),
                           id=s["session_id"]) for s in self.sessions]
        with Vertical(classes="dialog wide"):
            yield Static("Conversations", classes="dialog-title", markup=False)
            yield OptionList(*options, id="sessions-list")
            yield Static(keys(("enter", "open"), ("esc", "close")), classes="hint")

    def on_option_list_option_selected(self, event):
        self.dismiss("" if event.option.id == "new" else event.option.id)


class ChatPane(Pane):
    read_clipboard = staticmethod(clipboard_image)  # a test replaces it
    BINDINGS = [Binding("escape", "leave", "leave"), Binding("ctrl+o", "tools", "tools")]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.project = None
        self.session = None  # the conversation's summary, None before its first message
        self.model = None  # chosen before the conversation exists
        self.about = None  # what was selected on the screen chat was opened from
        self.came_from = "projects"
        self.expanded = False
        self.drafts = {}  # (project, conversation): (text, attachments)
        self.attached = []  # files attached to the message being written
        self.known = {}  # attachment id: its name, for a card that names one
        self.cards = []  # proposals waiting for the person's key
        self.running = None  # the run a fix card would wait for, read while one is shown
        self._send_on_load = False  # enter was pressed before the conversation was read
        self._drawn = 0  # entries on screen
        self._reply = None  # the worker following a reply
        self._live = None  # the passage being written
        self._live_text = ""
        self._live_tools = None

    def compose(self) -> ComposeResult:
        yield VerticalScroll(id="chat-log")
        yield ProposalCard(id="chat-card")
        yield Static("", id="chat-needs-you", markup=False)

    @property
    def log_view(self):
        return self.query_one("#chat-log", VerticalScroll)

    @property
    def input(self):
        return self.screen.query_one("#chat", ChatInput)

    def focus_main(self):
        self.input.focus()

    @property
    def busy(self):
        return self._reply is not None or bool(self.session and self.session["busy"])

    # --- opening ---

    def opened_from(self, screen, about):
        """Chat opened from another screen, with what was selected there. It goes with the
        next message."""
        self.came_from = screen
        self.about = about
        self._status()

    async def load(self):
        if self.app.project != self.project:
            self._forget()
            project = self.app.project
            found = await self.client.get(f"/v1/projects/{project}/chats") if project else []
            if project != self.app.project:  # another project was opened meanwhile
                self.app.mark_dirty()
                return
            self.project = project
            await self._open(found[0] if found else None)
            if self._send_on_load:
                self.submit()
        elif self.session and self._reply is None:
            # A reply another client asked for, one this screen left, or the daemon's
            # notice, such as the PR a fix opened.
            await self._refetch()
        await self._read_running()
        await self._needs_you()
        self._status()

    async def _read_running(self):
        """A fix card says whether it starts now or waits, so the active run is read
        while one is shown."""
        if not any(c["op"] == "run.fix" for c in self.cards):
            return
        project = await self.client.get(f"/v1/projects/{self.project}")
        running = (project.get("active_run") or {}).get("run_id")
        if running != self.running:
            self.running = running
            card = self.query_one(ProposalCard)
            card.show(card.proposal, card.waiting)

    async def _open(self, session):
        self._forget()
        self.session, self.model = session, None
        await self.log_view.remove_children()
        if not self.input.text and not self.attached:  # what was typed while this loaded stays
            unsent = self.drafts.pop((self.project, None), None)  # typed before its conversation was known
            text, self.attached = self.drafts.pop(self._key(), None) or unsent or ("", [])
            self.input.text = text
            self.input.move_cursor(self.input.document.end)
            self._show_attached()
        self._show_cards([])
        if session:
            await self._refetch()
        else:
            await self._note(EMPTY if self.project else "Open a project first: esc, then pick one and press enter.")
        self._status()

    def _forget(self):
        """Stop following a reply. The daemon finishes and saves it."""
        if self._reply is not None:
            self._reply.cancel()
        self._reply = self._live = self._live_tools = None
        self._live_text, self._drawn = "", 0

    def _key(self):
        return self.project, self.session["session_id"] if self.session else None

    def set_aside(self):
        """Keep what is typed for this conversation, and clear the input for another."""
        if self.input.text.strip() or self.attached:
            self.drafts[self._key()] = (self.input.text, self.attached)
        self.input.text, self.attached = "", []
        self._show_attached()

    def unsent(self):
        return bool(self.input.text.strip() or self.attached or self.drafts)

    def leave_project(self):
        """Another project is opening. Coming back before its conversation is read must
        still read this one again, so nothing here counts as loaded."""
        if self.project != self.app.project:  # typed before this project's conversation was read
            self._forget()
            self.project, self.session = self.app.project, None
        self.set_aside()
        self._forget()
        self.project, self.session = UNREAD, None

    # --- drawing ---

    async def _refetch(self):
        """Draw what the daemon has saved and this screen has not drawn."""
        key = self._key()
        view = await self.client.get(f"/v1/projects/{self.project}/chats/{self.session['session_id']}")
        if key != self._key():
            return  # another conversation was opened meanwhile
        entries = view.pop("entries")
        self.session = view
        for entry in entries:
            self.known.update({a["attachment_id"]: a["name"] for a in entry.get("attachments") or []})
        first = self._drawn == 0
        if first and len(entries) > PICTURED:
            self._drawn = len(entries) - PICTURED
        fresh, self._drawn = entries[self._drawn:], len(entries)
        with self.app.batch_update():
            for live in self.query(".live"):
                await live.remove()
            self._live = self._live_tools = None
            self._live_text = ""
            await self._draw(fresh)
        for entry in entries:  # a decision changes a line already drawn
            if entry["kind"] == "proposal" and entry["state"] != "open":
                for line in self.query(f"#proposed-{entry['proposal_id']}"):
                    line.update(proposed_line(entry))
        self._show_cards([e for e in entries if e["kind"] == "proposal" and e["state"] == "open"])
        self._status()

    async def _draw(self, entries):
        rows, tools = [], []
        for entry in [*entries, None]:
            if entry and entry["kind"] == "tool":
                tools.append(entry)
                continue
            if tools:
                rows.append(ToolRow(tools, self.expanded))
                tools = []
            if entry is None:
                break
            if entry["kind"] == "you":
                about = [paint(f"\nabout {entry['about']}", "dim")] if entry.get("about") else []
                files = [a["name"] for a in entry.get("attachments") or []]
                files = [paint("\nattached " + ", ".join(files), "dim")] if files else []
                rows.append(Row("you", Static(join(paint(entry["text"], "text"), *files, *about), markup=False)))
            elif entry["kind"] == "proposal":
                rows.append(Static(proposed_line(entry), classes="chat-tools", markup=False,
                                   id=f"proposed-{entry['proposal_id']}"))
            elif entry["kind"] == "chat":
                rows.append(Row("chat", Reply(entry["text"], open_links=False), "stone"))
                if entry.get("commit"):
                    rows.append(Static(paint(f"read at {entry['commit']}", "dim"), classes="chat-tools", markup=False))
            else:
                rows.append(Static(paint(entry["text"], "error" if entry.get("error") else "dim"), classes="chat-tools",
                                   markup=False))
        await self._mount(*rows)

    async def _mount(self, *rows):
        """Add rows, following the end only when the person is already reading there."""
        view = self.log_view
        at_end = view.max_scroll_y - view.scroll_y <= 2
        if rows:
            await view.mount(*rows)
        if at_end:
            view.scroll_end(animate=False)

    async def _note(self, text):
        """A line from this screen and not from the conversation, so it is not saved."""
        await self._mount(Static(paint(text, "dim"), classes="chat-note", markup=False))

    async def _needs_you(self):
        gates = []
        if self.app.run_id and self.project:
            run = await self.client.get(run_path(self.project, self.app.run_id))
            gates = [g["id"] for g in run["open_gates"]]
        line = self.query_one("#chat-needs-you", Static)
        line.display = bool(gates)
        if gates:
            what = f"{gates[0]} needs you" if len(gates) == 1 else f"{len(gates)} decisions need you"
            line.update(join(paint(f"┃ {what}", "you"), paint("   esc, then r to answer", "dim")))

    def _status(self):
        session = self.session or {}
        parts = [chip("model", session.get("model") or self.model or "sonnet")]
        if session:
            parts += [chip("context", f"{session['context_percent']:.0f}%"), chip("cost", f"${session['cost_usd']:.2f}")]
        if self.about:
            parts.append(chip("about", self.about))
        shown = []
        for part in parts:
            shown += [paint("  ·  ", "dim"), part] if shown else [part]
        self.screen.query_one("#chat-facts", Static).update(join(*shown))
        self.screen.query_one("#chat-keys", Static).update(keys(("esc", "stop" if self.busy else "leave")))

    # --- keys ---

    def scroll(self, pages):
        self.log_view.scroll_relative(y=pages * max(1, self.log_view.size.height - 2), animate=False)

    def action_tools(self):
        self.expanded = not self.expanded
        for row in self.query(ToolRow):
            row.expanded = self.expanded
            row.draw()

    def action_leave(self):
        if self.busy:
            self.app.spawn(self._stop())
        else:
            self.app.show(self.came_from)

    def _matches(self):
        text = self.input.text
        return [c for c in COMMANDS if c.startswith(text)] if re.fullmatch(r"/[a-z]*", text) else []

    def complete(self):
        matches = self._matches()
        if matches:
            self.input.text = matches[0] + (" " if matches[0] in ("/model", "/bug", "/feature", "/fix", "/attach") else "")
            self.input.move_cursor(self.input.document.end)
        elif self.cards:
            self.query_one(ProposalCard).focus()

    # --- cards ---

    def _show_cards(self, waiting):
        self.cards = waiting
        card = self.query_one(ProposalCard)
        had = card.has_focus
        card.show(waiting[0] if waiting else None, len(waiting))
        # The card takes rows from the conversation or gives them back, so it is laid out again.
        self.log_view.refresh(layout=True)
        self.call_after_refresh(self.log_view.scroll_end, animate=False)
        if not waiting:
            if had:
                self.input.focus()
        elif self.app.showing == "chat" and not self.input.text.strip() and self.input.has_focus:
            card.focus()  # the person is waiting on the reply, so its card takes the keys

    def names(self, attachment_ids):
        return [self.known.get(a, a) for a in attachment_ids]

    def decide(self, proposal, action, args=None):
        self.app.spawn(self._decide(proposal, action, args))

    async def _decide(self, proposal, action, args=None):
        session = self.session["session_id"]
        decided = await self.client.post("/v1/chat/proposals", {
            "project": self.project, "session_id": session, "proposal_id": proposal["proposal_id"], "action": action,
            "args": args})
        if decided["state"] == "applied":
            result = decided["result"]
            if result.get("story_id"):
                self.app.notify(f"Filed {result['story_id']}.")
            elif result.get("state") == "dropped":
                self.app.notify(f"Dropped {result['fix_id']}.")
            elif result.get("run_id"):
                self.app.notify(f"Started {result['run_id']}.")
            else:
                self.app.notify(f"Queued behind {result.get('waits_for') or 'the run in progress'}.")
            self.app.mark_dirty()
        if self.session and self.session["session_id"] == session:
            await self._refetch()

    async def edit(self, proposal):
        args = await self.app.push_screen_wait(ProposalDialog(proposal))
        if args is not None:
            await self._decide(proposal, "apply", args)
        else:
            self.query_one(ProposalCard).focus()

    # --- attachments ---

    def _show_attached(self):
        line = self.screen.query_one("#chat-attached", Static)
        line.display = bool(self.attached)
        if self.attached:
            line.update(join(paint("attached  ", "dim"), paint("  ·  ".join(a["name"] for a in self.attached), "text"),
                             paint("    backspace on an empty input removes the last", "dim")))

    def attach_clipboard(self):
        self.app.spawn(self._add_clipboard())

    async def _add_clipboard(self):
        data = await asyncio.to_thread(self.read_clipboard)
        if not data:
            self.app.notify("There is no image on the clipboard. Copy a screenshot first, or paste a file's path.")
            return
        await self._add_file(f"clipboard-{len(self.attached) + 1}.png", data)

    def attach_files(self, paths):
        self.app.spawn(self._add_files(paths))

    async def _add_files(self, paths):
        for path in paths:
            try:
                data = await asyncio.to_thread(Path(path).read_bytes)
            except OSError as exc:
                self.app.notify(f"Could not read {path}: {exc.strerror}", severity="error")
                continue
            await self._add_file(Path(path).name, data)

    async def _add_file(self, name, data):
        if not self.app.project:
            self.app.notify("Open a project first.")
            return
        record = await self.client.post(f"/v1/projects/{self.app.project}/attachments",
                                        {"name": name, "data": base64.b64encode(data).decode()})
        self.attached.append(record)
        self.known[record["attachment_id"]] = record["name"]
        self._show_attached()
        if self.app.showing != "chat":
            self.app.open_chat()
        self.input.focus()

    def detach_last(self):
        self.attached.pop()
        self._show_attached()

    def typed(self):
        self._send_on_load = False
        found = self._matches()
        listing = self.screen.query_one("#chat-commands", Static)
        listing.display = bool(found)
        listing.update(lines([join(paint(f"{c:11}", "text"), paint(COMMANDS[c], "dim")) for c in found]))

    def on_markdown_link_clicked(self, event):
        """Only a web link opens. A path the reply cites is for reading."""
        if event.href.startswith(("https://", "http://")):
            self.app.open_url(event.href)

    # --- sending ---

    def submit(self):
        text = self.input.text.strip()
        if not text:
            return
        if text.lower() in QUIT_WORDS:
            self.app.exit()
            return
        if self.project != self.app.project:
            self._send_on_load = True  # it goes to the conversation being read
            return
        command = text.split()[0]
        intent = {"/bug": "bug", "/feature": "feature", "/fix": "fix"}.get(command)
        if intent and len(text.split()) > 1 and self.project and not self.busy:
            self.input.text = ""
            self._reply = self.app.spawn(self._send(text[len(command):].strip(), intent))
        elif command == "/attach" and "\n" not in text:
            self.input.text = ""
            self.app.spawn(self._add_named(text[len(command):].strip()))
        elif re.fullmatch(r"/[a-z]+", command) and "\n" not in text:
            self.input.text = ""
            self.app.spawn(self._command(command, text.split()[1:]))
        elif not self.project:
            self.app.notify("Open a project first.")
        elif self.busy:
            self.app.notify("Still answering. esc stops it.")  # the draft stays
        else:
            self.input.text = ""
            self._reply = self.app.spawn(self._send(text))

    async def _command(self, command, args):
        if command == "/help":
            await self._note(HELP)
        elif command == "/stop":
            await self._stop()
        elif command == "/new":
            await self._open(None)
        elif command == "/sessions":
            if not self.project:
                self.app.notify("Open a project first.")
                return
            picked = await self.app.push_screen_wait(
                SessionsDialog(await self.client.get(f"/v1/projects/{self.project}/chats")))
            if picked is not None:
                self.set_aside()
                found = await self.client.get(f"/v1/projects/{self.project}/chats") if picked else []
                await self._open(next((s for s in found if s["session_id"] == picked), None))
            self.focus_main()
        elif command in ("/bug", "/feature", "/fix"):
            what = {"/bug": "what is wrong, and where", "/feature": "what you want, and who it is for",
                    "/fix": "what is wrong, or the backlog item's id"}[command]
            await self._note(f"Write {what} after {command}. ctrl+v attaches a screenshot first.")
        elif command == "/model":
            if args and args[0].lower() in TIERS:
                self.model = args[0].lower()
                if self.session:
                    self.session["model"] = self.model
                await self._note(f"The next reply uses {self.model}.")
            else:
                await self._note("Pick one: /model haiku, /model sonnet, or /model opus.")
            self._status()
        else:
            await self._note(f"There is no {command}. /help lists the commands.")

    async def _add_named(self, text):
        paths = pasted_files(text) if text else None
        if not paths:
            await self._note("Name a file after /attach, such as /attach ~/Desktop/shot.png. Dragging the file in works too.")
            return
        await self._add_files(paths)

    async def _stop(self):
        if self.session and self.busy:
            await self.client.post("/v1/chat/stop", {"project": self.project, "session_id": self.session["session_id"]})
        elif self.busy:
            self.app.notify("The reply is only starting. Try again in a moment.")

    async def _send(self, text, intent=None):
        """Send a message and follow the reply as it is written. When it ends, what the
        daemon saved replaces what was drawn live."""
        about, self.about = self.about, None
        attached, self.attached = self.attached, []
        self._show_attached()
        for note in self.query(".chat-note"):
            await note.remove()
        files = [paint("\nattached " + ", ".join(a["name"] for a in attached), "dim")] if attached else []
        await self._mount(Row("you", Static(join(paint(text, "text"), *files), markup=False), classes="live"))
        self.log_view.scroll_end(animate=False)
        body = {"project": self.project, "message": text, "session_id": self.session and self.session["session_id"],
                "model": self.model, "run_id": self.app.run_id, "screen": self.came_from, "about": about,
                "attachments": [a["attachment_id"] for a in attached], "intent": intent}
        self._status()
        sent = False
        try:
            async for name, data, _ in self.client.stream("/v1/chat", method="POST", json=body):
                if name == "session":
                    sent, self.session = True, data
                    self._status()
                elif name == "text":
                    await self._live_passage(data["text"])
                elif name == "tool":
                    await self._live_tool(data)
        except (ApiError, ConnectionLost):
            if not sent:  # nothing was asked, so the words and the files go back to the input
                self.about = about
                self.input.text = self.input.text or (f"/{intent} {text}" if intent else text)
                self.attached = self.attached or attached
                self._show_attached()
                for live in self.query(".live"):
                    await live.remove()
            raise
        finally:
            if self._reply is get_current_worker():  # not one a newer conversation started
                self._reply = None
                self._status()
        await self._refetch()
        await self._read_running()

    async def _live_passage(self, text):
        self._live_tools = None
        if self._live is None:
            self._live, self._live_text = Reply("", open_links=False), ""
            await self._mount(Row("chat", self._live, "stone", classes="live"))
        self._live_text += text
        view = self.log_view
        at_end = view.max_scroll_y - view.scroll_y <= 2
        # A proposal is written as a block the daemon turns into a card, so it is not shown as text.
        shown, proposing, _ = self._live_text.partition(PROPOSAL_START)
        await self._live.update(shown.rstrip() + ("\n\nWriting a card for you to confirm…" if proposing else ""))
        if at_end:
            view.scroll_end(animate=False)

    async def _live_tool(self, tool):
        self._live = None
        if self._live_tools is None:
            self._live_tools = ToolRow([], self.expanded)
            self._live_tools.add_class("live")
            self._live_tools.tools.append(tool)
            await self._mount(self._live_tools)
        else:
            self._live_tools.tools.append(tool)
            self._live_tools.draw()
