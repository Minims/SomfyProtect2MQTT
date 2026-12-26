"""Somfy Protect Websocket"""

import asyncio
import hashlib
import json
import logging
import queue
import re
import ssl
import threading
import time
import uuid
from concurrent.futures import CancelledError

import websocket
from business.mqtt import mqtt_publish, publish_snapshot_bytes
from constants import (
    SNAPSHOT_QUEUE_MAXSIZE,
    WEBSOCKET_IDLE_CLOSE_SECONDS,
    WEBSOCKET_PING_INTERVAL,
    WEBSOCKET_PING_TIMEOUT,
    WEBSOCKET_TIMEOUT,
)
from mqtt import MQTTClient
from oauthlib.oauth2 import MissingTokenError
from somfy_protect.api import SomfyProtectApi
from somfy_protect.sso import SomfyProtectSso, read_token_from_file
from somfy_protect.webrtc_handler import DEFAULT_HLS_HOST, DEFAULT_HLS_PORT, HLS_VIDEO_TIMEOUT, WebRTCHandler
from somfy_protect.websocket.handlers import alarm as alarm_handlers
from somfy_protect.websocket.handlers import device as device_handlers
from somfy_protect.websocket.handlers import video as video_handlers
from somfy_protect.websocket.state import WebsocketState
from websocket import WebSocketApp

WEBSOCKET_READY_TIMEOUT = 15
WEBSOCKET = "wss://websocket.myfox.io/events/websocket?token="
WEBSOCKET_SENSITIVE_KEYS = {
    "video.webrtc.offer",
    "video.webrtc.answer",
    "video.webrtc.candidate",
    "video.webrtc.turn.config",
    "video.webrtc.session",
    "video.webrtc.keep_alive",
    "video.webrtc.hang_up",
    "video.webrtc.start",
}

LOGGER = logging.getLogger(__name__)
# A session must last this long before its retry budget is reset
WEBRTC_STABLE_SECONDS = 45
WEBRTC_SIGNALING_TIMEOUT = 15
WEBRTC_KEEP_ALIVE_INTERVAL = 30
WEBRTC_RETRY_DELAYS = (1, 2, 5)


def _session_label(session_id):
    """Return a stable log identifier without exposing the signaling identifier."""
    if not isinstance(session_id, str) or not session_id:
        return "missing"
    return hashlib.sha256(session_id.encode()).hexdigest()[:12]


class SomfyProtectWebsocket:
    """Somfy Protect WebSocket Class"""

    def __init__(
        self,
        sso: SomfyProtectSso,
        config: dict,
        mqtt_client: MQTTClient,
        api: SomfyProtectApi,
        debug: bool = False,
        ws_state: WebsocketState | None = None,
    ):
        self.mqtt_client = mqtt_client
        self.mqtt_config = config.get("mqtt")
        self.streaming_config = config.get("streaming")
        self.hls_host = config.get("hls_host", DEFAULT_HLS_HOST)
        self.hls_port = config.get("hls_port", DEFAULT_HLS_PORT)
        self.webrtc_ip = config.get("webrtc_ip")
        self.api = api
        self.sso = sso
        self.ws_state = ws_state
        self.token = self._load_token()
        self._ready = False
        self._ready_timeout = None
        self._disconnect_requested = False
        self.last_message_at = time.time()
        self._owned_webrtc_sessions = set()
        self._requested_webrtc_sessions = {}
        self._webrtc_ambiguous_rest = ws_state.ambiguous_rest if ws_state is not None else set()
        self._webrtc_intents = {}
        self._webrtc_session_context = {}
        self._webrtc_current_sessions = {}
        self._webrtc_reconnect_tasks = {}
        self._webrtc_reconnect_attempts = ws_state.attempts if ws_state is not None else {}
        self._webrtc_signaling_timers = {}
        self._webrtc_keep_alive_timers = {}
        self._webrtc_close_tasks = set()
        self._webrtc_session_started = {}
        self._webrtc_video_sessions = {}
        self._close_lock = threading.Lock()
        self._closing = False
        self._io_queue = queue.Queue(maxsize=SNAPSHOT_QUEUE_MAXSIZE)
        self._io_worker_stop = threading.Event()
        self._io_worker = threading.Thread(target=self._io_worker_loop, daemon=True)

        # Initialize WebRTC handler
        self.webrtc_handler = WebRTCHandler(
            mqtt_client=mqtt_client,
            mqtt_config=self.mqtt_config,
            send_websocket_callback=self.send_websocket_message,
            streaming_config=self.streaming_config,
            hls_host=self.hls_host,
            hls_port=self.hls_port,
            webrtc_ip=self.webrtc_ip,
            on_video_received=self._mark_webrtc_video_received,
            hls_cache=ws_state.hls_cache if ws_state is not None else None,
            on_session_failed=self._on_session_failed,
        )

        # Create a dedicated event loop for async operations in a separate thread
        self.loop = asyncio.new_event_loop()

        self.loop_thread = threading.Thread(target=self._run_event_loop, daemon=True)
        if debug:
            LOGGER.debug("Opening websocket connection")
        websocket.setdefaulttimeout(WEBSOCKET_TIMEOUT)
        self._websocket = WebSocketApp(
            f"{WEBSOCKET}{self.token.get('access_token')}",
            on_open=self._on_open,
            on_message=self._on_message_wrapper,
            on_error=self._on_error,
            on_close=self._on_close,
            on_ping=self._on_ping,
            on_pong=self._on_pong,
        )
        self._io_worker.start()
        self.loop_thread.start()

    def _run_event_loop(self):
        """Run and drain the event loop in its owning thread."""
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        finally:
            pending = asyncio.all_tasks(self.loop)
            for task in pending:
                task.cancel()
            self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.run_until_complete(self.loop.shutdown_default_executor(timeout=2))
            self.loop.close()
            asyncio.set_event_loop(None)
            LOGGER.info("Event loop closed successfully")

    def _load_token(self) -> dict:
        if self.ws_state is not None and self.ws_state.rejected_access_token is not None:
            token = self.sso.refresh_rejected_token(self.ws_state.rejected_access_token)
            self.ws_state.rejected_access_token = None
        else:
            token = self.sso.get_token() or read_token_from_file(self.sso.token_cache_path)
        if token and token.get("access_token"):
            if self._is_token_expired(token):
                LOGGER.info("WebSocket token expired, refreshing")
                token = self.sso.refresh_rejected_token(token["access_token"])
            if token and token.get("access_token"):
                return token
        try:
            token = self.sso.request_token()
        except MissingTokenError as e:
            LOGGER.error("Unable to request access token: {}".format(e))
            raise
        if not token.get("access_token"):
            raise MissingTokenError(description="Missing WebSocket access token.")
        if self.sso.token_updater is not None:
            self.sso.token_updater(token)
        self.sso.set_token(token)
        return token

    @staticmethod
    def _is_token_expired(token: dict, leeway_seconds: int = 60) -> bool:
        expires_at = token.get("expires_at")
        if not expires_at:
            return False
        try:
            expires_at = float(expires_at)
        except TypeError, ValueError:
            return False
        return expires_at <= (time.time() + leeway_seconds)

    def _io_worker_loop(self) -> None:
        while not self._io_worker_stop.is_set():
            try:
                job = self._io_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if job is None:
                self._io_queue.task_done()
                break
            func, args, kwargs = job
            try:
                func(*args, **kwargs)
            except (OSError, RuntimeError, ValueError) as e:
                LOGGER.warning("IO task failed: {}".format(e))
            finally:
                self._io_queue.task_done()

    def _run_io_task(self, func, *args, **kwargs) -> None:
        try:
            self._io_queue.put_nowait((func, args, kwargs))
        except queue.Full:
            LOGGER.warning("IO task dropped: queue full")

    def _on_message_wrapper(self, _ws_app, message):
        """Wrapper to handle async on_message in sync context"""
        with self._close_lock:
            if self._closing:
                return
            coroutine = self.on_message(_ws_app, message)
            try:
                future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
            except (RuntimeError, ValueError) as e:
                coroutine.close()
                LOGGER.error("Error in message wrapper: {}".format(e))
                return
        future.add_done_callback(self._log_message_processing_error)

    @staticmethod
    def _log_message_processing_error(future):
        try:
            future.result()
        except CancelledError, asyncio.CancelledError:
            LOGGER.debug("Websocket work cancelled")
        except Exception as e:
            LOGGER.error(f"Error while processing websocket work: {type(e).__name__}")

    def run_forever(self):
        """Run Forever Loop"""
        LOGGER.info("Running Forever")
        if self._disconnect_requested or self._closing:
            return
        self._websocket.run_forever(
            ping_timeout=WEBSOCKET_PING_TIMEOUT,
            ping_interval=WEBSOCKET_PING_INTERVAL,
            reconnect=0,
            sslopt={"cert_reqs": ssl.CERT_NONE},
        )

    def close(self):
        """Close once, even when both the main and WebSocket threads exit."""
        with self._close_lock:
            if self._closing:
                return
            self._closing = True
        if self.ws_state is not None:
            self.ws_state.detach(self)
        LOGGER.info("WebSocket Close")

        self._io_worker_stop.set()
        try:
            self._io_queue.put_nowait(None)
        except queue.Full:
            pass

        # Close websocket connection
        self.request_reconnect()

        # Cleanup WebRTC resources
        if hasattr(self, "webrtc_handler") and self.webrtc_handler:
            try:
                # Schedule cleanup on the event loop
                if not self.loop.is_closed():
                    cleanup_future = asyncio.run_coroutine_threadsafe(self._cleanup_webrtc_resources(), self.loop)
                    cleanup_future.result(timeout=2)
            except (RuntimeError, ValueError) as e:
                LOGGER.error("Error cleaning up WebRTC handler: {}".format(e))
            except TimeoutError:
                LOGGER.warning("WebRTC cleanup timed out")

        # The owner thread drains cancelled tasks before closing the loop.
        if not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.loop.stop)
        self.loop_thread.join(timeout=5)
        if self.loop_thread.is_alive():
            LOGGER.warning("WebSocket event loop is still shutting down")
        self._io_worker.join(timeout=1)

    async def _cleanup_webrtc_resources(self):
        """Cancel recovery work before releasing WebRTC resources."""
        for timer in self._webrtc_signaling_timers.values():
            timer.cancel()
        self._webrtc_signaling_timers.clear()
        for timer in self._webrtc_keep_alive_timers.values():
            timer.cancel()
        self._webrtc_keep_alive_timers.clear()
        tasks = list(self._webrtc_reconnect_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, *self._webrtc_close_tasks, return_exceptions=True)
        self._webrtc_reconnect_tasks.clear()
        self._requested_webrtc_sessions.clear()
        self._owned_webrtc_sessions.clear()
        self._webrtc_current_sessions.clear()
        self._webrtc_session_context.clear()
        self._webrtc_session_started.clear()
        self._webrtc_video_sessions.clear()
        if self.ws_state is None:
            await self.webrtc_handler.cleanup()
        else:
            await self.webrtc_handler.cleanup(preserve_hls=True)

    def _mark_webrtc_video_received(self, session_id: str) -> None:
        """Record that a WebRTC session produced video."""
        context = self._current_webrtc_context(session_id)
        if context:
            now = time.monotonic()
            if session_id not in self._webrtc_video_sessions:
                LOGGER.debug(f"Playable WebRTC video session_ref={_session_label(session_id)}")
                self._schedule_webrtc_keep_alive(session_id)
            first_video = self._webrtc_video_sessions.setdefault(session_id, now)
            # ICE consent may expire before the usual 45-second session threshold.
            if now - first_video >= HLS_VIDEO_TIMEOUT and self._webrtc_reconnect_attempts.get(context):
                self._update_webrtc_attempts(context, 0)
            if self.ws_state is not None:
                self.ws_state.record_video(self, context)

    def _schedule_webrtc_keep_alive(self, session_id):
        self._webrtc_keep_alive_timers[session_id] = self.loop.call_later(
            WEBRTC_KEEP_ALIVE_INTERVAL, self._send_webrtc_keep_alive, session_id
        )

    def _send_webrtc_keep_alive(self, session_id):
        context = self._current_webrtc_context(session_id)
        if not self._ready or not context or not self._webrtc_intent_is_current(context):
            return
        sent = self.send_websocket_message(
            {"key": "video.webrtc.keep_alive", "session_id": session_id, "forward": True}
        )
        LOGGER.debug(f"WebRTC keep_alive session_ref={_session_label(session_id)} sent={sent}")
        self._schedule_webrtc_keep_alive(session_id)

    def _submit_webrtc(self, callback, *args):
        with self._close_lock:
            if not self._closing:
                self.loop.call_soon_threadsafe(callback, *args)

    def start_webrtc_stream(self, site_id: str, device_id: str, session_id: str | None = None, *, use_rest=False):
        """Register a WebRTC request before the corresponding signaling or REST action."""
        if self.ws_state is not None:
            return self.ws_state.start_webrtc_stream(site_id, device_id, session_id, use_rest=use_rest)
        request_id = session_id or uuid.uuid4().hex.upper()
        self._submit_webrtc(self._start_webrtc_stream, site_id, device_id, request_id, use_rest)
        return request_id

    def stop_webrtc_stream(self, site_id: str, device_id: str):
        """Stop a WebRTC stream, including requests and recovery in progress."""
        if self.ws_state is not None:
            self.ws_state.stop_webrtc_stream(site_id, device_id)
            return
        self._submit_webrtc(self._stop_webrtc_stream, site_id, device_id)

    def cancel_webrtc_request(self, site_id: str, device_id: str, request_id: str):
        """Roll back an unsuccessful REST action for the matching generation."""
        if self.ws_state is not None:
            self.ws_state.cancel_webrtc_request(site_id, device_id, request_id)
            return
        self._submit_webrtc(self._cancel_webrtc_request, site_id, device_id, request_id)

    def _start_webrtc_stream(self, site_id, device_id, request_id, allow_null=False):
        context = site_id, device_id
        if self._webrtc_intents.get(context) == request_id:
            return
        self._stop_webrtc_stream(site_id, device_id)
        self._webrtc_intents[context] = request_id
        if allow_null and self.ws_state is None:
            allow_null = context not in self._webrtc_ambiguous_rest
            self._webrtc_ambiguous_rest.add(context)
        self._begin_webrtc_request(context, request_id, allow_null=allow_null)

    def _stop_webrtc_stream(self, site_id, device_id):
        context = site_id, device_id
        self._webrtc_intents.pop(context, None)
        if self.ws_state is None:
            self._webrtc_reconnect_attempts.pop(context, None)
        self._requested_webrtc_sessions.pop(context, None)
        self._cancel_webrtc_signaling_timer(context)
        retry = self._webrtc_reconnect_tasks.pop(context, None)
        if retry is not None:
            retry.cancel()
        session_id = self._webrtc_current_sessions.get(context)
        if session_id:
            self._hang_up_webrtc_session(context, session_id)

    def _hang_up_webrtc_session(self, context, session_id):
        self._detach_webrtc_session(session_id)
        self._close_webrtc_peer(session_id)
        self.send_websocket_message(
            {
                "key": "video.webrtc.hang_up",
                "forward": True,
                "site_id": context[0],
                "device_id": context[1],
                "session_id": session_id,
            }
        )

    def _cancel_webrtc_request(self, site_id, device_id, request_id):
        if self._webrtc_intents.get((site_id, device_id)) == request_id:
            self._stop_webrtc_stream(site_id, device_id)

    def _webrtc_intent_is_current(self, context):
        generation = self._webrtc_intents.get(context)
        if generation is None or self._closing:
            return False
        state = self.ws_state
        if state is None:
            return True
        with state.lock:
            return (
                state.instance is self and state.intents.get(context) == generation and context not in state.suspended
            )

    def _replay_webrtc_intents(self):
        state = self.ws_state
        if state is not None:
            with state.lock:
                if state.instance is not self:
                    return
                intents = dict(state.intents)
            for context, generation in intents.items():
                if self._webrtc_intents.get(context) != generation:
                    self._stop_webrtc_stream(*context)
                    self._webrtc_intents[context] = generation
        for context in self._webrtc_intents:
            if (
                context not in self._webrtc_current_sessions
                and context not in self._requested_webrtc_sessions
                and context not in self._webrtc_reconnect_tasks
                and self._webrtc_reconnect_attempts.get(context, 0) < len(WEBRTC_RETRY_DELAYS)
            ):
                self._begin_webrtc_request(context, uuid.uuid4().hex.upper())

    def _begin_webrtc_request(self, context, request_id, *, allow_null=False):
        if not self._webrtc_intent_is_current(context) or (not self._ready and not allow_null):
            return
        self._requested_webrtc_sessions[context] = (request_id, allow_null)
        LOGGER.debug(f"Waiting for WebRTC announcement for {context}")
        if not allow_null:
            site_id, device_id = context
            if not self.send_websocket_message(
                {
                    "site_id": site_id,
                    "forward": True,
                    "device_id": device_id,
                    "key": "video.webrtc.start",
                    "session_id": request_id,
                }
            ):
                self._webrtc_signaling_failed(context, "start send failed")
                return
            LOGGER.info(f"Sent video.webrtc.start for device {device_id}, request {request_id}")
        self._expect_webrtc_signal(context, "announcement")

    def _expect_webrtc_signal(self, context, signal):
        self._cancel_webrtc_signaling_timer(context)
        self._webrtc_signaling_timers[context] = self.loop.call_later(
            WEBRTC_SIGNALING_TIMEOUT, self._webrtc_signaling_failed, context, f"{signal} timeout"
        )

    def _cancel_webrtc_signaling_timer(self, context):
        timer = self._webrtc_signaling_timers.pop(context, None)
        if timer is not None:
            timer.cancel()

    def _webrtc_signaling_failed(self, context, reason):
        if not self._webrtc_intent_is_current(context):
            return
        self._cancel_webrtc_signaling_timer(context)
        pending = self._requested_webrtc_sessions.pop(context, None)
        session_id = self._webrtc_current_sessions.get(context)
        if session_id:
            self._hang_up_webrtc_session(context, session_id)
        LOGGER.warning(f"WebRTC signaling failed for {context}: {reason}")
        if reason == "announcement timeout" and pending and not pending[1]:
            self._recover_webrtc_session(context, pending[0], "announcement_timeout")
        else:
            self._schedule_webrtc_reconnect(context)

    def _close_webrtc_peer(self, session_id):
        task = asyncio.create_task(self.webrtc_handler.close_session(session_id))
        self._webrtc_close_tasks.add(task)
        task.add_done_callback(self._webrtc_close_tasks.discard)
        task.add_done_callback(self._log_message_processing_error)

    def _on_ping(self, _ws_app, message):
        """Handle Ping Message"""
        LOGGER.debug("Ping Message: {}".format(message))

    def _on_pong(self, _ws_app, message):
        """Handle Pong Message"""
        LOGGER.debug("Pong Message: {}".format(message))
        idle_for = time.time() - self.last_message_at
        if idle_for > WEBSOCKET_IDLE_CLOSE_SECONDS:
            LOGGER.info("Closing websocket after {:.1f}s without messages".format(idle_for))
            self.request_reconnect()

    def request_reconnect(self) -> None:
        """End this socket connection so the supervisor can rebuild it."""
        with self._close_lock:
            if self._disconnect_requested:
                return
            self._disconnect_requested = True
            self._ready = False
            if self._ready_timeout is not None:
                self._ready_timeout.cancel()
                self._ready_timeout = None
        self._websocket.close(timeout=0)

    async def on_message(self, _ws_app, message):
        """Handle New message received on WebSocket"""
        if _ws_app is not self._websocket or self._closing or self._disconnect_requested:
            return
        self.last_message_at = time.time()

        try:
            message_json = json.loads(message)
        except json.JSONDecodeError:
            LOGGER.warning("Received non-JSON websocket message")
            return
        if not isinstance(message_json, dict):
            LOGGER.warning("Unexpected websocket payload type")
            return

        message_key = message_json.get("key")
        if (message_key or message_json.get("type")) == "websocket.connection.ready":
            with self._close_lock:
                if self._ready or self._ready_timeout is None or self._disconnect_requested:
                    return
                self._ready_timeout.cancel()
                self._ready_timeout = None
                self._ready = True
            LOGGER.info("WebSocket connection is READY")
            self._replay_webrtc_intents()
            return

        if (message_key or message_json.get("type")) == "websocket.error.token":
            self._reject_access_token()
            self.request_reconnect()
            return

        message_id = message_json.get("message_id")
        if not message_id:
            LOGGER.warning("Websocket message missing message_id")
            return
        callbacks = {
            "security.level.change": self._security_level_change,
            "alarm.trespass": self._alarm_trespass,
            "alarm.panic": self._alarm_panic,
            "alarm.domestic.fire": self._alarm_domestic_fire,
            "alarm.domestic.fire.end": self._alarm_domestic_fire_end,
            "alarm.end": self._alarm_end,
            "presence_out": self._update_keyfob_presence,
            "presence_in": self._update_keyfob_presence,
            "device.status": self._device_status,
            "video.stream.ready": self._video_stream_ready,
            "device.ring_door_bell": self._device_ring_door_bell,
            "device.missed_call": self._device_missed_call,
            "video.webrtc.offer": self._video_webrtc_offer,
            "video.webrtc.start": self._video_webrtc_start,
            "video.webrtc.session": self._video_webrtc_session,
            "video.webrtc.answer": self._video_webrtc_answer,
            "video.webrtc.candidate": self._video_webrtc_candidate,
            "video.webrtc.turn.config": self._video_webrtc_turn_config,
            "video.webrtc.keep_alive": self._video_webrtc_keep_alive,
            "video.webrtc.hang_up": self._video_webrtc_hang_up,
            "device.gate_triggered_from_mobile": self._device_gate_triggered_from_mobile,
            "device.gate_triggered_from_monitor": self._device_gate_triggered_from_monitor,
            "answered_call_from_monitor": self._device_answered_call_from_monitor,
            "answered_call_from_mobile": self._device_answered_call_from_mobile,
            "device.doorlock_triggered": self._device_doorlock_triggered,
        }

        ack = {
            "ack": True,
            "message_id": message_id,
            "client": "Android",
        }
        self.send_websocket_message(ack)
        self._default_message(message_json)
        if not message_key:
            LOGGER.debug("Websocket message missing key")
            return
        if message_key in callbacks:
            callback = callbacks[message_key]
            if asyncio.iscoroutinefunction(callback):
                await callback(message_json)
            else:
                callback(message_json)
        else:
            LOGGER.debug(f"No handler for WebSocket message key {message_key}")

    def _reject_access_token(self):
        LOGGER.warning("WebSocket rejected the handshake token")
        if self.ws_state is not None:
            self.ws_state.rejected_access_token = self.token["access_token"]

    def _on_error(self, _ws_app, error):
        """Handle Websocket Errors"""
        if isinstance(error, websocket.WebSocketBadStatusException) and error.status_code in (401, 403):
            self._reject_access_token()
        else:
            LOGGER.error(f"WebSocket connection error ({type(error).__name__})")

    def _on_open(self, _ws_app):
        """Start the READY deadline when the socket opens."""
        with self._close_lock:
            if _ws_app is not self._websocket:
                return
            disconnected = self._closing or self._disconnect_requested
            if not disconnected:
                self.last_message_at = time.time()
                self._ready_timeout = threading.Timer(WEBSOCKET_READY_TIMEOUT, self._close_unready_socket)
                self._ready_timeout.daemon = True
                self._ready_timeout.start()
        if disconnected:
            self._websocket.close(timeout=0)
        else:
            LOGGER.info("Opened connection")

    def _close_unready_socket(self):
        with self._close_lock:
            if self._ready or self._closing or self._disconnect_requested:
                return
            self._disconnect_requested = True
            self._ready_timeout = None
        LOGGER.warning(f"WebSocket did not become READY within {WEBSOCKET_READY_TIMEOUT}s")
        self._websocket.close(timeout=0)

    def _on_close(self, _ws_app, close_status_code, _close_msg):
        """Detach this connection once its socket closes."""
        if _ws_app is not self._websocket:
            return
        with self._close_lock:
            self._ready = False
            self._disconnect_requested = True
            if self._ready_timeout is not None:
                self._ready_timeout.cancel()
                self._ready_timeout = None
        if self.ws_state is not None:
            self.ws_state.detach(self)
        LOGGER.info(f"WebSocket closed, status {close_status_code}")

    def _device_gate_triggered_from_monitor(self, message):
        """Gate Open from Monitor"""
        LOGGER.info("Gate Open from Monitor: {}".format(message))

    def _device_answered_call_from_mobile(self, message):
        """Answer Call from Mobile"""
        LOGGER.info("Answer Call from Mobile: {}".format(message))

    def _device_answered_call_from_monitor(self, message):
        """Answer Call from Monitor"""
        LOGGER.info("Answer Call from Monitor: {}".format(message))

    def _device_gate_triggered_from_mobile(self, message):
        """Gate Open from Mobile"""
        LOGGER.info("Gate Open from Mobile: {}".format(message))

    def _current_webrtc_context(self, session_id):
        if not isinstance(session_id, str):
            return None
        context = self._webrtc_session_context.get(session_id)
        if context and self._webrtc_current_sessions.get(context) == session_id:
            return context
        return None

    def _detach_webrtc_session(self, session_id):
        if not isinstance(session_id, str):
            return None
        context = self._current_webrtc_context(session_id)
        self._owned_webrtc_sessions.discard(session_id)
        timer = self._webrtc_keep_alive_timers.pop(session_id, None)
        if timer is not None:
            timer.cancel()
        self._webrtc_session_context.pop(session_id, None)
        had_video = self._webrtc_video_sessions.pop(session_id, None) is not None
        started = self._webrtc_session_started.pop(session_id, None)
        if context:
            self._webrtc_current_sessions.pop(context, None)
            self._cancel_webrtc_signaling_timer(context)
            if had_video and started is not None and time.monotonic() - started >= WEBRTC_STABLE_SECONDS:
                self._update_webrtc_attempts(context, 0)
            if self.ws_state is not None:
                self.ws_state.clear_video(self, context)
        return context

    async def _video_webrtc_hang_up(self, message):
        """End a stream and retry only if it was the current session."""
        session_id = message.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            LOGGER.debug("Ignoring WebRTC hang_up reason=missing_or_invalid_session")
            return
        if self._current_webrtc_context(session_id) is None:
            current = self._webrtc_current_sessions.get((message.get("site_id"), message.get("device_id")))
            LOGGER.debug(
                f"Ignoring WebRTC hang_up reason=session_not_current "
                f"session_ref={_session_label(session_id)} current_ref={_session_label(current)}"
            )
            return
        LOGGER.debug(f"Processing WebRTC hang_up session_ref={_session_label(session_id)}")
        started = self._webrtc_session_started.get(session_id)
        context = self._detach_webrtc_session(session_id)
        if context:
            duration = f"{time.monotonic() - started:.1f}s" if started is not None else "unknown"
            cause = message.get("cause")
            if not isinstance(cause, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", cause):
                cause = "unknown"
            LOGGER.info(
                f"Received video.webrtc.hang_up session_ref={_session_label(session_id)} "
                f"duration={duration} cause={cause}"
            )
            generation = self._webrtc_intents.get(context)
            reason = await self.webrtc_handler.ice_failure_reason(session_id) if self.ws_state is not None else None
            try:
                await self.webrtc_handler.close_session(session_id)
            finally:
                if self._webrtc_intents.get(context) == generation:
                    self._recover_webrtc_session(context, session_id, reason)

    def _on_session_failed(self, session_id: str, reason: str) -> None:
        LOGGER.debug(f"Local WebRTC failure session_ref={_session_label(session_id)} reason={reason}")
        context = self._detach_webrtc_session(session_id)
        if context:
            self._recover_webrtc_session(context, session_id, reason)

    def _recover_webrtc_session(self, context, session_id, reason):
        state = self.ws_state
        if state is not None:
            with state.lock:
                if not self._webrtc_intent_is_current(context):
                    return
                LOGGER.debug(f"WebRTC recovery classification for {context}, session/request {session_id}: {reason}")
                if reason and state.report_failure(self, context, session_id, reason):
                    return
        self._schedule_webrtc_reconnect(context)

    def _update_webrtc_attempts(self, context, attempts):
        state = self.ws_state
        if state is None:
            self._webrtc_reconnect_attempts[context] = attempts
            return
        with state.lock:
            if self._webrtc_intent_is_current(context):
                self._webrtc_reconnect_attempts[context] = attempts

    def _schedule_webrtc_reconnect(self, context):
        if not self._ready or not self._webrtc_intent_is_current(context):
            return
        if context in self._webrtc_reconnect_tasks or context in self._webrtc_current_sessions:
            return
        attempt = self._webrtc_reconnect_attempts.get(context, 0)
        if attempt >= len(WEBRTC_RETRY_DELAYS):
            if self.ws_state is not None:
                with self.ws_state.lock:
                    if self._webrtc_intent_is_current(context):
                        self.ws_state.suspended.add(context)
                        self.ws_state.mqtt_client.publish_stream_state(*context, False)
            LOGGER.warning(f"WebRTC retry budget exhausted for {context}")
            return
        task = asyncio.create_task(self._reconnect_webrtc_stream(context, attempt))
        self._webrtc_reconnect_tasks[context] = task
        task.add_done_callback(self._log_message_processing_error)

    async def _reconnect_webrtc_stream(self, context, attempt):
        try:
            await asyncio.sleep(WEBRTC_RETRY_DELAYS[attempt])
        finally:
            if self._webrtc_reconnect_tasks.get(context) is asyncio.current_task():
                self._webrtc_reconnect_tasks.pop(context)
        if (
            not self._ready
            or not self._webrtc_intent_is_current(context)
            or context in self._webrtc_current_sessions
            or context in self._requested_webrtc_sessions
        ):
            return
        self._update_webrtc_attempts(context, attempt + 1)
        self._begin_webrtc_request(context, uuid.uuid4().hex.upper())

    def _video_webrtc_keep_alive(self, message):
        """WEBRTC KeepAlive"""
        site_id = message.get("site_id")
        device_id = message.get("device_id")
        session_id = message.get("session_id")
        if self._current_webrtc_context(session_id) != (site_id, device_id):
            return
        if not site_id or not device_id or not session_id:
            LOGGER.warning("Missing keepalive identifiers")
            return
        keepalive = {
            "site_id": site_id,
            "device_id": device_id,
            "session_id": session_id,
            "forward": True,
            "key": "video.webrtc.keep_alive",
        }
        sent = self.send_websocket_message(keepalive)
        LOGGER.debug(f"Received video.webrtc.keep_alive session_ref={_session_label(session_id)} reply_sent={sent}")

    def _video_webrtc_session(self, message):
        """Match a session announcement to the current camera request."""
        session_id = message.get("session_id")
        request_id = message.get("request_session_id")
        context = message.get("site_id"), message.get("device_id")
        if not isinstance(session_id, str) or not session_id or "request_session_id" not in message:
            return
        if not all(isinstance(value, str) and value for value in context):
            return
        pending = self._requested_webrtc_sessions.get(context)
        if (
            not self._webrtc_intent_is_current(context)
            or not pending
            or (request_id != pending[0] and not (request_id is None and pending[1]))
        ):
            return
        if session_id in self._owned_webrtc_sessions:
            return
        self._requested_webrtc_sessions.pop(context)
        if pending[1] and request_id is None:
            if self.ws_state is None:
                self._webrtc_ambiguous_rest.discard(context)
            else:
                with self.ws_state.lock:
                    if self._webrtc_intent_is_current(context):
                        self._webrtc_ambiguous_rest.discard(context)
        previous_session = self._webrtc_current_sessions.get(context)
        if previous_session:
            self._detach_webrtc_session(previous_session)
            self._close_webrtc_peer(previous_session)
        self._owned_webrtc_sessions.add(session_id)
        self._webrtc_session_context[session_id] = context
        self._webrtc_current_sessions[context] = session_id
        self._webrtc_session_started[session_id] = time.monotonic()
        LOGGER.debug(f"Accepted WebRTC announcement session_ref={_session_label(session_id)}")
        self.webrtc_handler.prepare_session(session_id)
        self._expect_webrtc_signal(context, "offer")

    async def _video_webrtc_offer(self, message):
        """Negotiate only a currently owned session."""
        session_id = message.get("session_id")
        if not isinstance(session_id, str):
            return
        context = self._current_webrtc_context(session_id)
        if context != (message.get("site_id"), message.get("device_id")) or not self._webrtc_intent_is_current(context):
            LOGGER.debug("Ignoring WebRTC offer for an unowned or inactive session")
            return
        self._cancel_webrtc_signaling_timer(context)
        await self.webrtc_handler.handle_offer(
            message,
            is_current=lambda: self._current_webrtc_context(session_id) == context
            and self._webrtc_intent_is_current(context),
        )

    def _video_webrtc_start(self, message):
        """WEBRTC Start - Initiates WebRTC session"""
        LOGGER.info("WEBRTC Start: {}".format(message))
        # When we receive this from server, it means session is starting
        # We should have already sent our start request

    def _video_webrtc_answer(self, message):
        """WEBRTC Answer"""
        LOGGER.info("WEBRTC Answer for session {}".format(message.get("session_id")))

    def _video_webrtc_turn_config(self, message):
        """WEBRTC Turn Config - Store TURN server configuration"""
        LOGGER.info("WEBRTC Turn Config for session {}".format(message.get("session_id")))
        session_id = message.get("session_id")
        turn_data = message.get("turn")
        self.webrtc_handler.store_turn_config(session_id, turn_data)

    async def _video_webrtc_candidate(self, message):
        """WEBRTC Candidate - Add remote ICE candidate from camera"""
        session_id = message.get("session_id")
        if self._current_webrtc_context(session_id) is None:
            return
        candidate_data = message.get("candidate")
        await self.webrtc_handler.add_remote_candidate(session_id, candidate_data)

    def _device_ring_door_bell(self, message):
        """Someone is ringing at the door."""
        device_handlers.device_ring_door_bell(self, message)

    def _publish_false_after_delay(self, topic: str, key: str, delay_seconds: int = 3) -> None:
        """Publish a false payload after a delay without blocking websocket handling."""
        time.sleep(delay_seconds)
        mqtt_publish(
            mqtt_client=self.mqtt_client,
            topic=topic,
            payload={key: "False"},
            retain=True,
        )

    def _device_missed_call(self, message):
        """Call missed."""
        device_handlers.device_missed_call(self, message)

    def _publish_snapshot_bytes(self, site_id: str, device_id: str, byte_arr: bytearray) -> None:
        payload = {
            "mqtt_client": self.mqtt_client,
            "mqtt_config": self.mqtt_config,
            "site_id": site_id,
            "device_id": device_id,
            "byte_arr": byte_arr,
        }
        publish_snapshot_bytes(**payload)

    def _video_stream_ready(self, message):
        """Handle video stream ready events.

        Args:
            message (dict): Websocket event payload.
        """
        # {
        #    "profiles":[
        #       "owner"
        #    ],
        #    "site_id":"XXX",
        #    "key":"video.stream.ready",
        #    "stream_url":"URL",
        #    "device_id":"XXX",
        #    "type":"event",
        #    "message_id":"XXX"
        # }
        video_handlers.video_stream_ready(self, message)

    def _stream_video_to_mqtt(self, site_id: str, device_id: str, stream_url: str) -> None:
        """Stream camera frames and publish snapshots to MQTT."""
        video_handlers.stream_video_to_mqtt(self, site_id, device_id, stream_url)

    def _device_doorlock_triggered(self, message):
        """Update Door Lock Triggered"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin"
        # ],
        # "site_id":"XXX",
        # "type":"event",
        # "key":"device.doorlock_triggered",
        # "device_id":"XXX",
        # "door_lock_gateway_id":"XXX",
        # "door_lock_status":"unknown",
        # "message_id":"XXX"
        # }
        device_handlers.device_doorlock_triggered(self, message)

    def _update_keyfob_presence(self, message):
        """Update Key Fob Presence"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin"
        # ],
        # "site_id":"XXX",
        # "type":"event",
        # "key":"presence_in",
        # "user_id":"XXX",
        # "device_id":"XXX",
        # "device_type":"fob",
        # "message_id":"XXX"
        # },
        # {
        # "profiles":[
        #     "owner",
        #     "admin"
        # ],
        # "site_id":"XXX",
        # "type":"event",
        # "key":"presence_out",
        # "user_id":"XXX",
        # "device_id":"XXX",
        # "device_type":"fob",
        # "message_id":"XXX"
        # }
        device_handlers.update_keyfob_presence(self, message)

    def _security_level_change(self, message):
        """Update Alarm Status"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin",
        #     "guest",
        #     "kid"
        # ],
        # "site_id":"XXX",
        # "type":"config",
        # "key":"security.level.change",
        # "security_level":"armed",
        # "message_id":"XXX"
        # }
        alarm_handlers.security_level_change(self, message)

    def _alarm_trespass(self, message):
        """Alarm Triggered !!"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin",
        #     "custom",
        #     "family",
        #     "neighbor"
        # ],
        # "site_id":"XXX",
        # "type":"alarm",
        # "key":"alarm.trespass",
        # "device_id":"XXX",
        # "device_type":"pir",
        # "start_at":"2022-03-14T17:17:12.000000Z",
        # "start_siren_at":"2022-03-14T17:17:42.000000Z",
        # "end_at":"2022-03-14T17:20:42.000000Z",
        # "end_siren_at":"2022-03-14T17:20:42.000000Z",
        # "manual_alarm":false,
        # "message_id":"XXX"
        # }
        alarm_handlers.alarm_trespass(self, message)

    def _alarm_panic(self, message):
        """Report Alarm Panic"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin",
        #     "custom",
        #     "family",
        #     "neighbor"
        # ],
        # "site_id":"XXX",
        # "type":"alarm",
        # "key":"alarm.panic",
        # "device_id":null,
        # "device_type":null,
        # "start_at":"2022-03-14T17:21:07.000000Z",
        # "start_siren_at":"2022-03-14T17:21:07.000000Z",
        # "end_at":"2022-03-14T17:24:07.000000Z",
        # "end_siren_at":"2022-03-14T17:24:07.000000Z",
        # "manual_alarm":false,
        # "message_id":"XXX"
        # }
        alarm_handlers.alarm_panic(self, message)

    def _alarm_domestic_fire(self, message):
        """Report Alarm Fire"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin",
        #     "custom",
        #     "family",
        #     "neighbor"
        # ],
        # "site_id":"XXX",
        # "type":"alarm",
        # "key":"alarm.domestic.fire",
        # "alarm_id":"XXX",
        # "alarm_type":"fire",
        # "devices":[
        #     "XXX"
        # ],
        # "start_at":"2025-01-31T13:19:33.000000Z",
        # "end_at":"None",
        # "message_id":"XXX"
        # }

        alarm_handlers.alarm_domestic_fire(self, message)

    def _alarm_domestic_fire_end(self, message):
        """Report Alarm Fire End"""
        alarm_handlers.alarm_domestic_fire_end(self, message)

    def _alarm_end(self, message):
        """Report Alarm Stop"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin",
        #     "custom",
        #     "family",
        #     "neighbor"
        # ],
        # "site_id":"XXX",
        # "type":"alarm",
        # "key":"alarm.end",
        # "device_id":null,
        # "device_type":null,
        # "end_at":"2022-03-14T17:19:22.000000Z",
        # "end_siren_at":null,
        # "stopped_by_user_id":"XXX",
        # "message_id":"XXX"
        # }
        alarm_handlers.alarm_end(self, message)

    def _device_status(self, message):
        """Update Device Status"""
        # {
        # "profiles":[
        #     "admin",
        #     "owner",
        #     "installer_write"
        # ],
        # "site_id":"XXX",
        # "type":"testing",
        # "key":"device.status",
        # "device_id":"XXX",
        # "device_lost":false,
        # "rlink_quality":-73,
        # "rlink_quality_percent":75,
        # "battery_level":100,
        # "recalibration_required":false,
        # "cover_present":true,
        # "last_status_at":"2022-03-16T16:06:56.000000Z",
        # "diagnosis":{
        #     "is_everything_ok":true,
        #     "problems":[
        #     ]
        # },
        # "message_id":"XXX"
        # }
        device_handlers.device_status(self, message)

    def site_device_testing_status(self, message):
        """Site Device Testing Status"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin"
        # ],
        # "site_id":"XXX",
        # "type":"testing",
        # "key":"site.device.testing.status",
        # "diagnosis":{
        #     "main_status":"ok",
        #     "main_message":"diagnosis.ok",
        #     "main_message_vars":{

        #     },
        #     "device_diagnosis_available":true,
        #     "device_diagnosis_expired":false,
        #     "items":[

        #     ]
        # },
        # "message_id":"XXX"
        # }

    def _default_message(self, message):
        """Default Message"""
        LOGGER.info("Received event {} for device {}".format(message.get("key"), message.get("device_id")))
        mqtt_config = self.mqtt_config or {}
        topic_suffix = message.get("key")
        if not topic_suffix:
            LOGGER.debug("Skipping default publish: message has no key")
            return
        if topic_suffix in WEBSOCKET_SENSITIVE_KEYS:
            LOGGER.debug("Skipping default publish for sensitive websocket key {}".format(topic_suffix))
            return
        site_id = message.get("site_id")
        device_id = message.get("device_id")
        if not site_id:
            topic = f"{mqtt_config.get('topic_prefix', 'somfyProtect2mqtt')}/{topic_suffix}"
        elif not device_id:
            topic = f"{mqtt_config.get('topic_prefix', 'somfyProtect2mqtt')}/{site_id}/{topic_suffix}"
        else:
            topic = f"{mqtt_config.get('topic_prefix', 'somfyProtect2mqtt')}/{site_id}/{device_id}/{topic_suffix}"
        mqtt_publish(
            mqtt_client=self.mqtt_client,
            topic=topic,
            payload=message,
            retain=True,
        )

    def remote_unassigned(self, message):
        """Remote Unassigned"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin"
        # ],
        # "site_id":"XXX",
        # "type":"config",
        # "key":"remote_unassigned",
        # "user_id":"XXX",
        # "device_id":"XXX",
        # "message_id":"XXX"
        # }

    def _device_firmware_update_fail(self, message):
        """Device Firmware Update Fail"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin"
        # ],
        # "site_id":"XXX",
        # "type":"config",
        # "key":"device.firmware.update.fail",
        # "device_id":"XXX",
        # "reason":100,
        # "message_id":"XXX"
        # }

    def site_privacy(self, message):
        """Site Privacy"""
        # {
        # "profiles":[
        #     "admin",
        #     "owner",
        #     "installer_write"
        # ],
        # "site_id":"XXX",
        # "type":"event",
        # "key":"site.privacy",
        # "active":true,
        # "message_id":"XXX"
        # }

    def camerastatus_shutter(self, message):
        """Camera Status Shutter Close"""
        # {
        # "profiles":[
        #     "admin",
        #     "owner",
        #     "installer_write"
        # ],
        # "site_id":"XXX",
        # "type":"config",
        # "key":"camerastatus.shutter.close",
        # "device_id":"XXX",
        # "message_id":"XXX"
        # }
        # {
        # "profiles":[
        #     "admin",
        #     "owner",
        #     "installer_write"
        # ],
        # "site_id":"XXX",
        # "type":"config",
        # "key":"camerastatus.shutter.open",
        # "device_id":"XXX",
        # "message_id":"XXX"
        # }

    def snapshot_ready(self, message):
        """Snapshot Ready"""
        # {
        # "profiles":[
        #     "owner"
        # ],
        # "site_id":"XXX",
        # "key":"snapshotready",
        # "snapshot_id":"XXX",
        # "device_id":"XXX",
        # "snapshot_url":"https:\/\/video-cdn.myfox.io\/camera_snapshot\/XXX\/XXX.XXX-s"
        #                 "?Expires=1647629662&Signature=XXX-XXX~XXX~XXX~XXX~XXX-XXX~XXX~XXX"
        #                 "&Key-Pair-Id=XXX",
        # "message_id":"XXX",
        # "type":"event"
        # }

    def box_update_progress(self, message):
        """Box Update Progress"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin"
        # ],
        # "site_id":"XXX",
        # "type":"config",
        # "key":"box.update.progress",
        # "box_id":"XXX",
        # "progress":100,
        # "remaining":0,
        # "total":0,
        # "update":"no update",
        # "message_id":"XXX"
        # }

    def _device_offline(self, message):
        """Device Offline"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin"
        # ],
        # "site_id":"XXX",
        # "type":"event",
        # "key":"device.offline",
        # "device_id":"XXX",
        # "message_id":"XXX"
        # }

    def _device_update_connect(self, message):
        """Device Update Connect"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin"
        # ],
        # "site_id":"XXX",
        # "type":"config",
        # "key":"device.update.connect",
        # "device_type":"mss_plug",
        # "device_mac":"XXX",
        # "message_id":"XXX"
        # }

    def diagnosis_connection_online_camera(self, message):
        """Diagnosis Connection Online Camera"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin"
        # ],
        # "site_id":"XXX",
        # "type":"event",
        # "key":"diagnosis.connection.online.camera",
        # "device_id":"XXX",
        # "message_id":"XXX"
        # }

    def diagnosis_connection_offline_camera(self, message):
        """Diagnosis Connection Offline Camera"""
        # {
        # "profiles":[
        #     "owner",
        #     "admin"
        # ],
        # "site_id":"XXX",
        # "type":"event",
        # "key":"diagnosis.connection.offline.camera",
        # "device_id":"XXX",
        # "message_id":"XX"
        # }

    def send_websocket_message(self, message: dict) -> bool:
        """Send a WebSocket message and report whether it was transmitted."""
        key = message.get("key", "ack")
        try:
            if self._websocket and self._websocket.sock and self._websocket.sock.connected:
                self._websocket.send(json.dumps(message))
                LOGGER.debug(f"Sent WebSocket message: {key}")
                return True
        except (websocket.WebSocketException, OSError, RuntimeError, TypeError, ValueError) as e:
            LOGGER.warning(f"WebSocket send failed for {key}: {type(e).__name__}")
            return False
        LOGGER.warning(f"WebSocket is not connected. Unable to send message: {key}")
        return False
