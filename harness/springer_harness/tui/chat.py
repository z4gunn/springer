"""Chat: an input under every screen, which grows with what is typed, and a screen that is
the conversation, which opens at the first character. A reply is shown as it is written. The
daemon keeps the conversation, so this holds only what is on screen and the drafts not yet
sent."""

import re

from pygments.token import Token
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.highlight import HighlightTheme, highlight
from textual.message import Message
from textual.widgets import Markdown, OptionList, Static, TextArea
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
    "/model": "haiku, sonnet, or opus, for this conversation",
    "/stop": "stop the reply being written",
    "/quit": "leave springer",
}
QUIT_WORDS = {"q", "quit", "exit", "/q", "/quit", "/exit"}
EMPTY = ("Ask about the code, the run, or the backlog. For example:\n\n"
         "  How does sign-in work here?\n  Why is the run waiting?\n  What is left above the MVP line?\n\n"
         "Chat reads the project and changes nothing. /help lists the rest.")
HELP = ("Chat answers from the project's files and the run's records. It cannot change a file, the backlog, or a run.\n\n"
        + "\n".join(f"  {name:10} {what}" for name, what in COMMANDS.items())
        + "\n\n  enter      send\n  ctrl+j     new line\n  ctrl+o     show or fold what was read\n"
          "  page up    scroll back, page down forward\n  esc        stop the reply, or leave chat when there is none")
UNREAD = object()  # no project is named this, so the next load reads the conversation again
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
        self.placeholder = self.AWAY

    async def _on_key(self, event):
        pane = self.screen.query_one(ChatPane)
        act = {"ctrl+j": lambda: self.insert("\n"), "shift+enter": lambda: self.insert("\n")}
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


class ChatBar(Vertical):
    """The input, under every screen. The first character typed opens the conversation."""

    def compose(self) -> ComposeResult:
        yield Static("", id="chat-commands", markup=False)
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
    BINDINGS = [Binding("escape", "leave", "leave"), Binding("ctrl+o", "tools", "tools")]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.project = None
        self.session = None  # the conversation's summary, None before its first message
        self.model = None  # chosen before the conversation exists
        self.about = None  # what was selected on the screen chat was opened from
        self.came_from = "projects"
        self.expanded = False
        self.drafts = {}
        self._send_on_load = False  # enter was pressed before the conversation was read
        self._drawn = 0  # entries on screen
        self._reply = None  # the worker following a reply
        self._live = None  # the passage being written
        self._live_text = ""
        self._live_tools = None

    def compose(self) -> ComposeResult:
        yield VerticalScroll(id="chat-log")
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
        elif self.session and self.session["busy"] and self._reply is None:
            await self._refetch()  # a reply another client asked for, or one this screen left
        await self._needs_you()
        self._status()

    async def _open(self, session):
        self._forget()
        self.session, self.model = session, None
        await self.log_view.remove_children()
        if not self.input.text:  # what was typed while this loaded stays
            unsent = self.drafts.pop((self.project, None), "")  # typed before its conversation was known
            self.input.text = self.drafts.pop(self._key(), "") or unsent
            self.input.move_cursor(self.input.document.end)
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
        if self.input.text.strip():
            self.drafts[self._key()] = self.input.text
        self.input.text = ""

    def unsent(self):
        return bool(self.input.text.strip() or self.drafts)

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
                rows.append(Row("you", Static(join(paint(entry["text"], "text"), *about), markup=False)))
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
            self.input.text = matches[0] + (" " if matches[0] == "/model" else "")
            self.input.move_cursor(self.input.document.end)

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
        if re.fullmatch(r"/[a-z]+", command) and "\n" not in text:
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

    async def _stop(self):
        if self.session and self.busy:
            await self.client.post("/v1/chat/stop", {"project": self.project, "session_id": self.session["session_id"]})
        elif self.busy:
            self.app.notify("The reply is only starting. Try again in a moment.")

    async def _send(self, text):
        """Send a message and follow the reply as it is written. When it ends, what the
        daemon saved replaces what was drawn live."""
        about, self.about = self.about, None
        for note in self.query(".chat-note"):
            await note.remove()
        await self._mount(Row("you", Static(paint(text, "text"), markup=False), classes="live"))
        self.log_view.scroll_end(animate=False)
        body = {"project": self.project, "message": text, "session_id": self.session and self.session["session_id"],
                "model": self.model, "run_id": self.app.run_id, "screen": self.came_from, "about": about}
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
            if not sent:  # nothing was asked, so the words go back to the input
                self.about = about
                self.input.text = self.input.text or text
                for live in self.query(".live"):
                    await live.remove()
            raise
        finally:
            if self._reply is get_current_worker():  # not one a newer conversation started
                self._reply = None
                self._status()
        await self._refetch()

    async def _live_passage(self, text):
        self._live_tools = None
        if self._live is None:
            self._live, self._live_text = Reply("", open_links=False), ""
            await self._mount(Row("chat", self._live, "stone", classes="live"))
        self._live_text += text
        view = self.log_view
        at_end = view.max_scroll_y - view.scroll_y <= 2
        await self._live.update(self._live_text)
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
