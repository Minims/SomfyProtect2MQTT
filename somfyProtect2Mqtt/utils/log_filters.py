"""Logging filters: limit repeated H264 startup warnings and redact credentials."""

import asyncio
import logging
import re
import threading
import time

from aioice import stun

SECRET_PATTERNS = (
    # access_token=/refresh_token= in URLs and bodies, and 'access_token': '...' in dict/JSON dumps
    (re.compile(r"((?:access|refresh)_token['\"]?\s*[=:]\s*['\"]?)[^&\s'\",}]+", re.IGNORECASE), r"\1****"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), r"\1****"),
)


def redact_secrets(text: str) -> str:
    """Mask OAuth tokens found in a log message.

    Args:
        text (str): Message that may contain an access token.

    Returns:
        str: Message with token values replaced by ``****``.
    """
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _stun_summary(record: logging.LogRecord) -> str:
    """Correlate aioice Binding checks without logging addresses or credentials."""
    connection, protocol, _, message = record.args
    incoming = "<" in record.msg
    direction = "received" if incoming else "sent"
    tx = message.transaction_id
    summary = f"STUN protocol={protocol.id} {direction} {message.message_class.name} tx={tx.hex()[:8]}"
    if not incoming and message.message_class == stun.Class.REQUEST:
        task = getattr(connection, "_query_consent_task", None)
        transaction = protocol.transactions.get(tx)
        if getattr(transaction, "is_consent", False) or (task is not None and task is asyncio.current_task()):
            summary += " phase=consent"
        elif "USERNAME" in message.attributes:
            summary += " phase=connectivity"
        else:
            summary += " phase=discovery"
    if incoming and message.message_class in (stun.Class.RESPONSE, stun.Class.ERROR):
        summary += f" pending={tx in protocol.transactions}"
        if message.error_code is not None:
            summary += f" error={message.error_code}"
        if connection.remote_password:
            integrity = "missing"
            if "MESSAGE-INTEGRITY" in message.attributes:
                integrity = (
                    "valid" if message.check_message_integrity(connection.remote_password.encode()) else "invalid"
                )
            summary += f" integrity={integrity}"
    return summary


class SecretRedactionFilter(logging.Filter):
    """Mask OAuth tokens in every record, including urllib3 retry warnings and exception text."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "aioice.ice" and isinstance(record.args, tuple) and len(record.args) == 4:
            message = record.args[-1]
            if isinstance(message, stun.Message) and message.message_method == stun.Method.BINDING:
                record.msg = _stun_summary(record)
                record.args = ()
        message = record.getMessage()
        redacted = redact_secrets(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)
        return True


class H264DecodeWarningFilter(logging.Filter):
    """Report H264 no-frame warnings at most every five seconds per decoder thread."""

    def __init__(self) -> None:
        super().__init__()
        self._decoder = threading.local()

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if (
            record.levelno != logging.WARNING
            or logging.getLogger(record.name).getEffectiveLevel() <= logging.DEBUG
            or not message.startswith("RTCRtpReceiver(video) failed to decode H264 frame:")
            or "[h264] no frame!" not in message
        ):
            return True
        now = time.monotonic()
        if now - getattr(self._decoder, "last_warning", float("-inf")) < 5:
            self._decoder.suppressed += 1
            return False
        suppressed = getattr(self._decoder, "suppressed", 0)
        if suppressed:
            record.msg = message + f" ({suppressed} similar warnings suppressed)"
            record.args = ()
        self._decoder.last_warning = now
        self._decoder.suppressed = 0
        return True


class RtpPacketLogFilter(logging.Filter):
    """Keep per-packet RTP traces from crowding out WebRTC diagnostics."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno != logging.DEBUG or record.name not in ("aiortc.rtcrtpreceiver", "aiortc.rtcrtpsender"):
            return True
        message = record.getMessage()
        return " < RtpPacket(" not in message and " > RtpPacket(" not in message
