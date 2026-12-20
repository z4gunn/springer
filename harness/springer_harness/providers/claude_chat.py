"""One turn of a chat conversation with Claude Code: a headless session that can read the
project and change nothing.

Read only is the tool list, not an instruction. The session has Read, Grep, and Glob, no
MCP server, and no settings file, so a project's own allowlist cannot widen it and its
hooks never write to a run. The CLI refuses a path outside the project, and the deny
rules below hold for all three tools."""

import json
import os
import shutil
import signal
import subprocess
import tempfile

from .claude_code import CONTEXT_TOKENS, TIERS, context_percent, signal_from

TOOLS = ("Read", "Grep", "Glob")
# A value read here would reach a model and then a transcript on disk.
SECRET_FILES = (".env", ".env.*", "*.env", ".envrc", ".dev.vars", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
                "id_rsa*", "id_ed25519*", "id_ecdsa*", ".npmrc", ".netrc", ".pypirc", "credentials", "credentials.json",
                "service-account*.json", "secrets.json", "secrets.yaml", "secrets.yml", "secrets.toml", "*.tfvars",
                "*.tfstate", ".git/config", ".aws/**", ".ssh/**")
LOST_SESSION = "No conversation found"


def _detail(args, cwd):
    """What a tool call looked at, in a few words, a path from the project's root."""
    args = args if isinstance(args, dict) else {}
    if args.get("pattern"):
        return str(args["pattern"])[:200]
    path = str(args.get("file_path") or args.get("path") or "")
    for root in (str(cwd), os.path.realpath(cwd)):
        path = path.removeprefix(root + os.sep)
    return path[:200]


class ClaudeConversation:
    """The running turn. events() yields it normalized, and kill() ends it from any thread."""

    def __init__(self, binary, cwd, message, system, model, resume=None, on_signal=None):
        command = [shutil.which(binary) or binary, "-p", "--output-format", "stream-json", "--verbose",
                   "--include-partial-messages", "--model", TIERS[model], "--append-system-prompt", system,
                   "--tools", *TOOLS, "--strict-mcp-config", "--setting-sources", "", "--permission-mode", "default",
                   "--disallowedTools", *(f"Read(**/{name})" for name in SECRET_FILES)]
        if resume:
            command += ["--resume", resume]
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "CLAUDECODE")}
        self._on_signal = on_signal or (lambda _: None)
        self.cwd = cwd
        self._stderr = tempfile.TemporaryFile("w+")
        # The message goes in on stdin, so one that opens with a dash is never read as a flag.
        self.proc = subprocess.Popen(command, cwd=str(cwd), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self._stderr, text=True, start_new_session=True)
        try:
            self.proc.stdin.write(message)
            self.proc.stdin.close()
        except BrokenPipeError:
            pass  # it exited at once, and events() says why

    def events(self):
        """{"type": "started", "conversation"}, {"type": "text", "text"} as it is written,
        {"type": "message", "text"} once a passage is whole, {"type": "tool", "name",
        "detail"}, {"type": "usage", "context_percent"}, and last {"type": "result",
        "error", "lost", "cost"}."""
        result = None
        for line in self.proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init":
                yield {"type": "started", "conversation": event.get("session_id")}
            elif kind == "rate_limit_event":
                found = signal_from(event.get("rate_limit_info"))
                if found:
                    self._on_signal(found)
            elif kind == "stream_event":
                delta = (event.get("event") or {}).get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    yield {"type": "text", "text": delta["text"]}
            elif kind == "assistant":
                yield from self._message(event.get("message") or {})
            elif kind == "result":
                result = event
        self.proc.stdout.close()
        self.proc.wait()
        yield self._result(result)
        self._stderr.close()

    def _message(self, message):
        usage = message.get("usage") or {}
        context = sum(usage.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if context:
            yield {"type": "usage", "context_percent": context_percent(context, CONTEXT_TOKENS)}
        for block in message.get("content") or []:
            if block.get("type") == "tool_use":
                yield {"type": "tool", "name": block.get("name"), "detail": _detail(block.get("input"), self.cwd)}
            elif block.get("type") == "text" and (block.get("text") or "").strip():
                yield {"type": "message", "text": block["text"]}

    def _result(self, event):
        if event is not None and not event.get("is_error"):
            return {"type": "result", "error": None, "lost": False, "cost": event.get("total_cost_usd") or 0}
        errors = "; ".join(str(e) for e in (event or {}).get("errors") or ())
        self._stderr.seek(0)
        error = (event or {}).get("result") or errors or self._stderr.read()[-500:].strip() \
            or f"Claude Code stopped with exit {self.proc.returncode}."
        return {"type": "result", "error": error, "lost": LOST_SESSION in error,
                "cost": (event or {}).get("total_cost_usd") or 0}

    def kill(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass  # macOS refuses the signal for a group that is already exiting
