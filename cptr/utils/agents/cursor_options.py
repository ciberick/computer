"""Cursor's per-model options: effort, fast mode and context size.

Cursor Agent (with the `parameterizedModelPicker` capability) describes every model with its own
`configOptions`, the same picker its UI shows:

    {"id": "reasoning_effort", "category": "thought_level", "type": "select",
     "currentValue": "high", "options": [{"value": "low"}, ...]}
    {"id": "fast", "category": "model_config", "options": [{"value": "false"}, {"value": "true"}]}
    {"id": "context", "category": "model_config", "options": [{"value": "256k"}, {"value": "500k"}]}

The effort option is not named the same on every model (`effort`, `reasoning_effort`,
`reasoning`) and its levels differ (`xhigh` on most, `extra-high` on some GPT models), so it is
found by its category and its levels are normalised to cptr's spelling. A boolean `thinking`
option shares that category and is not an effort.

Detection reads these into the model entries clients see (`effort_levels`, `fast_default`,
`context_options`, ...); a turn applies the chat's choices with `session/set_config_option`.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

EFFORT_CATEGORY = "thought_level"
FAST_ID = "fast"
CONTEXT_ID = "context"

# Cursor spelling -> cptr spelling. Everything else is already the same word.
_EFFORT_ALIASES = {"extra-high": "xhigh", "extra_high": "xhigh"}


def _values(option: dict[str, Any]) -> list[str]:
    return [
        o["value"]
        for o in option.get("options") or []
        if isinstance(o, dict) and isinstance(o.get("value"), str)
    ]


def _is_boolean(option: dict[str, Any]) -> bool:
    return set(_values(option)) <= {"true", "false"}


def normalize_effort(value: str) -> str:
    return _EFFORT_ALIASES.get(value, value)


def effort_option(options: list[Any]) -> dict[str, Any] | None:
    """The model's effort select, whatever its id; None when the model takes none."""
    for option in options:
        if (
            isinstance(option, dict)
            and option.get("category") == EFFORT_CATEGORY
            and option.get("type") == "select"
            and _values(option)
            and not _is_boolean(option)
        ):
            return option
    return None


def _option(options: list[Any], option_id: str) -> dict[str, Any] | None:
    for option in options:
        if isinstance(option, dict) and option.get("id") == option_id and _values(option):
            return option
    return None


def model_details(item: dict[str, Any]) -> dict[str, Any]:
    """What a `cursor/list_available_models` row adds to cptr's model entry.

    Keys appear only when the model has the option, except `effort_levels`, which is an empty list
    for a model with no effort - that is how clients tell "takes none" from "unknown".
    """
    details: dict[str, Any] = {}
    name = item.get("name")
    if isinstance(name, str) and name.strip():
        details["display_name"] = name.strip()
    options = item.get("configOptions")
    if not isinstance(options, list):
        return details

    effort = effort_option(options)
    if effort is None:
        details["effort_levels"] = []
    else:
        details["effort_levels"] = [normalize_effort(v) for v in _values(effort)]
        current = effort.get("currentValue")
        if isinstance(current, str):
            details["effort_default"] = normalize_effort(current)

    fast = _option(options, FAST_ID)
    if fast is not None:
        details["fast_default"] = fast.get("currentValue") == "true"

    context = _option(options, CONTEXT_ID)
    if context is not None and len(_values(context)) > 1:
        details["context_options"] = _values(context)
        current = context.get("currentValue")
        if isinstance(current, str):
            details["context_default"] = current

    return details


def _wanted_effort(chat_params: dict[str, Any]) -> str | None:
    value = chat_params.get("reasoningEffort") or chat_params.get("reasoning_effort")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _wanted_fast(chat_params: dict[str, Any]) -> bool | None:
    value = chat_params.get("fast")
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    return None


def _wanted_context(chat_params: dict[str, Any]) -> str | None:
    value = chat_params.get("context")
    return value.strip() if isinstance(value, str) and value.strip() else None


def planned_settings(options: list[Any], chat_params: dict[str, Any]) -> list[tuple[str, str]]:
    """The `(configId, value)` pairs to send so the session matches the chat's choices.

    Only what the current model offers, in its own spelling, and only when it differs from what the
    session already has. A choice the model does not offer is skipped (and logged), never sent:
    Cursor refuses an invalid value, and a refused option must not cost the turn.
    """
    plan: list[tuple[str, str]] = []

    effort = _wanted_effort(chat_params)
    option = effort_option(options) if effort else None
    if effort and option is not None:
        match = next((v for v in _values(option) if normalize_effort(v) == effort), None)
        if match is None:
            log.info("Cursor: effort %r not offered by this model (%s)", effort, _values(option))
        elif option.get("currentValue") != match:
            plan.append((str(option["id"]), match))

    fast = _wanted_fast(chat_params)
    option = _option(options, FAST_ID) if fast is not None else None
    if fast is not None and option is not None:
        value = "true" if fast else "false"
        if value in _values(option) and option.get("currentValue") != value:
            plan.append((FAST_ID, value))

    context = _wanted_context(chat_params)
    option = _option(options, CONTEXT_ID) if context else None
    if context and option is not None:
        match = next((v for v in _values(option) if v.lower() == context.lower()), None)
        if match is None:
            log.info("Cursor: context %r not offered by this model (%s)", context, _values(option))
        elif option.get("currentValue") != match:
            plan.append((CONTEXT_ID, match))

    return plan


async def set_config_option(client: Any, config_id: str, value: str) -> list[Any] | None:
    """One `session/set_config_option`; returns the session's options after it, when it says."""
    result = await client.request(
        "session/set_config_option",
        {"sessionId": client.session_id, "configId": config_id, "value": value},
    )
    options = result.get("configOptions") if isinstance(result, dict) else None
    return options if isinstance(options, list) else None


async def apply_model_and_options(client: Any, model: str, chat_params: dict[str, Any]) -> None:
    """Selects [model] and then the chat's effort, fast mode and context on the session.

    The options belong to the model, so they are read from the answer to selecting it. Any failure
    here is logged and the turn goes on with Cursor's defaults: a missing option is worse than a
    turn that never ran.
    """
    options = (client.setup_result or {}).get("configOptions")
    options = options if isinstance(options, list) else []
    if model != "default":
        try:
            options = await set_config_option(client, client.model_config_id or "model", model) or options
        except Exception:  # noqa: BLE001 - fall back to the generic path
            await client.set_model(model)
            return

    for config_id, value in planned_settings(options, chat_params):
        try:
            options = await set_config_option(client, config_id, value) or options
        except Exception as exc:  # noqa: BLE001
            log.warning("Cursor: could not set %s=%s: %s", config_id, value, exc)
