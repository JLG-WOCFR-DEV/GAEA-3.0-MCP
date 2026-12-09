"""Asking the user before a risky action: an MCP dialog, or ``confirm=true``.

Author: Thilothaman Viswesvaran <thiloth.studio@gmail.com>

A tool that has a risky action takes one hidden argument, ``confirmed``, filled by a resolver: the SDK
puts the resolver's question to the user (an ``InputRequiredResult`` round from protocol 2026-07-28 on,
``elicitation/create`` before) and hands the outcome to the tool body. That answer is not a tool
argument, so the model cannot give it.

``verdict`` reads the outcome: ``yes`` (accepted with the box ticked), ``no`` (declined, cancelled or
not ticked), ``nobody`` (the client cannot ask) or ``none`` (nothing was asked).

Every risky action is strict (``must_confirm``; since 0.1.1 also ``files archive`` and ``settings
delete_region``):
- a client with elicitation: the dialog decides; ``confirm`` does not replace it.
- a client without: the action is refused with ``confirm_required`` and one line that says exactly what
  would happen, unless the call carries ``confirm=true``. The model is told to ask the user in chat
  first (``REQUIRED_FIX``, and ``RISKY`` in every tool description). Nothing proceeds silently.
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context, Elicit
from pydantic import BaseModel, Field

from ..core.errors import GaeaError

NO_CLIENT = "confirm_unavailable"  # the resolver's answer when nobody can be asked
REQUIRED_FIX = "Ask the user in chat; call again with confirm=true only after they say yes."
RISKY = "Risky: ask the user before passing confirm=true."


class Confirm(BaseModel):
    confirm: bool = Field(description="Yes, go ahead")


def can_ask(ctx: Context) -> bool:
    """True when the client declared form elicitation (the dialog that asks the user)."""
    try:
        capabilities = ctx.client_capabilities
    except Exception:  # noqa: BLE001 - no session: nobody to ask
        return False
    asking = capabilities.elicitation if capabilities is not None else None
    return asking is not None and (asking.form is not None or asking.url is None)


def ask(question: str, ctx: Context, schema: type[BaseModel] = Confirm) -> Any:
    """What a resolver returns to have ``question`` put to the user."""
    return Elicit(question, schema) if can_ask(ctx) else NO_CLIENT


def answer_data(answer: Any) -> Any:
    """The accepted content of an elicitation outcome, else None."""
    return getattr(answer, "data", None) if getattr(answer, "action", None) == "accept" else None


def verdict(answer: Any) -> str:
    """``yes`` | ``no`` | ``nobody`` | ``none`` for the outcome a resolver handed to the tool."""
    if answer is None:
        return "none"
    data = answer_data(answer)
    if data is None and getattr(answer, "action", None) == "accept":
        return "none"  # the resolver asked nothing and returned None: the SDK hands that on as accepted
    if data == NO_CLIENT:
        return "nobody"
    return "yes" if getattr(data, "confirm", None) is True else "no"


def one_line(text: str, limit: int = 400) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def must_confirm(answer: Any, what: str, confirm: bool = False) -> bool:
    """True = go ahead; False = the user said no in the dialog (say "not confirmed").

    ``what`` says exactly what will happen (the dialog's question). With nobody to ask, only
    ``confirm=true`` lets the action through; without it: ``confirm_required``.
    """
    found = verdict(answer)
    if found in ("nobody", "none"):
        if confirm is True:
            return True
        raise GaeaError("confirm_required", "Needs the user's yes: " + one_line(what), REQUIRED_FIX)
    return found == "yes"
