"""Tests that OAuth tokens never reach the log output."""

import io
import logging

import pytest
from utils.log_filters import SecretRedactionFilter, redact_secrets

TOKEN = "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9.payload.signature-_value"


def test_redact_access_token_in_query_string():
    text = f"Retrying after connection broken: /event/site/S/device/D/events?access_token={TOKEN}"
    redacted = redact_secrets(text)
    assert TOKEN not in redacted
    assert redacted.endswith("access_token=****")


def test_redact_keeps_following_parameters():
    redacted = redact_secrets(f"/x?access_token={TOKEN}&limit=10")
    assert redacted == "/x?access_token=****&limit=10"


def test_redact_bearer_header():
    redacted = redact_secrets(f"Authorization: Bearer {TOKEN}")
    assert redacted == "Authorization: Bearer ****"


@pytest.fixture(name="captured_logger")
def fixture_captured_logger():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretRedactionFilter())
    logger = logging.getLogger("urllib3.connectionpool.test_redaction")
    logger.addHandler(handler)
    logger.propagate = False
    logger.setLevel(logging.INFO)
    yield logger, stream
    logger.removeHandler(handler)


def test_filter_redacts_formatted_arguments(captured_logger):
    logger, stream = captured_logger
    logger.warning("Retrying (%r) after connection broken by %r: %s", "Retry", "SSLError", f"/e?access_token={TOKEN}")
    assert TOKEN not in stream.getvalue()
    assert "access_token=****" in stream.getvalue()


def test_filter_redacts_exception_text(captured_logger):
    logger, stream = captured_logger
    try:
        raise ValueError(f"Max retries exceeded with url: /e?access_token={TOKEN}")
    except ValueError:
        logger.exception("Error processing device")
    assert TOKEN not in stream.getvalue()


def test_setup_logger_adds_redaction_filter(tmp_path):
    from utils import setup_logger  # pylint: disable=import-outside-toplevel

    setup_logger(debug=False, filename=str(tmp_path / "redaction.log"))
    root = logging.getLogger()
    try:
        assert root.handlers
        assert all(any(isinstance(f, SecretRedactionFilter) for f in h.filters) for h in root.handlers)
    finally:
        for handler in [h for h in root.handlers if isinstance(h, logging.FileHandler)]:
            handler.close()
            root.removeHandler(handler)


def test_redact_refresh_token_in_body():
    redacted = redact_secrets(f"grant_type=refresh_token&refresh_token={TOKEN}&client_id=x")
    assert redacted == "grant_type=refresh_token&refresh_token=****&client_id=x"


def test_redact_token_dict_repr():
    redacted = redact_secrets(f"Obtained token {{'access_token': '{TOKEN}', 'refresh_token': \"{TOKEN}\", 'expires_in': 3600}}.")
    assert TOKEN not in redacted
    assert "'access_token': '****'" in redacted
    assert "'expires_in': 3600" in redacted
