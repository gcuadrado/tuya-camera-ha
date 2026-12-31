"""Recognise a doorbell call without keeping picture links or keys."""
from __future__ import annotations

import base64
import binascii
import json
import re

# Intercoms announce a call in one of these data points; the last two also carry
# motion alarms, so their command has to be read.
PLAIN_CODES = ("doorbell_active", "doorbell_pic")
COMMAND_CODES = ("alarm_message", "initiative_message")
RING_CODES = PLAIN_CODES + COMMAND_CODES
RING_MARK = "ring:"
_COMMAND = re.compile(r"[a-z0-9_]{1,40}")


def message_command(value) -> str | None:
    """Return only the command name of a base64 or plain JSON message."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "ignore")
    if not isinstance(value, str) or not value or len(value) > 65536:
        return None
    body = None
    if value.lstrip().startswith("{"):
        body = value
    else:
        try:
            body = base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
        except (ValueError, binascii.Error):
            return None
    try:
        message = json.loads(body)
    except ValueError:
        return None
    command = message.get("cmd") if isinstance(message, dict) else None
    return command if isinstance(command, str) and _COMMAND.fullmatch(command) else None


def ring_command(code: str, value) -> str | None:
    """Return what announced the call, or None when the message is not a call."""
    if not isinstance(value, (str, bytes)) or not value:
        return None
    if code in PLAIN_CODES:
        return code
    if code in COMMAND_CODES:
        command = message_command(value)
        if command and "doorbell" in command:
            return command
    return None
