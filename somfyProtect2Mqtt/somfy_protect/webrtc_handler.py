"""WebRTC Handler for Somfy Protect Cameras"""

import asyncio
import hashlib
import ipaddress
import json
import logging
import shutil
import tempfile
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

import aioice.ice

# Suppress ffmpeg/libav warnings at C library level
import av
import ifaddr
from aiortc import AudioStreamTrack, RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError
from aiortc.sdp import SessionDescription, candidate_from_sdp
from business.mqtt import publish_snapshot_bytes
from PIL import ImageDraw, ImageFont
from pylibsrtp import Error as SrtpError
from somfy_protect.ice_consent import configure_consent

# Set PyAV logging level to ERROR to suppress FFmpeg warnings
av.logging.set_level(av.logging.ERROR)

# Also suppress Python-level warnings for aiortc
logging.getLogger("libav.h264").setLevel(logging.CRITICAL)
logging.getLogger("libav.swscaler").setLevel(logging.CRITICAL)
logging.getLogger("aiortc.codecs.h264").setLevel(logging.ERROR)

# How long the HLS muxer waits for its first video frame. The tracks are handed over
# before the ICE negotiation completes, and no frame can arrive until it does, so this
# has to outlast that negotiation rather than the frame interval.
HLS_TRACK_WAIT_SECONDS = 30

# How long to wait for an inbound video SSRC before giving up on sending the initial PLI.
PLI_WAIT_SECONDS = 5.0
PLI_POLL_INTERVAL = 0.2

# Where the HLS server listens. The defaults keep it reachable from another container,
# as the Home Assistant add-on needs; an installation whose reader is on the same host
# can narrow the address, and one whose port is already taken can move it.
DEFAULT_HLS_HOST = "0.0.0.0"
DEFAULT_HLS_PORT = 8090

# The shape of `expires_at` in a video.webrtc.turn.config message.
TURN_EXPIRY_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


_original_get_host_addresses = aioice.ice.get_host_addresses
_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # Tailscale & co


def _filtered_get_host_addresses(use_ipv4: bool, use_ipv6: bool) -> list[str]:
    for handler in getattr(WebRTCHandler, "_instances", set()):
        if getattr(handler, "webrtc_ip", None):
            return [handler.webrtc_ip]

    addresses = []
    try:
        for adapter in ifaddr.get_adapters():
            name = adapter.name.lower()
            if any(
                v in name
                for v in (
                    "docker",
                    "hassio",
                    "veth",
                    "br-",
                    "tailscale",
                    "tun",
                    "tap",
                    "virbr",
                    "kube",
                    "wg",
                    "utun",
                    "virtual",
                    "bridge",
                )
            ):
                continue
            for ip in adapter.ips:
                # Same rules as aioice: honour flags, drop loopback and scoped (link-local) IPv6
                if isinstance(ip.ip, str):
                    if use_ipv4 and ip.ip != "127.0.0.1" and ipaddress.ip_address(ip.ip) not in _CGNAT:
                        addresses.append(ip.ip)
                elif use_ipv6 and ip.ip[0] != "::1" and ip.ip[2] == 0:
                    addresses.append(ip.ip[0])
    except Exception as e:
        logger_obj = logging.getLogger(__name__)
        logger_obj.debug("Error filtering host addresses, falling back to original: {}".format(e))

    if addresses:
        return addresses
    return _original_get_host_addresses(use_ipv4, use_ipv6)


if getattr(aioice.ice.get_host_addresses, "__name__", "") != "_filtered_get_host_addresses":
    aioice.ice.get_host_addresses = _filtered_get_host_addresses


# Keep the advertised target constant for the lifetime of the live playlist.
HLS_VIDEO_TIMEOUT = 15
HLS_TARGET_DURATION = 2
HLS_WINDOW_SIZE = 8
HLS_AUDIO_DRIFT_SECONDS = 0.2
_hls_time = time.monotonic


@dataclass
class _PublishedSegment:
    name: str
    data: bytes
    duration: float
    discontinuity: bool
    longest_playlist: float = 0

    @property
    def retention_duration(self) -> float:
        """Cover both measured and advertised segment durations during retention."""
        return max(self.duration, round(self.duration, 3))


@dataclass
class _LivePlaylist:
    window: deque[_PublishedSegment] = field(default_factory=deque)
    retired: dict[str, tuple[float, bytes]] = field(default_factory=dict)
    media_sequence: int = 0
    discontinuity_sequence: int = 0
    tracks: tuple[str, ...] = ()
    body: bytes = b""
    expires: float = 0
    stopped: bool = False

    def retire_first(self, now: float) -> None:
        """Advance the media sequence and retain the oldest segment for existing readers."""
        segment = self.window.popleft()
        self.media_sequence += 1
        self.discontinuity_sequence += segment.discontinuity
        expires = now + segment.retention_duration + segment.longest_playlist
        self.retired[segment.name] = (expires, segment.data)

    def withdraw(self, now: float) -> None:
        """Retire the current window when its producer stops."""
        while self.window:
            self.retire_first(now)
        self.body = b""

    def expire(self, now: float) -> None:
        """Withdraw stale media and release expired segment bytes."""
        if self.window and now >= self.expires:
            self.withdraw(self.expires)
        for name, (expires, _) in list(self.retired.items()):
            if now >= expires:
                del self.retired[name]


class HLSCache:
    """Own published media and the HTTP listener across WebRTC reconnections."""

    def __init__(self):
        self._lock = threading.Lock()
        self._playlists: dict[str, _LivePlaylist] = {}
        self.indices = {}
        self.server = None

    def register(self, device_id: str) -> None:
        """Let readers distinguish a starting camera from an unknown one."""
        with self._lock:
            self._playlists.setdefault(device_id, _LivePlaylist()).stopped = False

    def withdraw(self, device_id: str) -> None:
        """Stop serving the manifest while honoring previously advertised segment URLs."""
        now = _hls_time()
        with self._lock:
            playlist = self._playlists.get(device_id)
            if playlist is not None:
                playlist.expire(now)
                playlist.withdraw(now)
                playlist.stopped = True

    def publish(self, device_id, name, data, duration, tracks, discontinuity):
        """Publish a completed segment and its updated manifest atomically."""
        now = _hls_time()
        with self._lock:
            playlist = self._playlists[device_id]
            # STOP can precede cancellation of the muxer on the event loop.
            if playlist.stopped:
                return
            playlist.expire(now)
            discontinuity = bool(playlist.tracks) and (
                discontinuity or playlist.tracks != tracks or not playlist.window
            )
            playlist.tracks = tracks
            if len(playlist.window) == HLS_WINDOW_SIZE:
                playlist.retire_first(now)
            playlist.window.append(_PublishedSegment(name, data, duration, discontinuity))
            window_duration = sum(segment.retention_duration for segment in playlist.window)
            lines = [
                "#EXTM3U",
                "#EXT-X-VERSION:3",
                "#EXT-X-INDEPENDENT-SEGMENTS",
                f"#EXT-X-TARGETDURATION:{HLS_TARGET_DURATION}",
                f"#EXT-X-MEDIA-SEQUENCE:{playlist.media_sequence}",
                f"#EXT-X-DISCONTINUITY-SEQUENCE:{playlist.discontinuity_sequence}",
            ]
            for segment in playlist.window:
                segment.longest_playlist = max(segment.longest_playlist, window_duration)
                if segment.discontinuity:
                    lines.append("#EXT-X-DISCONTINUITY")
                lines.extend((f"#EXTINF:{segment.duration:.3f},", segment.name))
            playlist.body = ("\n".join(lines) + "\n").encode()
            playlist.expires = now + HLS_VIDEO_TIMEOUT

    def snapshot(self, device_id: str, filename: str) -> bytes | None:
        """Return immutable bytes for a reader to send after releasing the cache lock."""
        now = _hls_time()
        with self._lock:
            playlist = self._playlists.get(device_id)
            if playlist is None:
                return None
            playlist.expire(now)
            if filename == "playlist.m3u8":
                return playlist.body
            for segment in playlist.window:
                if segment.name == filename:
                    return segment.data
            retired = playlist.retired.get(filename)
            return retired[1] if retired else None

    def expire(self) -> None:
        """Release expired segments even when no players are polling."""
        now = _hls_time()
        with self._lock:
            for playlist in self._playlists.values():
                playlist.expire(now)

    def close(self) -> None:
        """Stop the HTTP listener and release all published media on shutdown."""
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        with self._lock:
            self._playlists.clear()
            self.indices.clear()


class HLSHandler(BaseHTTPRequestHandler):
    """Serve the published playlist and retained segments."""

    def log_message(self, *args, **_kwargs):
        """Suppress default HTTP server logs."""
        return

    def do_GET(self):
        """Handle playlist and segment requests."""
        path_parts = self.path.partition("?")[0].strip("/").split("/")
        if len(path_parts) != 2:
            self.send_error(404)
            return
        device_id, filename = path_parts
        is_playlist = filename == "playlist.m3u8"
        if not is_playlist and not filename.endswith(".ts"):
            self.send_error(404)
            return
        body = self.server.cache.snapshot(device_id, filename)
        if body is None:
            self.send_error(404)
            return
        if is_playlist and not body:
            self.send_response(503)
            self.send_header("Retry-After", "1")
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl" if is_playlist else "video/mp2t")
        if is_playlist:
            self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if body:
            self.wfile.write(body)


class ReusableHTTPServer(ThreadingHTTPServer):
    """Serve concurrent HLS requests and expire retired data even without readers."""

    allow_reuse_address = True

    def __init__(self, address, cache):
        self.cache = cache
        super().__init__(address, HLSHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address

    def service_actions(self):
        self.cache.expire()


def _format_timestamp(timestamp: datetime) -> str:
    return timestamp.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _overlay_timestamp(frame: av.VideoFrame, timestamp: datetime) -> av.VideoFrame:
    text = _format_timestamp(timestamp)
    image = frame.to_image()
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default()
    x, y = 8, 8
    shadow_offset = 1
    draw.text((x + shadow_offset, y + shadow_offset), text, font=font, fill="black")
    draw.text((x, y), text, font=font, fill="white")
    return av.VideoFrame.from_image(image)


LOGGER = logging.getLogger(__name__)


class SilenceAudioTrack(AudioStreamTrack):
    """Empty audio track that sends silence"""

    def __init__(self):
        super().__init__()
        self.sample_rate = 48000
        self.samples_per_frame = 960
        self._timestamp = 0
        self._start = None

    async def recv(self):
        if self._start is None:
            self._start = time.time()

        # Generate silence frame
        frame = av.AudioFrame(format="s16", layout="stereo", samples=self.samples_per_frame)
        frame.rate = self.sample_rate
        frame.pts = self._timestamp
        # Use Fraction to satisfy aiortc/av expectations for AVRational
        frame.time_base = Fraction(1, self.sample_rate)

        for plane in list(getattr(frame, "planes", [])):
            plane.update(bytes(plane.buffer_size))

        self._timestamp += self.samples_per_frame

        # Wait to maintain proper timing (20ms per frame at 48kHz/960 samples)
        await asyncio.sleep(0.02)

        return frame


@dataclass
class _RtpDiagnostics:
    """Count media packets across the distinct DTLS transports of one peer."""

    parsed: Counter = field(default_factory=Counter)
    rejected: Counter = field(default_factory=Counter)
    decrypted: int = 0
    srtp_errors: int = 0
    monitored: int = 0

    def watch(self, transport) -> None:
        """Attach per-instance counters before aiortc starts its receive loop."""

        @transport.on("statechange")
        def on_state_change():
            if transport.state != "connected":
                return
            # aiortc 1.17.2 exposes neither SRTP failures nor routing drops in getStats().
            try:
                srtp = transport._rx_srtp
                router = transport._rtp_router
                unprotect = srtp.unprotect
                route = router.route_rtp
            except AttributeError:
                LOGGER.debug("RTP diagnostics unavailable for this transport")
                return

            def count_decryption(data):
                try:
                    packet = unprotect(data)
                except SrtpError, ValueError:
                    self.srtp_errors += 1
                    raise
                self.decrypted += 1
                return packet

            def count_route(packet):
                self.parsed[packet.payload_type] += 1
                receiver = route(packet)
                if receiver is None:
                    self.rejected[packet.payload_type] += 1
                return receiver

            srtp.unprotect = count_decryption
            router.route_rtp = count_route
            self.monitored += 1

    def log(self, session_id: str) -> None:
        """Report totals by RTP payload type without packet contents or addresses."""
        routed = {pt: count - self.rejected[pt] for pt, count in self.parsed.items()}
        LOGGER.debug(
            f"RTP routing for session {session_id} transports={self.monitored} "
            f"parsed_by_pt={dict(self.parsed)} routed_by_pt={routed} "
            f"rejected_by_pt={dict(self.rejected)} srtp_errors={self.srtp_errors} "
            f"parse_errors={self.decrypted - self.parsed.total()}"
        )


class WebRTCHandler:
    """Handles WebRTC connections for Somfy Protect cameras"""

    _instances = set()

    def __init__(
        self,
        mqtt_client,
        mqtt_config,
        send_websocket_callback,
        streaming_config=None,
        hls_host=DEFAULT_HLS_HOST,
        hls_port=DEFAULT_HLS_PORT,
        webrtc_ip=None,
        on_video_received=None,
        hls_cache=None,
        on_session_failed=None,
    ):
        """
        Initialize WebRTC handler

        Args:
            mqtt_client: MQTT client for publishing snapshots
            mqtt_config: MQTT configuration dict
            send_websocket_callback: Callback function to send WebSocket messages
            streaming_config: Streaming configuration ("mqtt", "go2rtc", etc.)
            hls_host: Address the HLS server binds to
            hls_port: Port the HLS server binds to
            webrtc_ip: Optional forced local IP for WebRTC candidates
            on_video_received: Optional callback reporting playable video for a session.
            on_session_failed: Optional callback receiving the failed session ID and reason.
            hls_cache: Published media and listener to reuse during reconstruction.
        """
        self.mqtt_client = mqtt_client
        self.mqtt_config = mqtt_config
        self.send_websocket = send_websocket_callback
        self.streaming_config = streaming_config
        self.webrtc_ip = webrtc_ip
        self._on_session_failed = on_session_failed
        self._failing_sessions = set()
        self._on_video_received = on_video_received
        self.__class__._instances.add(self)
        self.peer_connections = {}
        self._rtp_diagnostics = {}
        self.device_sessions = {}
        self._offer_locks = {}
        self._offer_tasks = {}
        self._session_offers = {}
        self._pending_candidates = {}
        self.turn_configs = {}
        # A TURN credential is issued for the site and carries its own expiry, not for a
        # single session: the server sends one only occasionally, under whichever session
        # id was current at the time, while every session started from here mints an id of
        # its own. Keeping the last valid one aside is what lets those sessions reach a
        # relay at all.
        self.turn_fallback = None
        self.active_tasks = set()  # Track all active asyncio tasks

        # HLS HTTP server for go2rtc
        self.hls_muxers = {}  # Store HLS muxers per device_id
        self._owns_hls_cache = hls_cache is None
        self.hls_cache = hls_cache if hls_cache is not None else HLSCache()
        self.device_segment_indices = self.hls_cache.indices
        self.hls_host = hls_host
        self.hls_port = hls_port
        self.hls_segment_duration = 1  # seconds per segment (shorter to reduce boundary stalls)

    @staticmethod
    def turn_credential_is_valid(turn_data):
        """Whether a TURN credential can still be presented to the relay.

        A credential with no readable expiry is treated as expired rather than as
        eternal: falling back to the direct paths beats offering stale credentials.
        """
        if not turn_data or not turn_data.get("url"):
            return False
        expires_at = turn_data.get("expires_at")
        if not expires_at:
            return False
        try:
            return datetime.strptime(expires_at, TURN_EXPIRY_FORMAT) > datetime.utcnow()
        except TypeError, ValueError:
            return False

    def turn_config_for(self, session_id):
        """The credential sent for this session, else the last valid one for the site.

        Returns:
            tuple: (credential or None, "session" | "site" | None)
        """
        per_session = self.turn_configs.get(session_id)
        if per_session:
            return per_session, "session"
        if self.turn_credential_is_valid(self.turn_fallback):
            return self.turn_fallback, "site"
        return None, None

    def store_turn_config(self, session_id, turn_data):
        """Store TURN server configuration for a session"""
        if session_id and turn_data:
            self.turn_configs[session_id] = turn_data
            if self.turn_credential_is_valid(turn_data):
                self.turn_fallback = turn_data
            LOGGER.info(
                "Stored TURN config for session {}: {}".format(
                    session_id,
                    turn_data.get("url"),
                )
            )

    def prepare_session(self, session_id: str) -> None:
        """Allow candidates for an announced session while its offer is pending."""
        self._pending_candidates.setdefault(session_id, [])

    async def handle_offer(self, message: dict, is_current=None) -> None:
        """Negotiate offers in arrival order for each camera.

        Args:
            message (dict): WebSocket offer containing a device ID and SDP.
        """
        device_id = message.get("device_id")
        if not isinstance(device_id, str) or not device_id:
            raise ValueError("Missing WebRTC device identifier")
        session_id = message.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("Missing WebRTC session identifier")
        offer = message.get("offer", {})
        if isinstance(offer, str):
            try:
                offer = json.loads(offer)
            except ValueError, RecursionError:
                offer = None
        signature = (offer.get("type"), offer.get("sdp")) if isinstance(offer, dict) else None
        previous = self._session_offers.get(session_id)
        negotiating = session_id in self._offer_tasks
        identical = previous is not None and signature == previous
        session_ref = hashlib.sha256(session_id.encode()).hexdigest()[:12]
        decision = "ignore_pending" if negotiating else "ignore_duplicate" if identical else "negotiate"
        LOGGER.debug(
            f"WebRTC offer session_ref={session_ref} negotiating={negotiating} "
            f"same_sdp={identical} decision={decision}"
        )
        if negotiating or identical:
            return
        self._offer_tasks[session_id] = asyncio.current_task()
        self._session_offers[session_id] = signature
        self._pending_candidates.setdefault(session_id, [])
        lock = self._offer_locks.setdefault(device_id, asyncio.Lock())
        try:
            async with lock:
                if is_current is not None and not is_current():
                    return
                await self._handle_offer(message)
        except asyncio.CancelledError:
            await self.close_session(session_id)
            raise
        except Exception:
            await self.close_session(session_id)
            if self._on_session_failed:
                self._on_session_failed(session_id, "negotiation_failed")
            raise
        finally:
            if session_id not in self.peer_connections:
                self._session_offers.pop(session_id, None)
            self._offer_tasks.pop(session_id, None)
            self._pending_candidates.pop(session_id, None)

    async def _handle_offer(self, message):
        """
        Handle incoming WebRTC offer from camera

        Args:
            message: WebSocket message containing the offer
        """
        LOGGER.info("WEBRTC Offer for session {}".format(message.get("session_id")))

        device_id = message.get("device_id")
        site_id = message.get("site_id")
        session_id = message.get("session_id")
        offer_data = message.get("offer")
        if isinstance(offer_data, dict):
            offer_data_json = offer_data
        else:
            offer_data_json = json.loads(offer_data)
        sdp = offer_data_json.get("sdp")
        offer_type = offer_data_json.get("type")

        if not all(isinstance(value, str) and value for value in (device_id, site_id, session_id, sdp)):
            raise ValueError("Missing WebRTC offer identifiers or SDP")
        if offer_type != "offer":
            raise ValueError("Expected a WebRTC offer")
        previous_session = self.device_sessions.get(device_id)
        if previous_session:
            await self.close_session(previous_session)
        await self._reset_hls_muxer(device_id)
        # Ensure H264 fmtp lines have a profile-level-id; keep the camera's own if present
        h264_pts = set()
        for line in sdp.splitlines():
            if line.startswith("a=rtpmap:"):
                parts = line.split(":", 1)[1].split(" ", 1)
                if len(parts) == 2 and parts[1].startswith("H264/"):
                    h264_pts.add(parts[0])
        new_sdp_lines = []
        for line in sdp.splitlines():
            if line.startswith("a=fmtp:") and line.split(":", 1)[1].split(" ", 1)[0] in h264_pts:
                if "profile-level-id" not in line:
                    # Only add a default when the camera omits it entirely
                    line = line.rstrip() + ";profile-level-id=42e01f"
                    LOGGER.debug("Added default H264 profile-level-id")
            new_sdp_lines.append(line)
        sdp = "\r\n".join(new_sdp_lines)

        # Check if audio is present in the offer
        has_audio = any(line.startswith("m=audio") for line in sdp.splitlines())
        LOGGER.info("[SDP] Offer contains audio track: {}".format(has_audio))

        # Build ICE servers configuration
        ice_servers = [RTCIceServer(urls=["stun:stun.l.google.com:19302"])]

        # Add TURN server if available
        turn_config, turn_origin = self.turn_config_for(session_id)
        if turn_config:
            turn_url = turn_config.get("url")
            turn_username = turn_config.get("username")
            turn_password = turn_config.get("password")
            if turn_url and turn_username and turn_password:
                ice_servers.append(RTCIceServer(urls=[turn_url], username=turn_username, credential=turn_password))
                LOGGER.info("Added TURN server ({}): {}".format(turn_origin, turn_url))
        else:
            LOGGER.warning("No TURN config available for session {}".format(session_id))

        # Create peer connection
        pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=ice_servers))
        self.peer_connections[session_id] = pc
        self.device_sessions[device_id] = session_id

        # Setup event handlers
        self._setup_event_handlers(pc, session_id, site_id, device_id)

        # Set remote description
        offer = RTCSessionDescription(sdp=sdp, type=offer_type)
        await pc.setRemoteDescription(offer)
        configure_consent(pc)
        if LOGGER.isEnabledFor(logging.DEBUG):
            diagnostics = _RtpDiagnostics()
            self._rtp_diagnostics[session_id] = diagnostics
            for transport in {receiver.transport for receiver in pc.getReceivers()}:
                diagnostics.watch(transport)
        for candidate in self._pending_candidates.pop(session_id, []):
            await self.add_remote_candidate(session_id, candidate)

        # Add audio track - silence for MQTT, nothing for go2rtc (let it auto-negotiate)
        if has_audio and self.streaming_config != "go2rtc":
            pc.addTrack(SilenceAudioTrack())
            LOGGER.info("[SDP] Added silence audio track (streaming_config={})".format(self.streaming_config))
        else:
            LOGGER.debug("[SDP] No outgoing audio track requested")

        # Create answer
        answer = await pc.createAnswer()

        answer = self._camera_answer(sdp, answer)
        await pc.setLocalDescription(answer)
        if LOGGER.isEnabledFor(logging.DEBUG):
            self._log_video_negotiation("offer", SessionDescription.parse(sdp))
        negotiated = SessionDescription.parse(answer.sdp)
        self._log_video_negotiation("answer", negotiated)
        if negotiated.media and not any(
            media.kind == "video" and media.port and media.direction in ("sendrecv", "recvonly")
            for media in negotiated.media
        ):
            raise ValueError("Answer does not accept incoming video")

        # Wait for ICE gathering
        await self._wait_for_ice_gathering(pc)

        # Send answer and candidates
        await self._send_answer_and_candidates(pc, session_id)

    @staticmethod
    def _log_video_negotiation(side, description):
        """Log negotiated formats without addresses, credentials or SDP payloads."""
        if not LOGGER.isEnabledFor(logging.DEBUG):
            return
        bundled = {mid for group in description.group if group.semantic == "BUNDLE" for mid in group.items}
        for media in description.media:
            if media.kind == "video":
                formats = [
                    (
                        codec.payloadType,
                        codec.mimeType,
                        codec.parameters.get("apt"),
                        codec.parameters.get("profile-level-id"),
                    )
                    for codec in media.rtp.codecs
                ]
                role = media.dtls.role if media.dtls else None
                LOGGER.debug(
                    f"{side} video mid={media.rtp.muxId} enabled={bool(media.port)} direction={media.direction} "
                    f"bundled={media.rtp.muxId in bundled} dtls_role={role} codecs(pt,name,apt,profile)={formats}"
                )

    @staticmethod
    def _camera_answer(offer_sdp, answer):
        """Prefer the camera-compatible passive role when the offer allows either role."""
        roles = {line for line in offer_sdp.splitlines() if line.startswith("a=setup:")}
        if roles == {"a=setup:actpass"}:
            return RTCSessionDescription(sdp=answer.sdp.replace("a=setup:active", "a=setup:passive"), type=answer.type)
        return answer

    def _setup_event_handlers(self, pc, session_id, site_id, device_id):
        """Setup event handlers for peer connection"""

        @pc.on("iceconnectionstatechange")
        async def on_iceconnectionstatechange():
            LOGGER.info("ICE connection state is {}".format(pc.iceConnectionState))
            if pc.iceConnectionState == "failed":
                LOGGER.error("ICE connection failed")
                await self.fail_session(session_id, "ice_failed")
            elif pc.iceConnectionState == "connected":
                LOGGER.info("ICE connection established successfully!")

        @pc.on("icegatheringstatechange")
        async def on_icegatheringstatechange():
            LOGGER.info("ICE gathering state is {}".format(pc.iceGatheringState))

        @pc.on("connectionstatechange")
        async def on_connectionstatechange():
            LOGGER.info("Connection state is {}".format(pc.connectionState))
            if pc.connectionState == "connected":
                LOGGER.info("WebRTC connection established")
                task = asyncio.create_task(self._request_keyframe(pc))
                self.active_tasks.add(task)
                task.add_done_callback(self.active_tasks.discard)
            elif pc.connectionState == "failed":
                LOGGER.error("WebRTC connection failed")
                await self.fail_session(
                    session_id, "ice_failed" if pc.iceConnectionState == "failed" else "connection_failed"
                )

        @pc.on("track")
        async def on_track(track):
            if self.device_sessions.get(device_id) != session_id:
                return
            LOGGER.info("[TRACK] Received {} track (id={})".format(track.kind, track.id))
            if self.streaming_config == "go2rtc" and track.kind in ("audio", "video"):
                try:
                    if device_id not in self.hls_muxers:
                        self._init_hls_muxer(device_id)
                    if self.hls_server is None:
                        self._start_hls_server(device_id)
                except OSError:
                    await self.fail_session(session_id, "hls_listener_failed")
                    return
            if track.kind == "video":
                if self.streaming_config == "mqtt":
                    LOGGER.info("Video track started, processing frames and publishing to MQTT")
                    topic = (
                        f"{self.mqtt_config.get('topic_prefix', 'somfyProtect2mqtt')}/{site_id}/{device_id}/snapshot"
                    )
                    frame_skip_counter = 0
                    frame_deadline = time.monotonic() + HLS_TRACK_WAIT_SECONDS
                    try:
                        while True:
                            try:
                                remaining = frame_deadline - time.monotonic()
                                if remaining <= 0:
                                    raise TimeoutError
                                frame = await asyncio.wait_for(track.recv(), timeout=remaining)
                                if self.device_sessions.get(device_id) != session_id:
                                    return
                                LOGGER.debug(
                                    "Video frame received: {}, size={}x{}".format(
                                        frame,
                                        frame.width,
                                        frame.height,
                                    )
                                )

                                # Convert frame to JPEG and publish to MQTT.
                                try:
                                    # Convert directly to PIL Image from native YUV format (more efficient)
                                    pil_img = frame.to_image()

                                    # Encode as JPEG
                                    buffer = BytesIO()
                                    pil_img.save(buffer, format="JPEG", quality=85)
                                    byte_arr = bytearray(buffer.getvalue())

                                    # Publish to MQTT
                                    snapshot_args = (
                                        self.mqtt_client,
                                        self.mqtt_config,
                                        site_id,
                                        device_id,
                                        byte_arr,
                                    )
                                    publish_snapshot_bytes(*snapshot_args)
                                    frame_deadline = time.monotonic() + HLS_VIDEO_TIMEOUT
                                    self._notify_video_received(device_id)
                                    LOGGER.debug("Published frame to MQTT topic: {}".format(topic))
                                    frame_skip_counter = 0
                                except (av.FFmpegError, OSError, ValueError, RuntimeError) as e:
                                    frame_skip_counter += 1
                                    # Skip frames with decoding errors (especially at start due to missing SPS/PPS)
                                    if frame_skip_counter <= 10:
                                        LOGGER.debug(
                                            "Skipping frame due to decoding error (attempt {}): {}".format(
                                                frame_skip_counter,
                                                e,
                                            )
                                        )
                                    else:
                                        LOGGER.error("Multiple frame decoding failures: {}".format(e))

                            except TimeoutError, MediaStreamError:
                                await self.fail_session(session_id, "video_stalled")
                                return
                            except (OSError, ValueError, RuntimeError) as e:
                                LOGGER.error("Error receiving video frame: {}".format(e))
                                await self.fail_session(session_id, "video_receive_failed")
                                return

                    except (OSError, ValueError, RuntimeError) as e:
                        LOGGER.error("Error receiving video frames: {}".format(e))

                elif self.streaming_config == "go2rtc":
                    LOGGER.info("Video track started, streaming HLS for go2rtc")

                    # Store video track and start reading
                    self.hls_muxers[device_id]["video_track"] = track
                    task = asyncio.create_task(self._read_video_frames(device_id, track))
                    self.hls_muxers[device_id]["tasks"].add(task)
                    self.active_tasks.add(task)
                    task.add_done_callback(self.active_tasks.discard)

                else:
                    LOGGER.info(
                        "Video track received but streaming_config is not 'mqtt' or 'go2rtc' (current: {})".format(
                            self.streaming_config
                        )
                    )
            elif track.kind == "audio":
                if self.streaming_config == "go2rtc":
                    LOGGER.info("[TRACK] Audio track received! Starting audio reader task")
                    # Store audio track and start reading
                    self.hls_muxers[device_id]["audio_track"] = track
                    task = asyncio.create_task(self._read_audio_frames(device_id, track))
                    self.hls_muxers[device_id]["tasks"].add(task)
                    self.active_tasks.add(task)
                    task.add_done_callback(self.active_tasks.discard)
                else:
                    LOGGER.warning(
                        "[TRACK] Audio track received but streaming_config is '{}' (not 'go2rtc')".format(
                            self.streaming_config
                        )
                    )

        # ICE connection timeout checker
        async def check_ice_connection_state():
            for i in range(20):
                await asyncio.sleep(1)
                LOGGER.debug(
                    "ICE check ({}/20): iceConnectionState={}, connectionState={}".format(
                        i + 1,
                        pc.iceConnectionState,
                        pc.connectionState,
                    )
                )
                if self.peer_connections.get(session_id) is not pc:
                    return
                if pc.iceConnectionState in ["connected", "completed"]:
                    LOGGER.info("ICE connection successful!")
                    await self._monitor_ice(pc, session_id, device_id)
                    return
            if pc.iceConnectionState in ["new", "checking"]:
                LOGGER.warning(
                    "ICE connection timeout - state stuck at {}, closing connection".format(pc.iceConnectionState)
                )
                await self.fail_session(session_id, "ice_failed")

        task = asyncio.create_task(check_ice_connection_state())
        self.active_tasks.add(task)
        task.add_done_callback(self.active_tasks.discard)

    async def _monitor_ice(self, pc, session_id, device_id):
        """Sample the selected pair before ICE teardown removes its statistics."""
        while self.peer_connections.get(session_id) is pc and LOGGER.isEnabledFor(logging.DEBUG):
            try:
                report = await asyncio.wait_for(pc.getStats(), timeout=1)
                if self.peer_connections.get(session_id) is not pc:
                    return
                self._log_ice_route(session_id, report, device_id)
            except (TimeoutError, OSError, RuntimeError, ValueError, AttributeError, TypeError, KeyError) as e:
                LOGGER.debug(f"ICE statistics unavailable: {type(e).__name__}")
            await asyncio.sleep(2)

    def _log_ice_route(self, session_id, report, device_id):
        last_frame = self.hls_muxers.get(device_id, {}).get("video_last_frame")
        age = f"{_hls_time() - last_frame:.1f}s" if last_frame is not None else "unknown"
        for transport in report.values():
            if transport.type != "transport" or not transport.selectedCandidatePairId:
                continue
            pair = report[transport.selectedCandidatePairId]
            local = report[pair.localCandidateId].candidateType
            remote = report[pair.remoteCandidateId].candidateType
            route = "relay" if "relay" in (local, remote) else "direct"
            pair_ref = hashlib.sha256(pair.id.encode()).hexdigest()[:12]
            LOGGER.debug(
                f"ICE session={session_id} route={route} local={local} remote={remote} "
                f"STUN requests_sent={pair.requestsSent} requests_received={pair.requestsReceived} "
                f"responses_received={pair.responsesReceived} consent_sent={pair.consentRequestsSent} "
                f"pair_ref={pair_ref} pair_rx_packets={pair.packetsReceived} pair_rx_bytes={pair.bytesReceived} "
                f"transport_rx_packets={transport.packetsReceived} transport_rx_bytes={transport.bytesReceived} "
                f"last_video_age={age}"
            )

    async def _wait_for_ice_gathering(self, pc, max_wait=2):
        """Wait for ICE gathering to complete"""
        for _ in range(max_wait * 10):
            if pc.iceGatheringState == "complete":
                break
            await asyncio.sleep(0.1)
        LOGGER.info("ICE gathering state: {}".format(pc.iceGatheringState))

    async def _send_answer_and_candidates(self, pc, session_id):
        """Send SDP answer and ICE candidates separately (trickle ICE)"""
        answer_sdp = pc.localDescription.sdp
        answer_sdp_lines = answer_sdp.split("\r\n")
        answer_sdp_no_candidates = []

        # Strip candidates from SDP
        for line in answer_sdp_lines:
            if not line.startswith("a=candidate:") and line != "a=end-of-candidates":
                answer_sdp_no_candidates.append(line)

        clean_answer_sdp = "\r\n".join(answer_sdp_no_candidates)
        candidates_stripped = answer_sdp.count("a=candidate:")
        LOGGER.info("Stripped {} candidates from answer SDP".format(candidates_stripped))

        if "a=setup:" in clean_answer_sdp:
            setup_line = [line for line in answer_sdp_no_candidates if "a=setup:" in line]
            LOGGER.info("DTLS setup in answer: {}".format(setup_line))

        # Send answer
        response = {
            "key": "video.webrtc.answer",
            "session_id": session_id,
            "answer": {"type": pc.localDescription.type, "sdp": clean_answer_sdp},
            "forward": True,
        }
        if self.send_websocket(response) is False:
            raise ConnectionError("Unable to send WebRTC answer")
        LOGGER.info("Answer sent")

        # Send ICE candidates separately
        sdp_lines = pc.localDescription.sdp.split("\r\n")
        current_mid = None
        mid_index = {}
        m_line_count = -1

        for line in sdp_lines:
            if line.startswith("m="):
                m_line_count += 1
            elif line.startswith("a=mid:"):
                current_mid = line.split("a=mid:")[1]
                mid_index[current_mid] = m_line_count
            elif line.startswith("a=candidate:"):
                candidate_str = line.split("a=")[1]
                if current_mid is not None:
                    candidate_msg = {
                        "key": "video.webrtc.candidate",
                        "session_id": session_id,
                        "candidate": {
                            "sdp": candidate_str,
                            "sdpMid": current_mid,
                            "sdpMLineIndex": mid_index.get(current_mid, 0),
                        },
                        "forward": True,
                    }
                    if self.send_websocket(candidate_msg) is False:
                        raise ConnectionError("Unable to send WebRTC candidate")

        LOGGER.info("All ICE candidates sent via trickle ICE")

    async def add_remote_candidate(self, session_id, candidate_data):
        """
        Add remote ICE candidate from camera

        Args:
            session_id: WebRTC session ID
            candidate_data: Candidate data from WebSocket message
        """
        if not session_id:
            LOGGER.warning("Missing session_id or candidate data")
            return

        pc = self.peer_connections.get(session_id)
        if session_id in self._pending_candidates:
            pending = self._pending_candidates[session_id]
            # shortcut: cap queued candidates per session, revisit if real cameras exceed it.
            if len(pending) < 128:
                pending.append(candidate_data)
            else:
                LOGGER.warning("Too many pending ICE candidates for session {}".format(session_id))
            return
        if not pc:
            LOGGER.debug("Ignoring ICE candidate for closed or unknown session")
            return

        try:
            if candidate_data is None:
                await pc.addIceCandidate(None)
                return
            if not isinstance(candidate_data, dict):
                raise ValueError("Candidate must be an object or null")
            candidate_sdp = candidate_data.get("sdp")
            if candidate_sdp == "":
                await pc.addIceCandidate(None)
                return
            if not isinstance(candidate_sdp, str):
                raise ValueError("Missing candidate SDP")
            candidate = candidate_from_sdp(candidate_sdp.removeprefix("candidate:"))
            candidate.sdpMid = candidate_data.get("sdpMid")
            candidate.sdpMLineIndex = candidate_data.get("sdpMLineIndex")
            await pc.addIceCandidate(candidate)
        except (AssertionError, TypeError, ValueError, RuntimeError) as e:
            LOGGER.error(f"Failed to add remote ICE candidate: {e}")

    def _notify_video_received(self, device_id: str) -> None:
        """Report progress to the owner whenever a frame or segment is published."""
        if not self._on_video_received:
            return
        session_id = self.device_sessions.get(device_id)
        if session_id:
            self._on_video_received(session_id)

    @staticmethod
    def _video_pli_sources(description) -> dict:
        """Find retransmission mappings and unambiguous primary sources per video MID."""
        sources = {}
        if not description:
            return sources
        for media in SessionDescription.parse(description.sdp).media:
            if media.kind != "video" or not media.port or media.direction in ("inactive", "recvonly"):
                continue
            primary_by_rtx = {
                group.items[1]: group.items[0]
                for group in media.ssrc_group
                if group.semantic == "FID" and len(group.items) == 2
            }
            primary = {source.ssrc for source in media.ssrc} | set(primary_by_rtx.values())
            primary.difference_update(primary_by_rtx)
            sources[media.rtp.muxId] = (primary_by_rtx, primary.pop() if len(primary) == 1 else None)
        return sources

    @staticmethod
    async def _send_pli_to_video_receivers(transceivers, sources) -> bool:
        """Prefer received video sources, falling back to the camera's advertised primary."""
        sent = False
        for transceiver in transceivers:
            receiver = transceiver.receiver
            primary_by_rtx, advertised = sources.get(getattr(transceiver, "mid", "") or "", ({}, None))
            targets = {
                primary_by_rtx.get(source.source, source.source) for source in receiver.getSynchronizationSources()
            }
            origin = "RTP" if targets else "SDP"
            if not targets and advertised:
                targets.add(advertised)
            for ssrc in targets:
                try:
                    LOGGER.debug(f"Requesting a video keyframe using {origin} SSRC")
                    await receiver._send_rtcp_pli(ssrc)  # pylint: disable=protected-access
                    sent = True
                except Exception as e:  # pylint: disable=broad-exception-caught
                    LOGGER.debug("PLI send skipped: {}".format(e))
        return sent

    @classmethod
    async def _request_keyframe(cls, pc) -> None:
        """Request a keyframe on connection, waiting briefly if no video source is known."""
        sources = cls._video_pli_sources(getattr(pc, "remoteDescription", None))
        deadline = time.monotonic() + PLI_WAIT_SECONDS
        while True:
            if getattr(pc, "connectionState", None) in ("closed", "failed"):
                return
            video = [t for t in pc.getTransceivers() if t.kind == "video"]
            if not video:
                return
            if await cls._send_pli_to_video_receivers(video, sources):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                LOGGER.debug("Timed out waiting for video SSRC before sending PLI")
                return
            await asyncio.sleep(min(PLI_POLL_INTERVAL, remaining))

    async def fail_session(self, session_id: str, reason: str) -> None:
        """Release one failed session and notify its WebSocket owner once."""
        pc = self.peer_connections.get(session_id)
        if pc is None or session_id in self._failing_sessions:
            return
        self._failing_sessions.add(session_id)
        try:
            if reason in ("ice_failed", "connection_failed") or LOGGER.isEnabledFor(logging.DEBUG):
                ice_reason = await self.ice_failure_reason(session_id)
                if reason in ("ice_failed", "connection_failed") and ice_reason:
                    reason = ice_reason
            if self.peer_connections.get(session_id) is pc:
                try:
                    await self.close_session(session_id)
                finally:
                    if self._on_session_failed:
                        self._on_session_failed(session_id, reason)
        finally:
            self._failing_sessions.discard(session_id)

    async def ice_failure_reason(self, session_id: str) -> str | None:
        """Read ICE evidence before a local timeout or a remote hang-up closes the peer."""
        pc = self.peer_connections.get(session_id)
        if pc is None:
            return None
        return await self._session_statistics(session_id, pc)

    async def _session_statistics(self, session_id, pc) -> str | None:
        diagnostics = self._rtp_diagnostics.pop(session_id, None)
        try:
            if pc.iceConnectionState in ("connected", "completed") and not LOGGER.isEnabledFor(logging.DEBUG):
                return None
            report = await asyncio.wait_for(pc.getStats(), timeout=1)
            if LOGGER.isEnabledFor(logging.DEBUG):
                LOGGER.debug(f"Media statistics for session {session_id}, ICE state={pc.iceConnectionState}")
                media_stats = [s for s in report.values() if s.type == "inbound-rtp"]
                if not any(s.kind == "video" for s in media_stats):
                    LOGGER.debug("No inbound video RTP stream reported for this session")
                for stat in media_stats:
                    LOGGER.debug(
                        f"Inbound {stat.kind} packets={stat.packetsReceived} bytes={stat.bytesReceived} "
                        f"lost={stat.packetsLost} jitter={stat.jitter} NACK={stat.nackCount}"
                    )
                senders = [s for s in report.values() if s.type == "remote-outbound-rtp"]
                if not any(s.kind == "video" for s in senders):
                    LOGGER.debug("Sender report video unavailable")
                for stat in senders:
                    LOGGER.debug(f"Sender report {stat.kind} packets={stat.packetsSent} bytes={stat.bytesSent}")
            if self._ice_without_inbound(pc, report):
                return "ice_no_inbound"
        except (TimeoutError, OSError, RuntimeError, ValueError, AttributeError, TypeError) as e:
            LOGGER.debug(f"Media statistics unavailable: {type(e).__name__}")
        finally:
            if diagnostics is not None:
                diagnostics.log(session_id)
        return None

    @staticmethod
    def _ice_without_inbound(pc, report) -> bool:
        """Recognize completed STUN discovery followed only by unanswered ICE checks."""
        has_srflx = pc.localDescription is not None and any(
            line.startswith("a=candidate:") and " typ srflx" in line for line in pc.localDescription.sdp.splitlines()
        )
        pairs = [stat for stat in report.values() if stat.type == "candidate-pair"]
        if LOGGER.isEnabledFor(logging.DEBUG):
            LOGGER.debug(
                f"ICE recovery evidence: gathering={pc.iceGatheringState} state={pc.iceConnectionState} "
                f"srflx={has_srflx} checks(sent,requests_received,responses_received)="
                f"{[(p.requestsSent, p.requestsReceived, p.responsesReceived) for p in pairs]}"
            )
        if pc.iceGatheringState != "complete" or pc.iceConnectionState in ("connected", "completed") or not has_srflx:
            return False
        return any(pair.requestsSent > 0 for pair in pairs) and all(
            pair.requestsReceived == pair.responsesReceived == 0 for pair in pairs
        )

    async def close_session(self, session_id):
        """
        Close WebRTC session and cleanup

        Args:
            session_id: WebRTC session ID
        """
        offer_task = self._offer_tasks.get(session_id)
        if offer_task is not None and offer_task is not asyncio.current_task():
            self._offer_tasks.pop(session_id, None)
            offer_task.cancel()
            await asyncio.gather(offer_task, return_exceptions=True)
        self._pending_candidates.pop(session_id, None)
        if offer_task is not asyncio.current_task():
            self._session_offers.pop(session_id, None)
        pc = self.peer_connections.pop(session_id, None)
        self.turn_configs.pop(session_id, None)
        try:
            for device_id, current_session in list(self.device_sessions.items()):
                if current_session == session_id:
                    self.device_sessions.pop(device_id, None)
                    await self._reset_hls_muxer(device_id)
            if pc is not None and session_id in self._rtp_diagnostics:
                await self._session_statistics(session_id, pc)
        finally:
            if pc is not None:
                closing = asyncio.create_task(pc.close())
                try:
                    await asyncio.shield(closing)
                except asyncio.CancelledError:
                    await closing
                    raise
                LOGGER.info(f"Closed and removed peer connection for session {session_id}")

    async def cleanup(self, preserve_hls=False):
        """
        Cleanup all WebRTC resources - peer connections, tasks, HLS server, etc.
        Should be called when shutting down the handler.
        """
        self.__class__._instances.discard(self)
        LOGGER.info("Starting WebRTC handler cleanup...")
        offer_tasks = list(self._offer_tasks.values())
        for task in offer_tasks:
            task.cancel()
        await asyncio.gather(*offer_tasks, return_exceptions=True)

        # Cancel all active tasks
        if hasattr(self, "active_tasks") and self.active_tasks:
            LOGGER.info("Cancelling {} active tasks".format(len(self.active_tasks)))
            for task in list(self.active_tasks):
                if not task.done():
                    task.cancel()
            # Wait for tasks to finish cancellation
            if self.active_tasks:
                await asyncio.gather(*self.active_tasks, return_exceptions=True)
            self.active_tasks.clear()

        # Close all peer connections
        if hasattr(self, "peer_connections") and self.peer_connections:
            LOGGER.info("Closing {} peer connections".format(len(self.peer_connections)))
            for session_id in list(self.peer_connections.keys()):
                try:
                    await self.close_session(session_id)
                except (ValueError, RuntimeError) as e:
                    LOGGER.error("Error closing session {}: {}".format(session_id, e))
            self.peer_connections.clear()

        # Clear TURN configs
        if hasattr(self, "turn_configs"):
            self.turn_configs.clear()
        self._pending_candidates.clear()
        self._session_offers.clear()

        for device_id in list(self.hls_muxers):
            await self._reset_hls_muxer(device_id)
        if not preserve_hls:
            await asyncio.to_thread(self.hls_cache.close)

        LOGGER.info("WebRTC handler cleanup completed")

    @property
    def hls_server(self):
        """Return the listener shared with a replacement handler."""
        return self.hls_cache.server

    def _start_hls_server(self, device_id=None):
        """Start HTTP server for HLS streaming"""
        if self.hls_server:
            if device_id:
                LOGGER.info(
                    "HLS HTTP server already running on http://{}:{}/{}/playlist.m3u8".format(
                        self.hls_host,
                        self.hls_port,
                        device_id,
                    )
                )
            else:
                LOGGER.info(
                    "HLS HTTP server already running on http://{}:{}/<device_id>/playlist.m3u8".format(
                        self.hls_host,
                        self.hls_port,
                    )
                )
            return
        try:
            server = ReusableHTTPServer((self.hls_host, self.hls_port), self.hls_cache)
        except OSError as e:
            LOGGER.error("Unable to start HLS HTTP server on {}:{}: {}".format(self.hls_host, self.hls_port, e))
            raise
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.hls_cache.server = server
        if device_id:
            LOGGER.info(
                "HLS HTTP server started on http://{}:{}/{}/playlist.m3u8".format(
                    self.hls_host,
                    self.hls_port,
                    device_id,
                )
            )
        else:
            LOGGER.info(
                "HLS HTTP server started on http://{}:{}/<device_id>/playlist.m3u8".format(self.hls_host, self.hls_port)
            )

    async def _reset_hls_muxer(self, device_id: str) -> None:
        """Release the muxer while shared playlists survive automatic reconnects."""
        if self._owns_hls_cache:
            self.hls_cache.withdraw(device_id)
        muxer = self.hls_muxers.pop(device_id, None)
        if muxer is None:
            return
        for task in muxer["tasks"]:
            task.cancel()
        try:
            await asyncio.gather(*muxer["tasks"], return_exceptions=True)
        finally:
            container = muxer.get("container")
            if container is not None:
                try:
                    container.close()
                except (av.FFmpegError, OSError, RuntimeError, ValueError) as e:
                    LOGGER.warning(f"Unable to close HLS container for {device_id}: {e}")
            try:
                shutil.rmtree(muxer["temp_dir"])
            except OSError as e:
                LOGGER.warning(f"Unable to remove HLS files for {device_id}: {e}")

    def _init_hls_muxer(self, device_id):
        """Initialize HLS muxer for a device"""
        # Create temporary directory for HLS segments
        temp_dir = tempfile.mkdtemp(prefix=f"hls_{device_id}_")
        self.hls_cache.register(device_id)

        starting_index = self.device_segment_indices.get(device_id, 0)
        self.hls_muxers[device_id] = {
            "temp_dir": temp_dir,
            "video_track": None,
            "audio_track": None,
            "video_queue": asyncio.Queue(maxsize=30),
            "audio_queue": asyncio.Queue(maxsize=30),
            "container": None,
            "video_stream": None,
            "audio_stream": None,
            "video_info": None,
            "audio_info": None,
            "segment_index": starting_index,
            "segment_start_time": None,
            "current_segment_path": None,
            "audio_pts": 0,
            "video_first_time": None,
            "video_ready": False,
            "audio_ready": False,
            "audio_failed": False,
            "stopped": False,
            "tasks": set(),
            "video_last_frame": None,
            "last_publication": None,
            "session_id": self.device_sessions.get(device_id),
            "discontinuity": True,
            "packet_start": None,
            "packet_end": None,
            "video_muxed": False,
        }

        # Start the muxer task
        task = asyncio.create_task(self._hls_muxer_task(device_id))
        self.hls_muxers[device_id]["tasks"].add(task)
        self.active_tasks.add(task)
        task.add_done_callback(self.active_tasks.discard)

        LOGGER.info(
            "Initialized HLS muxer for device {device_id} in {temp_dir}. "
            "Playlist: http://{host}:{port}/{device_id}/playlist.m3u8".format(
                host=self.hls_host,
                device_id=device_id,
                temp_dir=temp_dir,
                port=self.hls_port,
            )
        )

    async def _read_video_frames(self, device_id, track):
        """Read video frames and put them in the queue"""
        try:
            while True:
                frame = await track.recv()
                received_at = datetime.now()
                muxer = self.hls_muxers.get(device_id)
                if muxer is None:
                    return
                muxer["video_last_frame"] = _hls_time()
                if muxer.get("video_info") is None:
                    muxer["video_info"] = (frame.width, frame.height)
                    LOGGER.debug(f"First decoded HLS video frame for {device_id}: {frame.width}x{frame.height}")
                queue = muxer["video_queue"]
                if queue.full():
                    queue.get_nowait()
                    LOGGER.debug(f"Video queue full for {device_id}, dropping oldest frame")
                queue.put_nowait((frame, received_at))
                muxer["video_ready"] = True
        except MediaStreamError:
            muxer = self.hls_muxers.get(device_id)
            if muxer:
                muxer["stopped"] = True
            LOGGER.info("Video stream ended for device {}".format(device_id))
        except (av.FFmpegError, OSError, RuntimeError, ValueError) as e:
            LOGGER.error("Error reading video frames: {}".format(e))

    async def _read_audio_frames(self, device_id, track):
        """Read audio frames and put them in the queue"""
        LOGGER.info("[AUDIO] Audio track started for device {}".format(device_id))
        try:
            first_frame = True
            error_count = 0

            while True:
                try:
                    frame = await asyncio.wait_for(track.recv(), timeout=2.0)
                    received = time.monotonic()
                    error_count = 0  # Reset error counter on success

                    if first_frame:
                        LOGGER.info(
                            "[AUDIO] Receiving audio: {}, {}ch @ {}Hz".format(
                                frame.format.name,
                                frame.layout.channels,
                                frame.sample_rate,
                            )
                        )
                        first_frame = False

                    muxer = self.hls_muxers.get(device_id)
                    # Audio received before the first decoded video frame predates the HLS timeline.
                    if muxer and muxer["video_ready"]:
                        if muxer.get("audio_info") is None:
                            muxer["audio_info"] = (len(frame.layout.channels), frame.sample_rate)
                        try:
                            muxer["audio_queue"].put_nowait((frame, received))
                            muxer["audio_ready"] = True
                        except asyncio.QueueFull:
                            pass  # Drop frame silently if queue is full

                except asyncio.TimeoutError:
                    muxer = self.hls_muxers.get(device_id)
                    if muxer and muxer["video_ready"]:
                        error_count += 1
                        if error_count == 1:
                            LOGGER.warning("[AUDIO] No audio frames from camera for device {}".format(device_id))
                    await asyncio.sleep(0.5)

                except (MediaStreamError, OSError, RuntimeError, ValueError) as frame_error:
                    if isinstance(frame_error, MediaStreamError):
                        muxer = self.hls_muxers.get(device_id)
                        if muxer:
                            muxer["audio_failed"] = True
                        LOGGER.info("[AUDIO] Stream ended for device {}".format(device_id))
                        return
                    error_count += 1
                    # Log only every 100 errors to avoid spam
                    if error_count % 100 == 1:
                        LOGGER.warning(
                            "[AUDIO] Audio receive errors ({}x): {}".format(
                                error_count,
                                type(frame_error).__name__,
                            )
                        )
                    await asyncio.sleep(0.1)

                # If we hit many consecutive failures, mark audio_failed to avoid blocking video
                if error_count >= 200:
                    muxer = self.hls_muxers.get(device_id)
                    if muxer:
                        muxer["audio_failed"] = True
                    LOGGER.error(
                        "[AUDIO] Too many errors ({}), disabling audio for device {}".format(
                            error_count,
                            device_id,
                        )
                    )
                    return

        except (MediaStreamError, OSError, RuntimeError, ValueError) as e:
            if isinstance(e, MediaStreamError):
                muxer = self.hls_muxers.get(device_id)
                if muxer:
                    muxer["audio_failed"] = True
                LOGGER.info("[AUDIO] Stream ended for device {}".format(device_id))
                return
            LOGGER.error("[AUDIO] Fatal error in audio reader: {}".format(e))

    async def _hls_muxer_task(self, device_id):
        """Single task that muxes audio+video frames into HLS segments"""
        muxer = self.hls_muxers.get(device_id)
        if not muxer:
            return

        LOGGER.info("HLS muxer task started for device {}".format(device_id))

        try:
            wait_start = _hls_time()
            while not muxer["video_ready"]:
                if _hls_time() - wait_start >= HLS_TRACK_WAIT_SECONDS:
                    self._fail_hls_session(muxer, "video_stalled")
                    return
                await asyncio.sleep(0.1)

            first_frame = muxer["video_last_frame"]
            if first_frame is None:
                first_frame = _hls_time()
            wait_start = _hls_time()
            while not muxer["audio_ready"] and _hls_time() - wait_start < 1:
                await asyncio.sleep(0.1)

            LOGGER.info(
                "[TRACKS] Starting muxer - Video: {}, Audio: {}".format(
                    muxer["video_ready"],
                    muxer["audio_ready"],
                )
            )

            audio_no_stream_warns = 0

            while True:
                if muxer["stopped"]:
                    self._fail_hls_session(muxer, "video_receive_failed")
                    return
                current_time = _hls_time()
                if (
                    current_time - (muxer["video_last_frame"] or first_frame) >= HLS_VIDEO_TIMEOUT
                    or current_time - (muxer["last_publication"] or first_frame) >= HLS_VIDEO_TIMEOUT
                ):
                    self._fail_hls_session(muxer, "video_stalled")
                    return

                # Initialize segment if needed
                if muxer["container"] is None:
                    await self._create_hls_segment(device_id)
                    if muxer["container"] is None:
                        await asyncio.sleep(0.05)
                        continue

                # Check if we need to close current segment
                if (
                    muxer["segment_start_time"] is not None
                    and (current_time - muxer["segment_start_time"]) >= self.hls_segment_duration
                ):
                    await self._close_hls_segment(device_id)
                    continue

                # Try to get frames from queues
                video_frame = None
                video_received_at = None
                audio_frames = []

                try:
                    video_item = muxer["video_queue"].get_nowait()
                    if isinstance(video_item, tuple):
                        video_frame, video_received_at = video_item
                    else:
                        video_frame = video_item
                        video_received_at = datetime.now()
                except asyncio.QueueEmpty:
                    pass

                while True:
                    try:
                        audio_frames.append(muxer["audio_queue"].get_nowait())
                    except asyncio.QueueEmpty:
                        break

                # Process frames
                if video_frame and muxer["video_stream"]:
                    try:
                        if video_received_at:
                            video_frame = await asyncio.to_thread(_overlay_timestamp, video_frame, video_received_at)
                        # Wall-clock PTS: use actual elapsed time since first frame
                        if muxer.get("video_first_time") is None:
                            muxer["video_first_time"] = time.monotonic()
                        elapsed = time.monotonic() - muxer["video_first_time"]
                        video_frame.pts = int(elapsed * 90000)
                        # The timestamp overlay creates a frame without a time base.
                        video_frame.time_base = Fraction(1, 90000)
                        for packet in muxer["video_stream"].encode(video_frame):
                            self._mux_hls_packet(muxer, packet, is_video=True)
                    except (av.FFmpegError, OSError, RuntimeError, ValueError) as e:
                        LOGGER.warning("Error encoding video: {}".format(e))

                # Audio arrives more often than video, so drain every queued frame.
                for audio_frame, received_at in audio_frames:
                    if muxer.get("audio_failed"):
                        continue

                    if muxer["audio_stream"]:
                        try:
                            if muxer["video_first_time"] is not None:
                                # Keep the sample clock through jitter, but bound drift without rewinding PTS.
                                elapsed = received_at - muxer["video_first_time"]
                                expected_pts = int(elapsed * audio_frame.sample_rate)
                                tolerance = int(HLS_AUDIO_DRIFT_SECONDS * audio_frame.sample_rate)
                                if muxer["audio_pts"] < expected_pts - tolerance:
                                    muxer["audio_pts"] = expected_pts
                                elif muxer["audio_pts"] > expected_pts + tolerance:
                                    continue
                            audio_frame.time_base = Fraction(1, audio_frame.sample_rate)
                            audio_frame.pts = muxer["audio_pts"]
                            muxer["audio_pts"] = audio_frame.pts + (audio_frame.samples or 0)

                            packets = list(muxer["audio_stream"].encode(audio_frame))
                            if packets:
                                for packet in packets:
                                    self._mux_hls_packet(muxer, packet)
                                LOGGER.debug("[AUDIO] Encoded frame into {} packets".format(len(packets)))
                            else:
                                LOGGER.debug("[AUDIO] No packets produced")
                        except (av.FFmpegError, OSError, RuntimeError, ValueError) as e:
                            LOGGER.error("[AUDIO] Encoding error: {}".format(e), exc_info=True)
                    else:
                        audio_no_stream_warns += 1
                        if audio_no_stream_warns == 1 or audio_no_stream_warns % 200 == 0:
                            LOGGER.warning("[AUDIO] Frame available but no audio stream created yet")

                # Small sleep to prevent CPU spinning
                if not video_frame and not audio_frames:
                    await asyncio.sleep(0.001)

        except (av.FFmpegError, OSError, RuntimeError, ValueError) as e:
            LOGGER.error(f"Error in HLS muxer task for {device_id}: {e}")
            self._fail_hls_session(muxer, "hls_muxer_failed")

    def _fail_hls_session(self, muxer, reason):
        session_id = muxer["session_id"]
        if session_id is not None:
            # The failure path cancels and joins the muxer task.
            task = asyncio.create_task(self.fail_session(session_id, reason))
            self.active_tasks.add(task)
            task.add_done_callback(self.active_tasks.discard)

    async def _create_hls_segment(self, device_id):
        """Open a new segment with the available track parameters."""
        muxer = self.hls_muxers.get(device_id)
        if not muxer or muxer["video_info"] is None:
            return

        segment_index = muxer["segment_index"]
        segment_path = Path(muxer["temp_dir"]) / f"segment{segment_index}.ts"
        container = av.open(str(segment_path), "w", format="mpegts")
        # Give cleanup ownership as soon as the container opens.
        muxer["container"] = container
        muxer["current_segment_path"] = segment_path
        muxer["segment_index"] += 1
        self.device_segment_indices[device_id] = muxer["segment_index"]

        width, height = muxer["video_info"]
        fps = 30
        gop = int(self.hls_segment_duration * fps)
        video_stream = container.add_stream("libx264", rate=fps)
        video_stream.width = width
        video_stream.height = height
        video_stream.pix_fmt = "yuv420p"
        video_stream.time_base = Fraction(1, 90000)
        video_stream.codec_context.time_base = Fraction(1, 90000)
        video_stream.options = {
            "preset": "ultrafast",
            "tune": "zerolatency",
            "g": str(gop),
            "keyint": str(gop),
            "min-keyint": str(gop),
            "scenecut": "0",
            "bf": "0",
            "bframes": "0",
            "x264-params": f"keyint={gop}:min-keyint={gop}:scenecut=0:open-gop=0:force-idr=1:aud=1:force-cfr=1",
        }
        muxer["video_stream"] = video_stream

        if muxer["audio_ready"] and not muxer["audio_failed"] and muxer["audio_info"] is not None:
            num_channels, sample_rate = muxer["audio_info"]
            try:
                audio_stream = container.add_stream("aac", rate=sample_rate)
            except av.FFmpegError, OSError, RuntimeError, ValueError:
                try:
                    audio_stream = container.add_stream("libmp3lame", rate=sample_rate)
                except (av.FFmpegError, OSError, RuntimeError, ValueError) as e:
                    LOGGER.warning(f"Unable to create HLS audio stream: {e}")
                    muxer["audio_failed"] = True
            if not muxer["audio_failed"]:
                audio_stream.layout = "mono" if num_channels == 1 else "stereo"
                audio_stream.time_base = Fraction(1, sample_rate)
                muxer["audio_stream"] = audio_stream

        muxer["segment_start_time"] = _hls_time()
        muxer["packet_start"] = None
        muxer["packet_end"] = None
        muxer["video_muxed"] = False

    @staticmethod
    def _mux_hls_packet(muxer, packet, *, is_video=False):
        muxer["container"].mux(packet)
        if is_video:
            muxer["video_muxed"] = True
        if packet.pts is None or packet.time_base is None:
            return
        start = packet.pts * packet.time_base
        duration = packet.duration * packet.time_base
        if not duration and is_video:
            duration = 1 / packet.stream.average_rate
        end = start + duration
        first, last = muxer["packet_start"], muxer["packet_end"]
        muxer["packet_start"] = start if first is None else min(first, start)
        muxer["packet_end"] = end if last is None else max(last, end)

    async def _close_hls_segment(self, device_id):
        """Finalize one segment and publish it only if it contains usable video."""
        muxer = self.hls_muxers.get(device_id)
        if not muxer or muxer["container"] is None:
            return
        container = muxer["container"]
        path = muxer["current_segment_path"]
        try:
            tracks = []
            try:
                for kind in ("video", "audio"):
                    stream = muxer[f"{kind}_stream"]
                    if stream is not None:
                        tracks.append(stream.codec_context.name)
                        for packet in stream.encode(None):
                            self._mux_hls_packet(muxer, packet, is_video=kind == "video")
            finally:
                container.close()

            if not muxer["video_muxed"] or muxer["packet_start"] is None:
                muxer["discontinuity"] = True
                return

            duration = float(muxer["packet_end"] - muxer["packet_start"])
            serialized_duration = float(f"{duration:.3f}")
            if not 0 < serialized_duration < HLS_TARGET_DURATION + 0.5:
                LOGGER.warning(f"Rejecting HLS segment with duration {duration:.3f}s for {device_id}")
                muxer["discontinuity"] = True
                return
            data = path.read_bytes()
            if not data:
                muxer["discontinuity"] = True
                return
            self.hls_cache.publish(device_id, path.name, data, duration, tuple(tracks), muxer["discontinuity"])
            muxer["discontinuity"] = False
            muxer["last_publication"] = _hls_time()
            self._notify_video_received(device_id)
        finally:
            muxer["container"] = muxer["video_stream"] = muxer["audio_stream"] = None
            muxer["segment_start_time"] = muxer["current_segment_path"] = None
            path.unlink(missing_ok=True)
