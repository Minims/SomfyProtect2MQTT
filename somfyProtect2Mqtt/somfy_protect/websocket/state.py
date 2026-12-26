"""Preserve requested camera streams across WebSocket connections."""

import logging
import threading
import time
import uuid
from collections import deque

from somfy_protect.webrtc_handler import HLS_VIDEO_TIMEOUT, HLSCache

LOGGER = logging.getLogger(__name__)

ICE_FAILURE_WINDOW = 120
RECOVERY_COOLDOWN = 300
RECOVERY_WINDOW = 3600
RECOVERY_LIMIT = 2

Camera = tuple[str, str]


class WebsocketState:
    """Track stream commands and recovery across successive connections."""

    def __init__(self, mqtt_client):
        self.mqtt_client = mqtt_client
        self.lock = threading.RLock()
        self.instance = None
        self.intents: dict[Camera, str] = {}
        self.attempts: dict[Camera, int] = {}
        self.suspended: set[Camera] = set()
        self.ambiguous_rest: set[Camera] = set()
        self.hls_cache = HLSCache()
        self.rejected_access_token: str | None = None
        self.stopping = False
        self._ice_failures: dict[tuple[Camera, str], float] = {}
        self._fresh_video: dict[Camera, float] = {}
        self._pending_recovery: dict[Camera, float] = {}
        self._recoveries: deque[float] = deque()

    def attach(self, instance) -> bool:
        """Route commands to this connection until it closes."""
        with self.lock:
            if self.stopping:
                return False
            self.instance = instance
            self.mqtt_client.websocket_client = instance
            return True

    def detach(self, instance) -> None:
        """Remove a closing connection without disturbing its successor."""
        with self.lock:
            if self.instance is instance:
                self.instance = None
                self._fresh_video.clear()
                self._ice_failures.clear()
                for camera in tuple(self._pending_recovery):
                    self._clear_camera_recovery(camera)
            if getattr(self.mqtt_client, "websocket_client", None) is instance:
                self.mqtt_client.websocket_client = None

    def start_webrtc_stream(
        self, site_id: str, device_id: str, session_id: str | None = None, *, use_rest: bool = False
    ) -> str | None:
        """Record START or return None to skip a redundant REST action."""
        camera = (site_id, device_id)
        with self.lock:
            last_video = self._fresh_video.get(camera)
            if (
                use_rest
                and session_id is None
                and last_video is not None
                and time.monotonic() - last_video < HLS_VIDEO_TIMEOUT
            ):
                LOGGER.debug(f"Ignoring stream_start for active WebRTC camera {device_id}")
                return None
            request_id = session_id or uuid.uuid4().hex.upper()
            self.intents[camera] = request_id
            self._clear_camera_recovery(camera)
            allow_null = use_rest and camera not in self.ambiguous_rest
            if use_rest:
                # The REST action may reach the camera even if this socket never runs its callback.
                self.ambiguous_rest.add(camera)
            if self.instance is not None:
                self.instance._submit_webrtc(
                    self.instance._start_webrtc_stream, site_id, device_id, request_id, allow_null
                )
            return request_id

    def stop_webrtc_stream(self, site_id: str, device_id: str) -> None:
        """Remove a START before dispatching STOP to the connection."""
        camera = (site_id, device_id)
        with self.lock:
            self.intents.pop(camera, None)
            self._clear_camera_recovery(camera)
            if self.instance is not None:
                self.instance._submit_webrtc(self.instance._stop_webrtc_stream, site_id, device_id)
            self.hls_cache.withdraw(device_id)
            self.mqtt_client.publish_stream_state(*camera, False)

    def cancel_webrtc_request(self, site_id: str, device_id: str, request_id: str) -> None:
        """Remove a failed request if it is still the requested generation."""
        camera = (site_id, device_id)
        with self.lock:
            if self.intents.get(camera) != request_id:
                return
            self.intents.pop(camera)
            self._clear_camera_recovery(camera)
            self.hls_cache.withdraw(device_id)
            self.mqtt_client.publish_stream_state(*camera, False)
            if self.instance is not None:
                self.instance._submit_webrtc(self.instance._cancel_webrtc_request, site_id, device_id, request_id)

    def _clear_camera_recovery(self, camera: Camera) -> None:
        self.attempts.pop(camera, None)
        self.suspended.discard(camera)
        self._fresh_video.pop(camera, None)
        self._pending_recovery.pop(camera, None)

    def record_video(self, instance, camera: Camera) -> None:
        """Record the time of playable video published by the current connection."""
        with self.lock:
            if self.instance is instance and camera in self.intents and camera not in self.suspended:
                if camera not in self._fresh_video:
                    self.mqtt_client.publish_stream_state(*camera, True)
                self._fresh_video[camera] = time.monotonic()

    def clear_video(self, instance, camera: Camera) -> None:
        """Forget freshness as soon as the current camera session ends."""
        with self.lock:
            if self.instance is instance:
                self._fresh_video.pop(camera, None)

    def report_failure(self, instance, camera: Camera, session_id: str, reason: str) -> bool:
        """Request recovery when recent failures implicate the current connection."""
        with self.lock:
            if self.instance is not instance or camera not in self.intents:
                return False
            self._fresh_video.pop(camera, None)
            if reason not in ("ice_no_inbound", "announcement_timeout"):
                return False
            if camera in self.suspended:
                return True
            now = time.monotonic()
            self._ice_failures = {
                key: timestamp for key, timestamp in self._ice_failures.items() if now - timestamp <= ICE_FAILURE_WINDOW
            }
            if reason == "ice_no_inbound":
                self._ice_failures.setdefault((camera, session_id), now)
                recover = len(self._ice_failures) >= 2
            else:
                # The next attempt can fail before Somfy even announces a new ICE session.
                recover = any(failed_camera == camera for failed_camera, _ in self._ice_failures)
            LOGGER.debug(
                f"WebSocket recovery for {camera}: reason={reason} "
                f"recent_ice_failures={len(self._ice_failures)} threshold_met={recover}"
            )
            if not recover:
                return False
            self.suspended.add(camera)
            self.mqtt_client.publish_stream_state(*camera, False)
            self._pending_recovery[camera] = now + ICE_FAILURE_WINDOW
            return True

    def reserve_recovery(self, access_token: str | None = None):
        """Reserve one restart for the current connection if its streams allow it."""
        with self.lock:
            instance = self.instance
            if instance is None or self.stopping:
                return None
            if not self._pending_recovery:
                # Unsuspended requests include streams still negotiating or retrying.
                if (
                    access_token
                    and access_token != instance.token.get("access_token")
                    and self.intents.keys() <= self.suspended
                ):
                    self.detach(instance)
                    LOGGER.info("Reconnecting idle WebSocket after access token refresh")
                    return instance
                return None
            now = time.monotonic()
            eligible = []
            for camera, deadline in list(self._pending_recovery.items()):
                healthy = any(
                    other != camera and now - last_frame < HLS_VIDEO_TIMEOUT
                    for other, last_frame in self._fresh_video.items()
                )
                if healthy and now < deadline:
                    continue
                del self._pending_recovery[camera]
                if healthy:
                    LOGGER.warning(f"Camera {camera[1]} suspended while another camera is streaming")
                else:
                    eligible.append(camera)

            if not eligible:
                return None
            while self._recoveries and now - self._recoveries[0] >= RECOVERY_WINDOW:
                self._recoveries.popleft()
            if len(self._recoveries) >= RECOVERY_LIMIT or (
                self._recoveries and now - self._recoveries[-1] < RECOVERY_COOLDOWN
            ):
                LOGGER.warning("Camera stream recovery suspended due to WebSocket recovery rate limit")
                return None

            self._recoveries.append(now)
            for camera in eligible:
                self._clear_camera_recovery(camera)
            self.detach(instance)
            LOGGER.warning("Reconnecting WebSocket after ICE or subsequent signaling failures")
            return instance
