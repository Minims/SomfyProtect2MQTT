"""Somfy Protect Sso"""

import base64
import json
import logging
import os
import tempfile
import threading
import time
from json import JSONDecodeError
from typing import Any, Callable, Dict, Optional

from exceptions import SomfyProtectInitError
from oauthlib.oauth2 import LegacyApplicationClient, MissingTokenError, TokenExpiredError
from oauthlib.oauth2.rfc6749.errors import OAuth2Error
from requests import RequestException, Response
from requests_oauthlib import OAuth2Session
from utils import build_retry_adapter

LOGGER = logging.getLogger(__name__)

SOMFY_PROTECT_TOKEN = "https://sso.myfox.io/oauth/oauth/v2/token/jwt"

CLIENT_ID = (
    "ODRlZGRmNDgtMmI4ZS0xMWU1LWIyYTUtMTI0Y2ZhYjI1NTk1XzQ3NWJ1cXJmOHY4a2d3"
    "b280Z293MDhna2tjMGNrODA0ODh3bzQ0czhvNDhzZzg0azQw"
)
CLIENT_SECRET = "NGRzcWZudGlldTB3Y2t3d280MGt3ODQ4Z3c0bzBjOGs0b3djODBrNGdvMGNzMGs4NDQ="

DEFAULT_CACHE_FILENAME = "token.json"


def resolve_token_cache_path(config_file: str | None = None) -> str:
    """Resolve the token cache path.

    Args:
        config_file (str | None): Config file path.

    Returns:
        str: Token cache path.
    """
    if config_file:
        config_dir = os.path.dirname(os.path.abspath(config_file))
        if config_dir:
            return os.path.join(config_dir, DEFAULT_CACHE_FILENAME)
    return DEFAULT_CACHE_FILENAME


def read_token_from_file(cache_path: str = DEFAULT_CACHE_FILENAME) -> Dict[str, Any]:
    """Retrieve a token from a file."""
    try:
        with open(file=cache_path, mode="r", encoding="utf8") as cache:
            return json.loads(cache.read())
    except IOError, JSONDecodeError:
        return {}


def write_token_to_file(token: Dict[str, Any], cache_path: str = DEFAULT_CACHE_FILENAME) -> None:
    """Write a token into a file."""
    cache_dir = os.path.dirname(os.path.abspath(cache_path))
    if cache_dir:
        os.makedirs(cache_dir, mode=0o700, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".token-", dir=cache_dir or None, text=True)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, mode="w", encoding="utf8") as cache:
            cache.write(json.dumps(token))
        os.replace(tmp_path, cache_path)
        os.chmod(cache_path, 0o600)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def ensure_token_cache_writable(cache_path: str) -> None:
    """Ensure the token cache path can be written before requesting tokens."""
    cache_path = os.path.abspath(cache_path)
    cache_dir = os.path.dirname(cache_path)
    if os.path.isdir(cache_path):
        raise SomfyProtectInitError("Token cache path {} is a directory".format(cache_path))

    tmp_path = None
    try:
        if cache_dir:
            os.makedirs(cache_dir, mode=0o700, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".token-write-test-", dir=cache_dir or None, text=True)
        os.close(fd)
    except OSError as e:
        raise SomfyProtectInitError(
            "Token cache directory {} is not writable. Mount the config directory as a writable persistent volume "
            "so {} can be saved.".format(cache_dir or os.getcwd(), DEFAULT_CACHE_FILENAME)
        ) from e
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


def build_token_updater(cache_path: str) -> Callable[[Dict[str, Any]], None]:
    """Create a token updater bound to a cache path.

    Args:
        cache_path (str): Token cache path.

    Returns:
        Callable[[Dict[str, Any]], None]: Token updater callback.
    """

    def _token_updater(token: Dict[str, Any]) -> None:
        write_token_to_file(token, cache_path)

    return _token_updater


def migrate_legacy_token_cache(cache_path: str) -> None:
    """Migrate a legacy token cache from the working directory.

    Args:
        cache_path (str): Target token cache path.
    """
    target_path = os.path.abspath(cache_path)
    legacy_path = os.path.abspath(DEFAULT_CACHE_FILENAME)
    if legacy_path == target_path:
        return
    if os.path.isfile(target_path) or not os.path.isfile(legacy_path):
        return

    token = read_token_from_file(legacy_path)
    if not token:
        LOGGER.warning("Skipping legacy token cache migration from {}".format(legacy_path))
        return

    write_token_to_file(token, target_path)
    try:
        os.remove(legacy_path)
    except OSError as e:
        LOGGER.warning("Unable to remove legacy token cache {}: {}".format(legacy_path, e))
    else:
        LOGGER.info("Migrated legacy token cache to {}".format(target_path))


class SomfyProtectSso:
    """Somfy Protect Sso"""

    def __init__(
        self,
        username: str,
        password: str,
        token: Optional[Dict[str, Any]] = None,
        token_cache_path: str = DEFAULT_CACHE_FILENAME,
        token_updater: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.username = username
        self.password = password
        self.token_cache_path = token_cache_path
        self._oauth_lock = threading.RLock()
        self.client_id = base64.b64decode(CLIENT_ID).decode("utf-8")
        self.client_secret = base64.b64decode(CLIENT_SECRET).decode("utf-8")
        self._token_retry_after_seconds = 0
        self._token_rate_limit_deadline = 0.0
        if token_updater is None:
            token_updater = build_token_updater(self.token_cache_path)
        self.token_updater = token_updater

        extra = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }

        if token is None:
            token = read_token_from_file(self.token_cache_path)
        self._oauth = OAuth2Session(
            client=LegacyApplicationClient(client_id=self.client_id),
            token=token,
            auto_refresh_kwargs=extra,
            token_updater=token_updater,
        )
        self._oauth.headers["User-Agent"] = "Somfy Protect"
        self._oauth.register_compliance_hook("access_token_response", self._capture_token_response)
        adapter = build_retry_adapter([429, 500, 502, 503, 504])
        self._oauth.mount("https://", adapter)
        self._oauth.mount("http://", adapter)

    def _capture_token_response(self, response: Response) -> Response:
        if response.status_code != 429:
            return response

        retry_after_header = response.headers.get("X-RateLimit-Retry-After")
        remaining = response.headers.get("X-RateLimit-Remaining", "?")
        limit = response.headers.get("X-RateLimit-Limit", "?")

        retry_after_seconds = 0
        if retry_after_header is not None:
            try:
                retry_after_seconds = max(int(retry_after_header), 0)
            except TypeError, ValueError:
                retry_after_seconds = 0

        self._token_retry_after_seconds = retry_after_seconds
        if retry_after_seconds > 0:
            self._token_rate_limit_deadline = time.monotonic() + retry_after_seconds

        LOGGER.warning(
            "Somfy token rate-limited (429): remaining={} limit={} retry_after={}s".format(
                remaining,
                limit,
                retry_after_seconds,
            )
        )
        return response

    def _has_active_rate_limit_locked(self) -> bool:
        return self._token_rate_limit_deadline > time.monotonic()

    def _wait_for_rate_limit_reset_locked(self) -> None:
        wait_seconds = self._token_rate_limit_deadline - time.monotonic()
        if wait_seconds <= 0:
            return
        LOGGER.warning(
            "Somfy token requests paused for {:.1f}s due to rate limit (retry_after={}s)".format(
                wait_seconds,
                self._token_retry_after_seconds,
            )
        )
        # Release the lock while sleeping so that other threads (WebSocket,
        # API loop) are not blocked for the full backoff duration.
        self._oauth_lock.release()
        try:
            time.sleep(wait_seconds)
        finally:
            self._oauth_lock.acquire()

    @property
    def oauth(self) -> OAuth2Session:
        """Expose the underlying OAuth2 session."""
        return self._oauth

    def get_token(self, *, blocking: bool = True) -> Dict[str, Any]:
        """Return a token copy, or an empty dict if a nonblocking read is busy."""
        if not self._oauth_lock.acquire(blocking=blocking):
            return {}
        try:
            return dict(self._oauth.token or {})
        finally:
            self._oauth_lock.release()

    def set_token(self, token: Dict[str, Any]) -> Dict[str, Any]:
        """Persist a new token in the shared OAuth session."""
        with self._oauth_lock:
            self._oauth.token = token
        return token

    def request(
        self,
        method: str,
        url: str,
        retry_on_auth_error: bool = True,
        **kwargs: Any,
    ) -> tuple[Response, bool]:
        """Run a synchronized OAuth request.

        Args:
            method (str): HTTP method name.
            url (str): Fully qualified URL.
            retry_on_auth_error (bool): Retry once after token refresh on 401/403.
            **kwargs: Extra request arguments.

        Returns:
            tuple[Response, bool]: Response and whether a refresh happened.
        """
        refreshed = False
        with self._oauth_lock:
            response, expired_refresh = self._request_locked(method, url, **kwargs)
            refreshed = refreshed or expired_refresh
            if retry_on_auth_error and response.status_code in (401, 403):
                self._refresh_tokens_locked()
                refreshed = True
                response, expired_refresh = self._request_locked(method, url, **kwargs)
                refreshed = refreshed or expired_refresh
        return response, refreshed

    def _request_locked(self, method: str, url: str, **kwargs: Any) -> tuple[Response, bool]:
        try:
            return getattr(self._oauth, method)(url, **kwargs), False
        except TokenExpiredError:
            self._refresh_tokens_locked()
            return getattr(self._oauth, method)(url, **kwargs), True

    def _request_token_locked(self) -> Dict[str, Any]:
        LOGGER.info("Requesting Token")
        for attempt in range(2):
            self._wait_for_rate_limit_reset_locked()
            try:
                token = self._oauth.fetch_token(
                    SOMFY_PROTECT_TOKEN,
                    username=self.username,
                    password=self.password,
                    client_id=self.client_id,
                    client_secret=self.client_secret,
                    include_client_id=True,
                )
            except MissingTokenError:
                if attempt == 0 and self._has_active_rate_limit_locked():
                    LOGGER.warning("Token request failed due to rate limit. Retrying after backoff")
                    continue
                raise
            self._oauth.token = token
            return token

        raise MissingTokenError(description="Missing access token parameter.")

    def _refresh_tokens_locked(self, rejected_access_token: str | None = None) -> Dict[str, Any]:
        LOGGER.info("Refreshing Token")
        try:
            token = None
            for attempt in range(2):
                self._wait_for_rate_limit_reset_locked()
                if rejected_access_token is not None:
                    current = self._oauth.token or {}
                    if current.get("access_token") and current["access_token"] != rejected_access_token:
                        return dict(current)
                try:
                    token = self._oauth.refresh_token(SOMFY_PROTECT_TOKEN)
                    break
                except MissingTokenError:
                    if attempt == 0 and self._has_active_rate_limit_locked():
                        LOGGER.warning("Token refresh failed due to rate limit. Retrying after backoff")
                        continue
                    raise
            if token is None:
                raise MissingTokenError(description="Missing access token parameter.")
        except (RequestException, TokenExpiredError, ValueError, MissingTokenError, OAuth2Error) as e:
            LOGGER.warning("Refresh failed, requesting new token: {}".format(e))
            token = self._request_token_locked()
        else:
            self._oauth.token = token

        if self.token_updater is not None:
            self.token_updater(token)

        LOGGER.info("New Token: ****")
        return token

    def request_token(
        self,
    ) -> Dict[str, Any]:
        """Generic method for fetching a Somfy Protect access token.

        Returns:
            Dict[str, Any]: Token
        """
        with self._oauth_lock:
            return self._request_token_locked()

    def refresh_tokens(self) -> Dict[str, Any]:
        """Refresh and return new Somfy tokens.

        Returns:
            Dict[str, Any]: Token
        """
        with self._oauth_lock:
            return self._refresh_tokens_locked()

    def refresh_rejected_token(self, rejected_access_token: str) -> Dict[str, Any]:
        """Refresh only if the WebSocket rejected the token still in use.

        Args:
            rejected_access_token (str): Access token used by the rejected connection.

        Returns:
            Dict[str, Any]: Current token, refreshed over the network when needed.
        """
        with self._oauth_lock:
            return self._refresh_tokens_locked(rejected_access_token)


def init_sso(config: dict, config_file: str | None = None) -> Optional[SomfyProtectSso]:
    """Init SSO

    Args:
        config (dict): Global Configuration

    Raises:
        SomfyProtectInitError: Unable to init
    """
    logging.info("Init SSO")
    somfy_config = config.get("somfy_protect") or {}
    username = somfy_config.get("username")
    password = somfy_config.get("password")
    if username is None or password is None:
        raise SomfyProtectInitError("Username/Password is missing in config")

    cache_path = resolve_token_cache_path(config_file)
    ensure_token_cache_writable(cache_path)
    migrate_legacy_token_cache(cache_path)
    sso = SomfyProtectSso(username=username, password=password, token_cache_path=cache_path)
    if not os.path.isfile(cache_path):
        token = sso.request_token()
        write_token_to_file(token, cache_path)
    return sso
