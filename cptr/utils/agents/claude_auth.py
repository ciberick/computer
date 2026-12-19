"""Sign Claude Code in from the API, for servers nobody has a browser on.

`claude auth login` needs no terminal: with plain pipes it prints an OAuth URL, waits for the code
that page shows on stdin, stores the session under `~/.claude` and exits. The session therefore
lands where the chats already read it, and there is no token for cptr to keep.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from cptr.utils.identity import IS_WINDOWS, ExecutionIdentity, env_for, preexec_for

logger = logging.getLogger(__name__)

# Credentials that outrank the stored session (ANTHROPIC_* first, then the OAuth token variable).
OVERRIDING_ENV = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")

URL_TIMEOUT_SECONDS = 20
CODE_TIMEOUT_SECONDS = 60
SESSION_TTL_SECONDS = 600
STATUS_TIMEOUT_SECONDS = 10
MAX_CODE_CHARS = 2048

_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]")
# The URL counts only once something follows it, so a half-read one is never handed out.
_AUTHORIZE_URL = re.compile(r"(https://[^\s\"']+/oauth/authorize[^\s\"']*)(?=\s)")


class ClaudeAuthError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class _LoginSession:
    id: str
    profile_id: str
    owner_id: str
    proc: asyncio.subprocess.Process
    output: str = ""
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    reader: asyncio.Task | None = None
    expiry: asyncio.TimerHandle | None = None
    submitted: bool = False


# One pending login per profile: a second one would only invalidate the first one's code.
_sessions: dict[str, _LoginSession] = {}
# Part of the chat client cache key, so a CLI started with the previous session is replaced.
_generation = 0


def auth_generation() -> int:
    return _generation


def claude_env(profile: dict[str, Any], identity: ExecutionIdentity | None = None) -> dict[str, str]:
    """The environment a chat of this profile runs `claude` with."""
    if identity and identity.is_pam:
        env = env_for(identity, identity.home)
    else:
        env = os.environ.copy()
    if profile.get("home"):
        env["HOME"] = os.path.expanduser(str(profile["home"]))
    return env


def overriding_env(env: dict[str, str]) -> list[str]:
    """Variables that make Claude Code ignore the stored session."""
    return [name for name in OVERRIDING_ENV if env.get(name, "").strip()]


def parse_authorize_url(text: str) -> str | None:
    match = _AUTHORIZE_URL.search(_ANSI.sub(" ", text))
    return match.group(1) if match else None


def failure_message(output: str) -> str:
    """The CLI's own words about a failed login, without the URL, the prompt or any secret."""
    lines = []
    for line in _ANSI.sub("", output).splitlines():
        line = line.strip()
        if "Couldn't log in" in line:
            line = line[line.index("Couldn't log in") :]
        elif not line or "://" in line or line.startswith(("Opening browser", "Signing in")):
            continue
        elif line.startswith(("Paste code", "If the browser")):
            continue
        lines.append(line)
    message = re.sub(r"sk-ant-[\w-]+", "sk-ant-***", " ".join(lines))
    return message[-300:] or "Claude Code did not complete the login"


async def auth_status(
    command: str, env: dict[str, str], preexec_fn=None
) -> dict[str, Any] | None:
    """`claude auth status --json`, or None when this CLI cannot say."""
    try:
        proc = await asyncio.create_subprocess_exec(
            command,
            "auth",
            "status",
            "--json",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            preexec_fn=preexec_fn,
        )
    except OSError:
        return None
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), STATUS_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return None
    # It exits 1 when signed out, so the JSON is the answer and the exit code is not.
    try:
        data = json.loads(stdout.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("loggedIn"), bool):
        return None
    return data


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with suppress(ProcessLookupError, PermissionError):
        if IS_WINDOWS:
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)


def _discard(session: _LoginSession) -> None:
    if _sessions.get(session.profile_id) is session:
        del _sessions[session.profile_id]
    if session.expiry:
        session.expiry.cancel()
    _kill(session.proc)


async def _read_output(session: _LoginSession) -> None:
    assert session.proc.stdout is not None
    try:
        while chunk := await session.proc.stdout.read(4096):
            session.output = (session.output + chunk.decode("utf-8", errors="replace"))[-16000:]
            session.changed.set()
    finally:
        session.changed.set()


async def start_login(
    *,
    profile_id: str,
    owner_id: str,
    command: str,
    profile: dict[str, Any],
    identity: ExecutionIdentity | None = None,
) -> dict[str, str]:
    """Starts `claude auth login` and returns the URL to open."""
    previous = _sessions.get(profile_id)
    if previous:
        _discard(previous)

    env = claude_env(profile, identity)
    # With one of these set the CLI would report that credential instead of signing in.
    for name in OVERRIDING_ENV:
        env.pop(name, None)
    if not IS_WINDOWS:
        # On a machine with a desktop the CLI would open the browser there, not on the phone.
        env["BROWSER"] = "true"

    options: dict[str, Any] = {}
    if not IS_WINDOWS:
        options["start_new_session"] = True
        if identity and identity.is_pam:
            options["preexec_fn"] = preexec_for(identity)
    try:
        proc = await asyncio.create_subprocess_exec(
            command,
            "auth",
            "login",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
            cwd=env.get("HOME") or None,
            **options,
        )
    except OSError as exc:
        raise ClaudeAuthError(f"Could not run Claude Code: {exc}", 500) from exc

    session = _LoginSession(id=uuid.uuid4().hex, profile_id=profile_id, owner_id=owner_id, proc=proc)
    _sessions[profile_id] = session
    session.reader = asyncio.create_task(_read_output(session))
    loop = asyncio.get_running_loop()
    session.expiry = loop.call_later(SESSION_TTL_SECONDS, _discard, session)

    deadline = loop.time() + URL_TIMEOUT_SECONDS
    while not (url := parse_authorize_url(session.output)):
        remaining = deadline - loop.time()
        if session.reader.done() or remaining <= 0:
            message = failure_message(session.output)
            _discard(session)
            raise ClaudeAuthError(f"Claude Code did not print a login link: {message}", 502)
        session.changed.clear()
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(session.changed.wait(), remaining)

    logger.info("Claude Code login started for agent profile %s", profile_id)
    return {"session_id": session.id, "url": url}


def _owned_session(profile_id: str, session_id: str, owner_id: str) -> _LoginSession:
    session = _sessions.get(profile_id)
    if not session or session.id != session_id or session.owner_id != owner_id:
        raise ClaudeAuthError("This login expired. Start it again.", 404)
    return session


async def submit_code(*, profile_id: str, session_id: str, owner_id: str, code: str) -> None:
    """Hands the code to the waiting CLI. The CLI exits either way, so a session is used once."""
    global _generation
    code = code.strip()
    if not code or len(code) > MAX_CODE_CHARS or any(c.isspace() or not c.isprintable() for c in code):
        raise ClaudeAuthError("Paste the whole code, without spaces or line breaks.")

    session = _owned_session(profile_id, session_id, owner_id)
    if session.submitted:
        raise ClaudeAuthError("That code is already being checked.", 409)
    session.submitted = True

    before = len(session.output)
    try:
        assert session.proc.stdin is not None
        with suppress(ConnectionError):
            session.proc.stdin.write(code.encode() + b"\n")
            await session.proc.stdin.drain()
        try:
            await asyncio.wait_for(session.proc.wait(), CODE_TIMEOUT_SECONDS)
            if session.reader:
                await asyncio.wait_for(asyncio.shield(session.reader), 5)
        except asyncio.TimeoutError as exc:
            raise ClaudeAuthError("Claude Code did not answer. Start the login again.", 504) from exc
        if session.proc.returncode != 0:
            raise ClaudeAuthError(failure_message(session.output[before:]))
    finally:
        _discard(session)

    _generation += 1
    logger.info("Claude Code signed in for agent profile %s", profile_id)


def cancel_login(*, profile_id: str, session_id: str, owner_id: str) -> None:
    _discard(_owned_session(profile_id, session_id, owner_id))
