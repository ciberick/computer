"""Detection helpers for coding agent profiles."""

from __future__ import annotations

import asyncio
import logging
import importlib.util
import json
import os
import re
import shutil
import socket
from contextlib import suppress
from dataclasses import dataclass, asdict
from typing import Any

import httpx

from cptr.utils.agents.models import (
    default_agent_profiles,
    get_raw_agent_profiles,
    model_id_for_profile,
    normalize_agent_profiles,
)
from cptr.utils.agents.claude_auth import auth_status, claude_env
from cptr.utils.config import AuthMode, get_auth_mode
from cptr.utils.agents.opencode import opencode_server_url_candidates

logger = logging.getLogger(__name__)

DETECTION_TTL_SECONDS = 30
# Past the TTL the last answer is still served, and a refresh runs behind it: detection starts
# every agent CLI (~3 s each), which made the model picker take 7-8 s to open on a phone whenever
# it had been idle for 30 s. Only an answer older than this, or none at all, is waited for.
DETECTION_MAX_STALE_SECONDS = 7 * 24 * 3600
CLAUDE_MODEL_FALLBACKS = [
    "claude-fable-5-1",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
    "claude-fable-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-opus-4-5",
    "claude-sonnet-4-6",
    "claude-haiku-4-5",
]
# The 5.x ids are listed by CLI 2.1.314; the first release that knows them was not looked up, so
# this is a safe floor rather than the exact one. The CLI's own list replaces these anyway.
MIN_CLAUDE_5_5 = (2, 1, 300)
CLAUDE_5_5_MODELS = {
    "claude-fable-5-1",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
}
MIN_CLAUDE_FABLE_5 = (2, 1, 169)
MIN_CLAUDE_OPUS_4_8 = (2, 1, 154)
MIN_CLAUDE_OPUS_4_7 = (2, 1, 111)


@dataclass
class AgentDetection:
    status: str
    command: str | None = None
    version: str | None = None
    message: str | None = None
    models: list[str] | None = None
    # Per model id, what the agent itself reports beyond the id: `display_name`, and
    # `effort_levels` (a list, empty when the model takes none). Claude Code, Codex and Cursor fill it;
    # Cursor adds `effort_default`, `fast_default`, `context_options` and `context_default`.
    model_details: dict[str, dict[str, Any]] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ── Claude Code: the models its CLI reports ─────────────────────────────────────────────────
#
# The CLI answers the SDK's `initialize` with the account's model picker - aliases resolved,
# per-model effort levels included - so it, not CLAUDE_MODEL_FALLBACKS, is the source of truth.
# Asking costs a CLI start (~3 s) and no model call. It is cached per (command, home, version):
# the version is read by every detection anyway, so a CLI upgrade asks again by itself, and the
# admin refresh buttons clear it. Detection never waits on a first ask - it answers with the
# fallbacks and lets the ask finish in the background - except on an explicit refresh.

CLAUDE_MODELS_RETRY_SECONDS = 300
_claude_models_cache: dict[tuple[str, str | None, str | None], list[dict[str, Any]]] = {}
_claude_models_failed_at: dict[tuple[str, str | None, str | None], float] = {}
_claude_models_probes: dict[tuple[str, str | None, str | None], asyncio.Task] = {}


def invalidate_claude_models_cache() -> None:
    _claude_models_cache.clear()
    _claude_models_failed_at.clear()


def _claude_models_from_server_info(info: Any) -> list[dict[str, Any]]:
    """The usable rows of an `initialize` response's `models`, as cptr model entries.

    An alias (`opus`, `sonnet`) is stored under the id it resolves to, so a chat keeps the model it
    was started with instead of floating to whatever the alias means next month. `default` stays
    `default`: it means "the account's default", and the adapter leaves `--model` off for it.
    """
    rows = info.get("models") if isinstance(info, dict) else None
    if not isinstance(rows, list):
        return []
    # A CLI that knows about effort marks every model that supports it; one that predates the
    # field marks none, and then nothing can be said either way.
    reports_effort = any(isinstance(r, dict) and "supportsEffort" in r for r in rows)
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("disabled"):
            continue
        value = row.get("value")
        resolved = row.get("resolvedModel")
        model_id = value if value == "default" else (resolved or value)
        if not isinstance(model_id, str) or not model_id.strip() or model_id in seen:
            continue
        seen.add(model_id)
        entry: dict[str, Any] = {"id": model_id.strip()}
        name = row.get("displayName")
        if isinstance(name, str) and name.strip():
            entry["display_name"] = name.strip()
        if reports_effort:
            levels = row.get("supportedEffortLevels") if row.get("supportsEffort") else []
            entry["effort_levels"] = [lvl for lvl in levels or [] if isinstance(lvl, str)]
        models.append(entry)
    return models


async def _read_claude_models(command: str, profile: dict[str, Any]) -> list[dict[str, Any]] | None:
    try:
        import claude_agent_sdk as sdk
    except ImportError:
        return None
    env = os.environ.copy()
    home = os.path.expanduser(str(profile["home"])) if profile.get("home") else None
    if home:
        env["HOME"] = home
    client = sdk.ClaudeSDKClient(
        sdk.ClaudeAgentOptions(cli_path=command, env=env, cwd=home or os.path.expanduser("~"))
    )
    try:
        await asyncio.wait_for(client.connect(), timeout=30)
        models = _claude_models_from_server_info(await client.get_server_info())
        return models or None
    except Exception:  # noqa: BLE001 - the fallbacks cover any failure here.
        return None
    finally:
        with suppress(Exception):
            await client.disconnect()


async def _claude_live_models(
    command: str, profile: dict[str, Any], version: str | None, wait: bool
) -> list[dict[str, Any]] | None:
    """The CLI's own model list when known; None while it is being asked, or when asking failed."""
    key = (command, str(profile.get("home") or "") or None, version)
    if key in _claude_models_cache:
        return _claude_models_cache[key]
    loop = asyncio.get_running_loop()
    failed_at = _claude_models_failed_at.get(key)
    if not wait and failed_at is not None and loop.time() - failed_at < CLAUDE_MODELS_RETRY_SECONDS:
        return None

    task = _claude_models_probes.get(key)
    if task is None or task.done():

        def _store(done: asyncio.Task) -> None:
            _claude_models_probes.pop(key, None)
            result = None if done.cancelled() or done.exception() else done.result()
            if result:
                _claude_models_cache[key] = result
                _claude_models_failed_at.pop(key, None)
            else:
                _claude_models_failed_at[key] = loop.time()

        task = asyncio.create_task(_read_claude_models(command, profile))
        task.add_done_callback(_store)
        _claude_models_probes[key] = task
    if not wait:
        return None
    return await asyncio.shield(task)


def _resolve_command(command: str) -> str | None:
    command = command.strip()
    if not command:
        return None
    expanded = os.path.expanduser(command)
    if os.path.isabs(expanded):
        return expanded if os.access(expanded, os.X_OK) else None
    return shutil.which(command)


def _find_claude_desktop_command() -> str | None:
    if os.name == "nt":
        roots = []
        appdata = os.environ.get("APPDATA")
        if appdata:
            roots.append(os.path.join(appdata, "Claude", "claude-code"))
        localappdata = os.environ.get("LOCALAPPDATA")
        packages_dir = os.path.join(localappdata, "Packages") if localappdata else None
        if packages_dir and os.path.isdir(packages_dir):
            with suppress(OSError):
                for name in os.listdir(packages_dir):
                    if name.startswith("Claude_"):
                        roots.append(
                            os.path.join(
                                packages_dir,
                                name,
                                "LocalCache",
                                "Roaming",
                                "Claude",
                                "claude-code",
                            )
                        )
        relative_paths = (("claude.exe",),)
    else:
        roots = [
            os.path.join(
                os.path.expanduser("~"),
                "Library",
                "Application Support",
                "Claude",
                "claude-code",
            )
        ]
        relative_paths = (
            ("claude.app", "Contents", "MacOS", "claude"),
            ("claude",),
        )

    candidates: list[tuple[tuple[int, int, int], str]] = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        with suppress(OSError):
            for name in os.listdir(root):
                version_dir = os.path.join(root, name)
                version = _parse_version_tuple(name)
                if version is None or not os.path.isdir(version_dir):
                    continue
                for relative_path in relative_paths:
                    candidate = os.path.join(version_dir, *relative_path)
                    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                        candidates.append((version, candidate))
                        break
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


async def _run_probe(
    argv: list[str],
    timeout: float = 3.0,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        return 124, "probe timed out"
    except Exception as exc:  # noqa: BLE001 - surfaced as detection status.
        return 1, str(exc)

    text = (stdout or stderr).decode(errors="replace").strip()
    return proc.returncode or 0, text


def resolve_claude_command(profile: dict[str, Any]) -> str | None:
    """The `claude` binary detection would use for this profile."""
    raw_command = str(profile.get("command") or "").strip() or "claude"
    command = _resolve_command(raw_command)
    if command is None and raw_command == "claude":
        command = _find_claude_desktop_command()
    return command


async def detect_profile(profile: dict[str, Any], refresh: bool = False) -> AgentDetection:
    raw_command = str(profile.get("command") or "").strip()
    command = _resolve_command(raw_command)
    default_claude_command = profile.get("agent") == "claude_code" and raw_command == "claude"
    if profile.get("agent") == "opencode" and str(profile.get("server_url") or "").strip():
        version = None
        if command is not None:
            code, version_text = await _run_probe([command, "--version"])
            version = version_text.splitlines()[0] if code == 0 and version_text else None
        models = await _probe_opencode_models(command or raw_command or "opencode", profile)
        if not models:
            return AgentDetection(
                "auth_unknown",
                command,
                version,
                "Could not discover OpenCode models. Check connected OpenCode providers.",
                [],
            )
        return AgentDetection("ready", command, version, None, models)

    if command is None and default_claude_command:
        command = _find_claude_desktop_command()
    if command is None:
        return AgentDetection("not_found", None, None, "Command not found")

    code, version_text = await _run_probe([command, "--version"])
    if code != 0 and default_claude_command:
        desktop_command = _find_claude_desktop_command()
        if desktop_command and desktop_command != command:
            desktop_code, desktop_version_text = await _run_probe([desktop_command, "--version"])
            if desktop_code == 0:
                command = desktop_command
                code = desktop_code
                version_text = desktop_version_text
    version = version_text.splitlines()[0] if code == 0 and version_text else None

    if profile.get("agent") == "claude_code":
        models = _claude_models_for_version(version)
        if code != 0:
            return AgentDetection(
                "error",
                command,
                version,
                version_text or "Failed to run Claude Code health check.",
                models,
            )
        if importlib.util.find_spec("claude_agent_sdk") is None:
            return AgentDetection(
                "missing_dependency",
                command,
                version,
                "Python package claude-agent-sdk is not installed",
                models,
            )
        # Only an explicit "signed out": a CLI that cannot say keeps the agent usable. Not in
        # PAM mode, where each user has their own session and this answer is for everyone.
        auth = None
        if get_auth_mode() != AuthMode.PAM:
            auth = await auth_status(command, claude_env(profile))
        if auth is not None and not auth["loggedIn"]:
            return AgentDetection(
                "auth_unknown",
                command,
                version,
                "Claude Code is not signed in. Sign in from the app or run `claude auth login`.",
                models,
            )
        live = await _claude_live_models(command, profile, version, wait=refresh)
        if live:
            return AgentDetection(
                "ready",
                command,
                version,
                None,
                [entry["id"] for entry in live],
                {entry["id"]: {k: v for k, v in entry.items() if k != "id"} for entry in live},
            )
        return AgentDetection("ready", command, version, None, models)

    if profile.get("agent") == "codex":
        help_code, help_text = await _run_probe([command, "app-server", "--help"])
        if help_code != 0:
            return AgentDetection(
                "error",
                command,
                version,
                help_text or "codex app-server is unavailable",
            )
        models = await _probe_codex_models(command, profile, version)
        if not models and not profile.get("models"):
            # Ready with no models is invisible: the picker lists nothing for it and Settings says
            # nothing is wrong. Say what happened instead; the next detection asks again.
            return AgentDetection(
                "auth_unknown",
                command,
                version,
                "Could not list Codex models (the app-server did not answer in time or refused). "
                "Check `codex login` and the server log.",
                [],
            )
        key = (command, str(profile.get("home") or "") or None, version)
        return AgentDetection(
            "ready",
            command,
            version,
            None,
            models,
            model_details=_codex_details_cache.get(key) or None,
        )

    if profile.get("agent") == "cursor":
        about = await _probe_cursor_about(command, profile)
        # `about` can fail to yield a version (an older CLI, odd output) while `--version` works.
        cursor_version = about.get("version") or version
        if about["status"] != "ready":
            return AgentDetection(
                about["status"],
                command,
                cursor_version,
                about.get("message"),
                [],
            )
        listed = await _probe_cursor_models(command, profile)
        models = [model_id for model_id, _ in listed or []]
        if not models:
            return AgentDetection(
                "auth_unknown",
                command,
                cursor_version,
                "Could not discover Cursor models. Check Cursor Agent login and CLI setup.",
                [],
            )
        details = {model_id: d for model_id, d in listed or [] if d}
        return AgentDetection(
            "ready", command, cursor_version, None, models, model_details=details or None
        )

    if profile.get("agent") == "grok":
        models = await _probe_grok_models(command, profile)
        if not models:
            return AgentDetection(
                "auth_unknown",
                command,
                version,
                "Could not discover Grok models. Check Grok login or XAI_API_KEY.",
                [],
            )
        return AgentDetection("ready", command, version, None, models)

    if profile.get("agent") == "opencode":
        models = await _probe_opencode_models(command, profile)
        if not models:
            return AgentDetection(
                "auth_unknown",
                command,
                version,
                "Could not discover OpenCode models. Check connected OpenCode providers.",
                [],
            )
        return AgentDetection("ready", command, version, None, models)

    if profile.get("agent") == "cline":
        models = await _probe_acp_models(command, profile)
        if not models:
            return AgentDetection(
                "auth_unknown",
                command,
                version,
                "Could not discover Cline models. Check `cline auth` or add models manually.",
                [],
            )
        return AgentDetection("ready", command, version, None, models)

    if profile.get("agent") == "gemini":
        models = await _probe_acp_models(command, profile, auth_method_id="oauth-personal")
        if not models:
            return AgentDetection(
                "auth_unknown",
                command,
                version,
                "Could not discover Gemini models. Check Gemini CLI login or add models manually.",
                [],
            )
        return AgentDetection("ready", command, version, None, models)

    if profile.get("agent") == "pi":
        models = await _probe_pi_models(command, profile)
        if models is None:
            return AgentDetection(
                "error",
                command,
                version,
                "Pi RPC is unavailable; the resolved command may not be Pi.",
                [],
            )
        if not models:
            return AgentDetection(
                "auth_unknown",
                command,
                version,
                "Could not discover Pi models. Check Pi provider configuration.",
                [],
            )
        return AgentDetection("ready", command, version, None, models)

    return AgentDetection("error", command, version, "Unknown agent")


def _parse_version_tuple(version: str | None) -> tuple[int, int, int] | None:
    if not version:
        return None
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


_DISPLAY_VERSION_RE = re.compile(r"\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.]+)?")


def display_agent_version(raw: str | None) -> str | None:
    """The bare version out of what an agent CLI prints: `2.1.314 (Claude Code)` -> `2.1.314`."""
    if not raw or not raw.strip():
        return None
    match = _DISPLAY_VERSION_RE.search(raw)
    return match.group(0) if match else raw.strip()


def _version_at_least(version: tuple[int, int, int] | None, minimum: tuple[int, int, int]) -> bool:
    return version is not None and version >= minimum


def _claude_models_for_version(version: str | None) -> list[str]:
    parsed = _parse_version_tuple(version)
    models = []
    for model in CLAUDE_MODEL_FALLBACKS:
        if model in CLAUDE_5_5_MODELS and not _version_at_least(parsed, MIN_CLAUDE_5_5):
            continue
        if model == "claude-fable-5" and not _version_at_least(parsed, MIN_CLAUDE_FABLE_5):
            continue
        if model == "claude-opus-4-8" and not _version_at_least(parsed, MIN_CLAUDE_OPUS_4_8):
            continue
        if model == "claude-opus-4-7" and not _version_at_least(parsed, MIN_CLAUDE_OPUS_4_7):
            continue
        models.append(model)
    return models


# The last model list Codex gave, by (command, home, version). Asking costs an app-server start;
# on a busy host that start can outlast the timeout, and a probe that came back empty used to drop
# Codex from the picker until the next detection happened to be luckier.
_codex_models_cache: dict[tuple[str, str | None, str | None], list[str]] = {}
# Kept beside the ids, under the same key, so a list served from the cache keeps its levels.
_codex_details_cache: dict[tuple[str, str | None, str | None], dict[str, dict[str, Any]]] = {}
CODEX_PROBE_TIMEOUT_SECONDS = 12


def _codex_model_details(item: dict[str, Any]) -> dict[str, Any]:
    """What a `model/list` row says the picker can offer. Empty for a CLI that does not say."""
    efforts = item.get("supportedReasoningEfforts")
    if not isinstance(efforts, list):
        return {}
    levels = [
        level
        for entry in efforts
        if isinstance(entry, dict) and isinstance(level := entry.get("reasoningEffort"), str)
    ]
    return {"effort_levels": levels}


async def _probe_codex_models(
    command: str, profile: dict[str, Any], version: str | None = None
) -> list[str] | None:
    from cptr.utils.agents.codex import CodexAppServer

    env = os.environ.copy()
    if profile.get("home"):
        env["CODEX_HOME"] = os.path.expanduser(str(profile["home"]))
    key = (command, str(profile.get("home") or "") or None, version)

    client = CodexAppServer(command, os.getcwd(), env)
    try:
        await asyncio.wait_for(client.start(), timeout=CODEX_PROBE_TIMEOUT_SECONDS)
        models: list[str] = []
        details: dict[str, dict[str, Any]] = {}
        cursor: str | None = None
        while True:
            response = await asyncio.wait_for(
                client.request("model/list", {"cursor": cursor} if cursor else {}),
                timeout=CODEX_PROBE_TIMEOUT_SECONDS,
            )
            result = response.get("result") if isinstance(response.get("result"), dict) else {}
            data = result.get("data") if isinstance(result, dict) else None
            if not isinstance(data, list):
                break
            for item in data:
                if isinstance(item, dict) and isinstance(item.get("model"), str):
                    models.append(item["model"])
                    if row := _codex_model_details(item):
                        details[item["model"]] = row
            next_cursor = result.get("nextCursor") if isinstance(result, dict) else None
            cursor = next_cursor if isinstance(next_cursor, str) and next_cursor else None
            if not cursor:
                break
        if models:
            _codex_models_cache[key] = models
            _codex_details_cache[key] = details
            return models
        logger.warning("Codex model/list returned no models; using the last list if there is one")
    except Exception as exc:  # noqa: BLE001 - detection reports it as a status.
        logger.warning(
            "Codex model probe failed (%s): %r; stderr: %s",
            type(exc).__name__,
            exc,
            " | ".join(client.stderr_tail) or "-",
        )
    finally:
        await client.close()
    return _codex_models_cache.get(key)


async def _probe_pi_models(command: str, profile: dict[str, Any]) -> list[str] | None:
    from cptr.utils.agents.pi import PiRpcClient

    env = os.environ.copy()
    if profile.get("home"):
        env["HOME"] = os.path.expanduser(str(profile["home"]))
    client = PiRpcClient(command, os.getcwd(), env)
    try:
        await asyncio.wait_for(client.start(), timeout=5)
        response = await asyncio.wait_for(client.request("get_available_models"), timeout=5)
        data = response.get("data") if isinstance(response.get("data"), dict) else {}
        models = []
        for item in data.get("models", []):
            if not isinstance(item, dict):
                continue
            provider, model = item.get("provider"), item.get("id")
            if isinstance(provider, str) and provider and isinstance(model, str) and model:
                models.append(f"{provider}/{model}")
        return models
    except Exception:
        return None
    finally:
        await client.close()


async def _probe_cursor_about(command: str, profile: dict[str, Any]) -> dict[str, Any]:
    env = os.environ.copy()
    if profile.get("home"):
        env["HOME"] = os.path.expanduser(str(profile["home"]))
    code, text = await _run_probe([command, "about", "--format", "json"], timeout=8, env=env)
    if code != 0:
        code, text = await _run_probe([command, "about"], timeout=8, env=env)
    version = None
    if text:
        with suppress(Exception):
            # The braces, not the whole output: a notice printed around the JSON (an update
            # banner) would otherwise cost the version.
            parsed = json.loads(text[text.index("{") : text.rindex("}") + 1])
            if isinstance(parsed, dict):
                raw_version = parsed.get("cliVersion")
                version = raw_version.strip() if isinstance(raw_version, str) else None
                if parsed.get("userEmail") is None:
                    return {
                        "status": "auth_unknown",
                        "version": version,
                        "message": "Cursor Agent is not authenticated. Run `agent login`.",
                    }
                email = parsed.get("userEmail")
                if isinstance(email, str) and email.strip():
                    lower = email.strip().lower()
                    if "not logged in" in lower or "login required" in lower:
                        return {
                            "status": "auth_unknown",
                            "version": version,
                            "message": "Cursor Agent is not authenticated. Run `agent login`.",
                        }
                    return {"status": "ready", "version": version, "message": None}
        version_match = re.search(r"CLI Version\s+([^\n]+)", text)
        if version_match:
            version = version_match.group(1).strip()
        email_match = re.search(r"User Email\s+([^\n]+)", text)
        if email_match:
            email = email_match.group(1).strip().lower()
            if "not logged in" in email or "login required" in email:
                return {
                    "status": "auth_unknown",
                    "version": version,
                    "message": "Cursor Agent is not authenticated. Run `agent login`.",
                }
    if code != 0:
        return {
            "status": "error",
            "version": version,
            "message": text or "Failed to run Cursor Agent health check.",
        }
    return {"status": "ready", "version": version, "message": None}


async def _probe_cursor_models(
    command: str, profile: dict[str, Any]
) -> list[tuple[str, dict[str, Any]]] | None:
    """Cursor's models, each with its picker options (effort, fast, context) as cptr details."""
    from cptr.utils.agents.acp import AcpClient
    from cptr.utils.agents.cursor_options import model_details

    env = os.environ.copy()
    if profile.get("home"):
        env["HOME"] = os.path.expanduser(str(profile["home"]))
    args = []
    api_endpoint = str(profile.get("api_endpoint") or "").strip()
    if api_endpoint:
        args.extend(["-e", api_endpoint])
    args.append("acp")
    client = AcpClient(
        command=command,
        args=args,
        cwd=os.getcwd(),
        env=env,
        auth_method_id="cursor_login",
        client_capabilities={"_meta": {"parameterizedModelPicker": True}},
    )
    try:
        await asyncio.wait_for(client.start(), timeout=10)
        result = await asyncio.wait_for(
            client.request("cursor/list_available_models", {}), timeout=5
        )
        models: list[tuple[str, dict[str, Any]]] = []
        for item in result.get("models") or []:
            if isinstance(item, dict) and isinstance(item.get("value"), str) and item["value"].strip():
                models.append((item["value"].strip(), model_details(item)))
        return models or None
    except Exception:
        return None
    finally:
        await client.close()


async def _probe_grok_models(command: str, profile: dict[str, Any]) -> list[str] | None:
    from cptr.utils.agents.acp import AcpClient, acp_models_from_setup

    env = os.environ.copy()
    if profile.get("home"):
        env["HOME"] = os.path.expanduser(str(profile["home"]))
    env["GROK_OAUTH2_REFERRER"] = "cptr"
    auth_method_id = "xai.api_key" if env.get("XAI_API_KEY", "").strip() else "cached_token"
    client = AcpClient(
        command=command,
        args=["agent", "stdio"],
        cwd=os.getcwd(),
        env=env,
        auth_method_id=auth_method_id,
    )
    try:
        await asyncio.wait_for(client.start(), timeout=10)
        return acp_models_from_setup(client.setup_result) or None
    except Exception:
        return None
    finally:
        await client.close()


async def _probe_opencode_models(command: str, profile: dict[str, Any]) -> list[str] | None:
    env = os.environ.copy()
    if profile.get("home"):
        env["HOME"] = os.path.expanduser(str(profile["home"]))
    server_url = str(profile.get("server_url") or "").strip()
    password = str(profile.get("server_password") or "").strip()
    proc: asyncio.subprocess.Process | None = None
    try:
        if not server_url:
            port = _free_port()
            proc = await asyncio.create_subprocess_exec(
                command,
                "serve",
                "--hostname=127.0.0.1",
                f"--port={port}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**env, "OPENCODE_CONFIG_CONTENT": "{}"},
            )
            server_url = await _read_opencode_server_url(proc, port)
        headers = {}
        if password:
            import base64

            token = base64.b64encode(f"opencode:{password}".encode()).decode()
            headers["Authorization"] = f"Basic {token}"
        for candidate_url in opencode_server_url_candidates(server_url):
            try:
                async with httpx.AsyncClient(base_url=candidate_url, timeout=5) as client:
                    providers = await _opencode_json(
                        client, ["provider.list", "provider/list", "provider"], headers
                    )
                    provider_list = (
                        providers.get("data")
                        if isinstance(providers.get("data"), dict)
                        else providers
                    )
                    connected = set(provider_list.get("connected") or [])
                    all_providers = provider_list.get("all") or []
                    models: list[str] = []
                    for provider in all_providers:
                        if not isinstance(provider, dict):
                            continue
                        provider_id = provider.get("id")
                        if not isinstance(provider_id, str) or provider_id not in connected:
                            continue
                        raw_models = provider.get("models")
                        if isinstance(raw_models, dict):
                            for model_id in raw_models:
                                if isinstance(model_id, str) and model_id.strip():
                                    models.append(f"{provider_id}/{model_id.strip()}")
                    if models:
                        return models
            except Exception:
                continue
        return None
    except Exception:
        return None
    finally:
        if proc and proc.returncode is None:
            proc.terminate()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=2)
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


async def _probe_acp_models(
    command: str,
    profile: dict[str, Any],
    auth_method_id: str | None = None,
) -> list[str] | None:
    from cptr.utils.agents.acp import AcpClient, acp_models_from_setup

    env = os.environ.copy()
    if profile.get("home"):
        env["HOME"] = os.path.expanduser(str(profile["home"]))
    client = AcpClient(
        command=command,
        args=["--acp"],
        cwd=os.getcwd(),
        env=env,
        auth_method_id=auth_method_id,
    )
    try:
        await asyncio.wait_for(client.start(), timeout=10)
        return acp_models_from_setup(client.setup_result) or None
    except Exception:
        return None
    finally:
        await client.close()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _read_opencode_server_url(proc: asyncio.subprocess.Process, port: int) -> str:
    assert proc.stdout is not None
    fallback = f"http://127.0.0.1:{port}"
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=1)
        if not line:
            break
        text = line.decode(errors="replace").strip()
        match = re.search(r"(https?://[^\s]+)", text)
        if match:
            return match.group(1)
    return fallback


async def _opencode_json(
    client: httpx.AsyncClient,
    paths: list[str],
    headers: dict[str, str],
) -> dict[str, Any]:
    last_error = None
    for path in paths:
        try:
            response = await client.get(f"/{path}", headers=headers)
            if response.status_code == 405:
                response = await client.post(f"/{path}", headers=headers, json={})
            response.raise_for_status()
            data = response.json()
            return data if isinstance(data, dict) else {}
        except Exception as exc:  # noqa: BLE001 - try alternate generated route names.
            last_error = exc
    if last_error:
        raise last_error
    return {}


async def get_agent_status(app_state=None, refresh: bool = False) -> dict[str, Any]:
    now = asyncio.get_running_loop().time()
    cache = getattr(app_state, "AGENTS", None) if app_state is not None else None
    if not refresh and isinstance(cache, dict):
        cached_at = cache.get("cached_at")
        if isinstance(cached_at, (int, float)):
            age = now - cached_at
            if age < DETECTION_TTL_SECONDS:
                return cache["payload"]
            if age < DETECTION_MAX_STALE_SECONDS:
                _refresh_agent_status_in_background(app_state)
                return cache["payload"]

    return await _detect_agent_status(app_state, refresh)


def _refresh_agent_status_in_background(app_state) -> None:
    """Starts one refresh, however many requests found the cache stale at the same time."""
    running = getattr(app_state, "AGENTS_REFRESH", None)
    if running is not None and not running.done():
        return

    async def refresh() -> None:
        try:
            await _detect_agent_status(app_state, False)
        except Exception:
            # The stale answer keeps being served; the next request tries again.
            pass

    app_state.AGENTS_REFRESH = asyncio.get_running_loop().create_task(refresh())


async def _detect_agent_status(app_state, refresh: bool) -> dict[str, Any]:
    now = asyncio.get_running_loop().time()
    raw_profiles = await get_raw_agent_profiles()
    implicit_defaults = raw_profiles is None
    profiles = [] if implicit_defaults else normalize_agent_profiles(raw_profiles)
    entries = []
    candidates = profiles if not implicit_defaults else default_agent_profiles()
    for profile in candidates:
        detected = await detect_profile(profile, refresh=refresh)
        if implicit_defaults and detected.status in {"not_found", "error"}:
            continue
        mode = profile.get("mode", "auto")
        models = list(dict.fromkeys([*(detected.models or []), *(profile.get("models") or [])]))
        available = mode != "disabled" and (mode != "auto" or detected.status == "ready")
        effective_profile = dict(profile)
        resolved_profile_command = _resolve_command(str(profile.get("command") or ""))
        if (
            detected.command
            and profile.get("agent") == "claude_code"
            and detected.command != resolved_profile_command
        ):
            effective_profile["command"] = detected.command
        effective_profile["models"] = models
        if models and effective_profile.get("default_model") not in models:
            effective_profile["default_model"] = models[0]
        entries.append(
            {
                "id": effective_profile["id"],
                "agent": effective_profile["agent"],
                "name": effective_profile["name"],
                "config": effective_profile,
                "detected": detected.to_dict(),
                # `detected.version` is the CLI's own line; this is the bare number for display.
                "version": display_agent_version(detected.version),
                "available": available,
                "implicit": implicit_defaults,
                "model_ids": [model_id_for_profile(effective_profile, model) for model in models],
            }
        )

    payload = {"profiles": entries}
    if app_state is not None:
        app_state.AGENTS = {"cached_at": now, "payload": payload}
    return payload


def invalidate_agent_detection_cache(app_state) -> None:
    invalidate_claude_models_cache()
    if app_state is not None and hasattr(app_state, "AGENTS"):
        delattr(app_state, "AGENTS")


async def get_available_agent_model_entries(app_state=None) -> list[dict[str, Any]]:
    status = await get_agent_status(app_state)
    entries: list[dict[str, Any]] = []
    for profile in status["profiles"]:
        if not profile["available"]:
            continue
        config = profile["config"]
        details = (profile.get("detected") or {}).get("model_details") or {}
        version = profile.get("version")
        for model in config.get("models") or []:
            model_id = model_id_for_profile(config, model)
            entry: dict[str, Any] = {
                "id": model_id,
                "name": model_id,
                "provider": "agent",
                "connection_id": f"agent:{config['id']}",
                "agent_id": config["agent"],
                "profile_id": config["id"],
            }
            # Extra keys only when the agent reported them, so clients that read only the
            # original six see exactly what they saw before.
            if version:
                entry["agent_version"] = version
            entry.update(details.get(model) or {})
            entries.append(entry)
    return entries
