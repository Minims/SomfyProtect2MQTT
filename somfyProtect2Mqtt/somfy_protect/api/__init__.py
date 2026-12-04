"""Somfy Protect Api"""

import base64
import json
import logging
import os
import tempfile
import threading
import time
from json import JSONDecodeError
from typing import Any, Callable, Dict, List, Optional, Union
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import certifi
from constants import REQUEST_TIMEOUT
from requests import Response
from requests.exceptions import RequestException, SSLError
from requests_oauthlib import OAuth2Session
from somfy_protect.api.devices.category import Category
from somfy_protect.api.model import AvailableStatus, Device, Site, User
from somfy_protect.sso import SomfyProtectSso

LOGGER = logging.getLogger(__name__)
SIREN_TEST_SOUNDS = [
    "smokeExtended",
    "siren1s",
    "armed",
    "disarmed",
    "intrusion",
    "ok",
]
TEST_SIREN_ACTIONS = [f"test_{sound}" for sound in SIREN_TEST_SOUNDS]


BASE_URL = "https://api.myfox.io"
# Don't know how it works for now.
VIDEO_URL = "https://video.myfox.io"
# video.myfox.io still chains to DigiCert Global Root CA, which certifi no longer ships.
VIDEO_EXTRA_CA = os.path.join(os.path.dirname(os.path.dirname(__file__)), "certs", "digicert_global_root_ca.pem")
_VIDEO_CA_BUNDLE_LOCK = threading.Lock()
_VIDEO_CA_BUNDLE: str | None = None
# (MEDIA_TYPE_VIDEO, 1, 1; MEDIA_TYPE_AUDIO, 0, 0)

ACCESS_LIST = ["gate", "latch", "lock", "unlock", "force_lock"]

ACTION_LIST = [
    "shutter_open",
    "shutter_close",
    "autoprotection_pause",
    "battery_changed",
    "change_video_backend",
    "checkin",
    "checkout",
    "firmware_update_start",
    "range_test_start",
    "range_test_stop",
    "garage_close",
    "garage_learn",
    "garage_open",
    "gate_close",
    "gate_learn",
    "gate_open",
    "light_learn",
    "light_off",
    "light_on",
    "mounted",
    "prepare_push_to_talk",
    "reboot",
    "halt",
    "rolling_shutter_down",
    "rolling_shutter_learn",
    "rolling_shutter_up",
    "measure_ambient_light",
    "stream_start",
    "stream_stop",
    "test_extend",
    "test_stop",
    "siren_3_sec",
    "test_start",
    "test_mfa",
    "sound_test",
]


class SomfyProtectApi:
    """Somfy Protect Api Class"""

    def __init__(self, sso: SomfyProtectSso):
        self.sso = sso
        self._metrics = {}

    def _request(self, method: str, path: str, base_url: str = BASE_URL, **kwargs: Any) -> Response:
        """Make an HTTP request.

        We don't use the built-in token refresh mechanism of OAuth2 session because
        we want to allow overriding the token refresh logic.

        Args:
            method (str): HTTP method.
            path (str): Request path.
            base_url (str): Base URL for the request.
            **kwargs: Extra arguments passed to the HTTP client.

        Returns:
            Response: Requests response object.

        Raises:
            RequestException: When the HTTP request fails.
        """

        url = f"{base_url}{path}"
        kwargs.setdefault("timeout", REQUEST_TIMEOUT)
        if base_url == VIDEO_URL:
            kwargs.setdefault("verify", video_ca_bundle())

        start_time = time.monotonic()
        try:
            response, refreshed = self.sso.request(method, url, **kwargs)
        except SSLError as exc:
            if not kwargs.get("verify") is False:
                LOGGER.warning("SSL verification failed for {}, retrying with verify=False: {}".format(_redact_url(url), exc))
                kwargs["verify"] = False
                try:
                    response, refreshed = self.sso.request(method, url, **kwargs)
                except RequestException as inner_exc:
                    LOGGER.error("Request failed {} {}: {}".format(method.upper(), _redact_url(url), inner_exc))
                    raise
            else:
                LOGGER.error("Request failed {} {}: {}".format(method.upper(), _redact_url(url), exc))
                raise
        except RequestException as exc:
            LOGGER.error("Request failed {} {}: {}".format(method.upper(), _redact_url(url), exc))
            raise

        elapsed_ms = (time.monotonic() - start_time) * 1000
        self._record_metrics(method, path, response.status_code, elapsed_ms, refreshed)
        LOGGER.debug(
            "API {} {} -> {} in {:.1f}ms".format(
                method.upper(),
                _redact_url(url),
                response.status_code,
                elapsed_ms,
            )
        )

        return response

    def _record_metrics(self, method: str, path: str, status: int, elapsed_ms: float, refreshed: bool) -> None:
        key = f"{method.upper()} {path}"
        stats = self._metrics.get(key, {"count": 0, "total_ms": 0.0, "errors": 0, "refresh": 0})
        stats["count"] += 1
        stats["total_ms"] += elapsed_ms
        if status >= 400:
            stats["errors"] += 1
        if refreshed:
            stats["refresh"] += 1
        self._metrics[key] = stats

    def get(self, path: str, base_url: str = BASE_URL) -> Response:
        """Fetch a URL from the Somfy Protect API.

        Args:
            path (str): Request path.
            base_url (str): Base URL for the request.

        Returns:
            Response: Requests response object.
        """
        LOGGER.debug("{}".format(_redact_url(f"{base_url}{path}")))
        return self._request("get", path, base_url)

    def post(self, path: str, *, payload: Dict[str, Any]) -> Response:
        """Post data to the Somfy Protect API.

        Args:
            path (str): Request path.
            payload (Dict[str, Any]): JSON payload.

        Returns:
            Response: Requests response object.
        """
        return self._request("post", path, json=payload)

    def put(self, path: str, *, payload: Dict[str, Any]) -> Response:
        """Put data to the Somfy Protect API.

        Args:
            path (str): Request path.
            payload (Dict[str, Any]): JSON payload.

        Returns:
            Response: Requests response object.
        """
        return self._request("put", path, json=payload)

    def get_sites(self) -> List[Site]:
        """Get all sites.

        Returns:
            List[Site]: Sites returned by the API.
        """
        response = self.get("/v3/site")
        response.raise_for_status()
        return [Site(**s) for s in response.json().get("items")]

    def get_site(self, site_id: str) -> Site:
        """Get a site.

        Args:
            site_id (str): Site ID.


        Returns:
            Site: Site returned by the API.
        """
        response = self.get(f"/v3/site/{site_id}")
        response.raise_for_status()
        return Site(**response.json())

    def get_site_scenario(self, site_id: str) -> Dict[str, Any]:
        """Get site scenarios.

        Args:
            site_id (str): Site ID.


        Returns:
            Dict[str, Any]: Scenario payload.
        """
        response = self.get(f"/v4/api/site/{site_id}/device/all/scenario")
        response.raise_for_status()
        return response.json()

    def update_security_level(self, site_id: str, security_level: Union[AvailableStatus, str]) -> Dict:
        """Set alarm security level.

        Args:
            site_id (str): Site ID.
            security_level (Union[AvailableStatus, str]): Target security level.

        Returns:
            Dict[str, Any]: API response payload.
        """
        if isinstance(security_level, AvailableStatus):
            status = security_level.name.lower()
        elif isinstance(security_level, str):
            status = security_level.strip().lower()
            status_aliases = {
                "armed_away": "armed",
                "armed_night": "partial",
            }
            status = status_aliases.get(status, status)
            valid_statuses = {available_status.name.lower() for available_status in AvailableStatus}
            if status not in valid_statuses:
                raise ValueError(f"Unknown security level {security_level}")
        else:
            raise ValueError(f"Unknown security level type {type(security_level)}")

        payload = {"status": status}
        response = self.put(f"/v3/site/{site_id}/security", payload=payload)
        response.raise_for_status()
        return response.json()

    def stop_alarm(self, site_id: str) -> Dict:
        """Stop the current alarm.

        Args:
            site_id (str): Site ID.

        Returns:
            Dict[str, Any]: API response payload.
        """
        response = self.put(f"/v3/site/{site_id}/alarm/stop", payload={})
        response.raise_for_status()
        return response.json()

    def trigger_alarm(self, site_id: str, mode: str) -> Dict:
        """Trigger an alarm.

        Args:
            site_id (str): Site ID.
            mode (str): Mode (silent, alarm).

        Returns:
            Dict[str, Any]: API response payload.
        """
        if mode not in ["silent", "alarm"]:
            raise ValueError("Mode must be 'silent' or 'alarm'")
        payload = {"type": mode}
        response = self.post(f"/v3/site/{site_id}/panic", payload=payload)
        response.raise_for_status()
        return response.json()

    def action_device(
        self,
        site_id: str,
        device_id: str,
        action: str,
        video_backend: Optional[str] = None,
    ) -> Dict:
        """Trigger a device action.

        Args:
            site_id (str): Site ID.
            device_id (str): Device ID.
            action (str): Action name.
            video_backend (Optional[str]): Video backend to apply.

        Returns:
            Dict[str, Any]: API response payload.
        """
        if action not in ACTION_LIST:
            raise ValueError(f"Unknown action {action}")

        if video_backend:
            response = self.post(
                f"/v3/site/{site_id}/device/{device_id}/action",
                payload={"action": action, "video_backend": video_backend},
            )
        else:
            response = self.post(
                f"/v3/site/{site_id}/device/{device_id}/action",
                payload={"action": action},
            )
        response.raise_for_status()
        return response.json()

    def update_device(
        self,
        site_id: str,
        device_id: str,
        device_label: str,
        settings: Dict,
    ) -> Dict:
        """Update device settings.

        Args:
            site_id (str): Site ID.
            device_id (str): Device ID.
            device_label (str): Device label.
            settings (Dict[str, Any]): Settings payload from get_device.

        Returns:
            Dict[str, Any]: API response payload.
        """
        if settings is None or device_label is None:
            raise ValueError("Missing settings and/or device_label")

        # Clean Settings Dict
        settings.pop("object", None)

        payload = {"settings": settings, "label": device_label}
        response = self.put(f"/v3/site/{site_id}/device/{device_id}", payload=payload)
        response.raise_for_status()
        return response.json()

    def camera_snapshot(self, site_id: str, device_id: str) -> Optional[Response]:
        """Get a camera snapshot.

        Args:
            site_id (str): Site ID.
            device_id (str): Device ID.

        Returns:
            Optional[Response]: Snapshot response when available.
        """
        response = self.post(
            f"/video/site/{site_id}/device/{device_id}/snapshot",
            payload={"refresh": 10},
        )
        response.raise_for_status()
        if response.status_code == 200:
            return response
        return None

    def camera_refresh_snapshot(self, site_id: str, device_id: str) -> Dict[str, Any]:
        """Request a camera snapshot refresh.

        Args:
            site_id (str): Site ID.
            device_id (str): Device ID.

        Returns:
            Dict[str, Any]: API response payload.
        """
        response = self.post(
            f"/video/site/{site_id}/device/{device_id}/refresh-snapshot",
            payload={},
        )
        response.raise_for_status()
        return response.json()

    def get_devices(self, site_id: str, category: Optional[Category] = None) -> List[Device]:
        """List devices for a site.

        Args:
            site_id (str): Site ID.
            category (Optional[Category]): Filter by category.

        Returns:
            List[Device]: Devices returned by the API.
        """
        devices = []  # type: List[Device]
        response = self.get(f"/v3/site/{site_id}/device")
        try:
            content = response.json()
        except JSONDecodeError as exc:
            response.raise_for_status()
            LOGGER.error("Unable to decode devices response: {}".format(response.text))
            raise exc
        LOGGER.debug("Devices Capabilities: {}".format(content))
        for device_data in content.get("items"):
            device = Device(**device_data)
            if category is None:
                devices.append(device)
                continue
            label = device.device_definition.get("label") or ""
            if category.value.lower() in label.lower():
                devices.append(device)

        return devices

    def get_device(self, site_id: str, device_id: str) -> Device:
        """Get device details.

        Args:
            site_id (str): Site ID.
            device_id (str): Device ID.

        Returns:
            Device: Device returned by the API.
        """
        response = self.get(f"/v3/site/{site_id}/device/{device_id}")
        response.raise_for_status()
        return Device(**response.json())

    def get_users(self, site_id: str) -> List[User]:
        """List users for a site.

        Args:
            site_id (str): Site ID.

        Returns:
            List[User]: Users returned by the API.
        """
        response = self.get(f"/v3/site/{site_id}/user")
        LOGGER.debug("Users response status: {}".format(response.status_code))
        response.raise_for_status()
        return [User(**s) for s in response.json().get("items")]

    def get_user(self, site_id: str, user_id: str) -> Dict[str, Any]:
        """Get user details.

        Args:
            site_id (str): Site ID.
            user_id (str): User ID.

        Returns:
            Dict[str, Any]: API response payload.
        """
        response = self.get(f"/v3/site/{site_id}/user/{user_id}")
        LOGGER.debug("User response status: {}".format(response.status_code))
        response.raise_for_status()
        return response.json()

    def action_user(
        self,
        site_id: str,
        user_id: str,
        action: str,
    ) -> Dict:
        """Trigger a user action.

        Args:
            site_id (str): Site ID.
            user_id (str): User ID.
            action (str): Action name.

        Returns:
            Dict[str, Any]: API response payload.
        """
        if action not in ACTION_LIST:
            raise ValueError(f"Unknown action {action}")

        response = self.post(
            f"/v3/site/{site_id}/user/{user_id}/action",
            payload={"action": action},
        )
        response.raise_for_status()
        return response.json()

    def get_scenarios_core(
        self,
        site_id: str,
    ):
        """Get scenario core details.

        Args:
            site_id (str): Site ID.

        Returns:
            Dict[str, Any]: API response payload.
        """
        response = self.get(f"/v3/site/{site_id}/scenario-core")
        response.raise_for_status()
        return response.json()

    def get_scenarios(
        self,
        site_id: str,
    ):
        """Get scenarios.

        Args:
            site_id (str): Site ID.

        Returns:
            Dict[str, Any]: API response payload.
        """
        response = self.get(f"/v3/site/{site_id}/scenario")
        response.raise_for_status()
        return response.json()

    def test_siren(self, site_id: str, device_id: str, sound: str) -> Dict:
        """Test a siren.

        Args:
            site_id (str): Site ID.
            device_id (str): Device ID.
            sound (str): Sound (smokeExtended, siren1s, armed, disarmed, intrusion, ok).

        Returns:
            Dict[str, Any]: API response payload.
        """
        if sound not in SIREN_TEST_SOUNDS:
            raise ValueError("Sound value is not valid")
        response = self.post(f"/v3/site/{site_id}/device/{device_id}/sound/{sound}", payload={})
        response.raise_for_status()
        return response.json()

    def get_history(
        self,
        site_id: str,
    ):
        """Get site history.

        Args:
            site_id (str): Site ID.

        Returns:
            List[Dict[str, Any]]: History items.
        """
        # response = self.get(f"/v3/site/{site_id}/history?order=-1&limit=100")
        response = self.get(f"/v3/site/{site_id}/history")
        response.raise_for_status()
        return response.json().get("items")

    def get_device_events(
        self,
        site_id: str,
        device_id: str,
    ):
        """Get device events.

        Args:
            site_id (str): Site ID.
            device_id (str): Device ID.

        Returns:
            Dict[str, Any]: API response payload.
        """
        token = self.sso.get_token().get("access_token")
        if not token:
            LOGGER.error("Missing access token for device events")
            return {}
        response = self.get(
            f"/event/site/{site_id}/device/{device_id}/events?access_token={token}",
            base_url=VIDEO_URL,
        )
        LOGGER.debug("Device events response status: {}".format(response.status_code))
        response.raise_for_status()
        return response.json()

    def trigger_access(
        self,
        site_id: str,
        device_id: str,
        access: str,
    ) -> Dict:
        """Trigger a device access action.

        Args:
            site_id (str): Site ID.
            device_id (str): Device ID.
            access (str): Access action.

        Returns:
            Dict[str, Any]: API response payload.
        """
        if access not in ACCESS_LIST:
            raise ValueError(f"Unknown action {access}")

        response = self.post(
            f"/v3/site/{site_id}/device/{device_id}/access/trigger",
            payload={"type": access},
        )
        response.raise_for_status()
        return response.json()


def video_ca_bundle() -> str:
    """Build, once, a CA bundle made of certifi plus the root still used by video.myfox.io.

    The bundle is written to the temporary directory so requests can verify the video API
    without trusting the extra root for any other host.

    Returns:
        str: Path of the combined CA bundle, or certifi's bundle when the extra root is missing.
    """
    global _VIDEO_CA_BUNDLE  # pylint: disable=global-statement
    with _VIDEO_CA_BUNDLE_LOCK:
        if _VIDEO_CA_BUNDLE and os.path.isfile(_VIDEO_CA_BUNDLE):
            return _VIDEO_CA_BUNDLE
        try:
            with open(certifi.where(), "r", encoding="ascii") as certifi_file:
                bundle = certifi_file.read()
            with open(VIDEO_EXTRA_CA, "r", encoding="ascii") as extra_file:
                bundle = f"{bundle.rstrip()}\n{extra_file.read()}"
            with tempfile.NamedTemporaryFile(
                "w", encoding="ascii", prefix="somfy_video_ca_", suffix=".pem", delete=False
            ) as bundle_file:
                bundle_file.write(bundle)
        except OSError as e:
            LOGGER.warning(f"Unable to build the video CA bundle, using certifi: {e}")
            return certifi.where()
        _VIDEO_CA_BUNDLE = bundle_file.name
        return _VIDEO_CA_BUNDLE


def _redact_url(url: str) -> str:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    if "access_token" in query:
        query["access_token"] = ["****"]
    redacted_query = urlencode(query, doseq=True)
    return urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            redacted_query,
            parsed.fragment,
        )
    )
