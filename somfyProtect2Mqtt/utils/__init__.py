"""Utils package"""

import codecs
import logging
import logging.handlers
import os
from typing import Any, Dict, Iterable

import yaml
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from utils.log_filters import H264DecodeWarningFilter, RtpPacketLogFilter, SecretRedactionFilter
from yaml.parser import ParserError

LOGGER = logging.getLogger(__name__)


def parse_boolean(payload: str) -> bool:
    """Safely parse a string payload into a boolean.

    Args:
        payload (str): The payload string to parse.

    Returns:
        bool: True if the payload evaluates to a truthy value, False otherwise.
    """
    if not payload:
        return False
    return payload.lower() in ("true", "1", "yes", "on", "t", "y")


def setup_logger(debug: bool = False, filename: str = "/var/log/somfyProtect.log") -> None:
    """Configure logging.

    Tries to add a FileHandler for *filename*. If the path is not writable
    (e.g. read-only volume in a Docker/HA add-on container), falls back to
    stdout-only logging and emits a warning so the problem is visible.

    Args:
        debug (bool): Enable debug logging when True.
        filename (str): Log filename. Ignored when the path is not writable.
    """
    log_level = logging.DEBUG if debug else logging.INFO
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    file_error = None
    try:
        handlers.append(logging.FileHandler(filename=filename))
    except OSError as e:
        file_error = e
    for handler in handlers:
        handler.addFilter(RtpPacketLogFilter())
        handler.addFilter(SecretRedactionFilter())
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] [%(name)s:%(lineno)d] %(message)s",
        handlers=handlers,
        force=True,
    )
    decoder_logger = logging.getLogger("aiortc.rtcrtpreceiver")
    if not any(isinstance(item, H264DecodeWarningFilter) for item in decoder_logger.filters):
        decoder_logger.addFilter(H264DecodeWarningFilter())
    if file_error is not None:
        logging.warning("Cannot open log file %s (%s) — logging to stdout only.", filename, file_error)


def read_config_file(config_file: str) -> Dict[str, Any]:
    """Read a YAML config file.

    Args:
        config_file (str): Config file path.

    Returns:
        Dict[str, Any]: Parsed config dictionary.
    """
    if not config_file:
        LOGGER.error("Config file path is missing")
        return {}
    logging.info(f"Reading config file {config_file}")
    if not os.path.isfile(config_file):
        LOGGER.error(f"File {config_file} not found")
        return {}

    with codecs.open(config_file, "r", "utf8") as file_handler:
        try:
            conf = yaml.load(file_handler, Loader=yaml.FullLoader)
        except ParserError:
            logging.warning(f"Unable to parse config file {config_file}")
            conf = None
    if conf is None:
        conf = {}
    return conf


def build_retry_adapter(status_forcelist: Iterable[int]) -> HTTPAdapter:
    """Create a retry adapter for requests sessions.

    Args:
        status_forcelist (Iterable[int]): HTTP status codes to retry.

    Returns:
        HTTPAdapter: Configured retry adapter.
    """
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        status=3,
        backoff_factor=0.5,
        status_forcelist=list(status_forcelist),
        allowed_methods=frozenset(["HEAD", "GET", "POST", "PUT", "DELETE", "OPTIONS", "TRACE", "PATCH"]),
        raise_on_status=False,
    )
    return HTTPAdapter(max_retries=retry)
