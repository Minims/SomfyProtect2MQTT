"""WebRTC Handler for Somfy Protect Cameras"""

import asyncio
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
from datetime import datetime
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from typing import Optional

import aioice.ice

# Suppress ffmpeg/libav warnings at C library level
import av
import ifaddr
from aiortc import AudioStreamTrack, RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError
from aiortc.sdp import candidate_from_sdp
from business.mqtt import publish_snapshot_bytes
from PIL import ImageDraw, ImageFont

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


class HLSHandler(BaseHTTPRequestHandler):
    """Serve HLS playlists and segments from memory."""

    handler: Optional["WebRTCHandler"] = None

    def log_message(self, *args, **_kwargs):
        """Suppress default HTTP server logs."""
        return

    def do_GET(self):
        """Handle playlist and segment requests."""
        return self._do_get()

    def _do_get(self):
        """Handle playlist and segment requests."""
        handler = self.__class__.handler
        if handler is None:
            self.send_error(404)
            return
        path_parts = self.path.strip("/").split("/")
        if len(path_parts) < 2:
            self.send_error(404)
            return
        device_id = path_parts[0]
        filename = path_parts[1]
        if device_id not in handler.hls_segments:
            self.send_error(404)
            return
        segments = handler.hls_segments[device_id]
        if filename == "playlist.m3u8":
            playlist = segments.get("playlist", b"")
            if not playlist:
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.send_header("Retry-After", "1")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(playlist)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.end_headers()
            self.wfile.write(playlist)
            return
        if filename.endswith(".ts"):
            segment = segments.get(filename)
            if segment is not None:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Content-Length", str(len(segment)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(segment)
            else:
                self.send_error(404)
            return
        self.send_error(404)


class ReusableHTTPServer(HTTPServer):
    """HTTP server that can rebind quickly after shutdown."""

    allow_reuse_address = True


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
            on_video_received: Optional callback invoked with session_id once video is received
        """
        self.mqtt_client = mqtt_client
        self.mqtt_config = mqtt_config
        self.send_websocket = send_websocket_callback
        self.streaming_config = streaming_config
        self.webrtc_ip = webrtc_ip
        self._on_video_received = on_video_received
        self._notified_video_sessions = set()
        self.__class__._instances.add(self)
        self.peer_connections = {}
        self.device_sessions = {}
        self._offer_locks = {}
        self._offer_tasks = {}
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
        self.hls_segments = {}  # Store HLS segments and playlists per device_id
        self.device_segment_indices = {}  # Persistent segment index per device across reconnections
        self.hls_server = None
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

    async def handle_offer(self, message: dict) -> None:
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
        if session_id in self._offer_tasks:
            return
        self._offer_tasks[session_id] = asyncio.current_task()
        self._pending_candidates[session_id] = []
        lock = self._offer_locks.setdefault(device_id, asyncio.Lock())
        try:
            async with lock:
                await self._handle_offer(message)
        except asyncio.CancelledError, OSError, ValueError, RuntimeError:
            await self.close_session(session_id)
            raise
        finally:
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
                LOGGER.info("H264 fmtp line: {}".format(line))
                if "profile-level-id" not in line:
                    # Only add a default when the camera omits it entirely
                    line = line.rstrip() + ";profile-level-id=42e01f"
                    LOGGER.info("Added default profile-level-id: {}".format(line))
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
        for candidate in self._pending_candidates.pop(session_id, []):
            await self.add_remote_candidate(session_id, candidate)

        # Add audio track - silence for MQTT, nothing for go2rtc (let it auto-negotiate)
        if self.streaming_config != "go2rtc":
            pc.addTrack(SilenceAudioTrack())
            LOGGER.info("[SDP] Added silence audio track (streaming_config={})".format(self.streaming_config))
        else:
            LOGGER.info("[SDP] No audio track added - go2rtc will receive only")

        # Create answer
        answer = await pc.createAnswer()

        # Modify SDP to use passive DTLS setup
        modified_sdp = answer.sdp.replace("a=setup:active", "a=setup:passive")
        answer = RTCSessionDescription(sdp=modified_sdp, type=answer.type)

        await pc.setLocalDescription(answer)

        # Wait for ICE gathering
        await self._wait_for_ice_gathering(pc)

        # Send answer and candidates
        await self._send_answer_and_candidates(pc, session_id)

    def _setup_event_handlers(self, pc, session_id, site_id, device_id):
        """Setup event handlers for peer connection"""

        @pc.on("iceconnectionstatechange")
        async def on_iceconnectionstatechange():
            LOGGER.info("ICE connection state is {}".format(pc.iceConnectionState))
            if pc.iceConnectionState == "failed":
                LOGGER.error("ICE connection failed")
                await self.close_session(session_id)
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
                await self.close_session(session_id)

        @pc.on("icecandidate")
        async def on_icecandidate(candidate):
            if candidate:
                LOGGER.info("New local ICE candidate generated: {}".format(candidate.candidate))
                self._send_ice_candidate(candidate, session_id)
            else:
                LOGGER.info("All local ICE candidates have been generated (end-of-candidates)")

        @pc.on("track")
        async def on_track(track):
            if self.device_sessions.get(device_id) != session_id:
                return
            LOGGER.info("[TRACK] Received {} track (id={})".format(track.kind, track.id))
            if track.kind == "video":
                if self.streaming_config == "mqtt":
                    LOGGER.info("Video track started, processing frames and publishing to MQTT")
                    topic = (
                        f"{self.mqtt_config.get('topic_prefix', 'somfyProtect2mqtt')}/{site_id}/{device_id}/snapshot"
                    )
                    frame_skip_counter = 0
                    try:
                        while True:
                            try:
                                frame = await track.recv()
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
                                    self._notify_video_received(device_id)
                                    LOGGER.debug("Published frame to MQTT topic: {}".format(topic))
                                    frame_skip_counter = 0
                                except (OSError, ValueError, RuntimeError) as e:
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

                            except (OSError, ValueError, RuntimeError) as e:
                                LOGGER.error("Error receiving video frame: {}".format(e))
                                await asyncio.sleep(0.1)

                    except (OSError, ValueError, RuntimeError) as e:
                        LOGGER.error("Error receiving video frames: {}".format(e))

                elif self.streaming_config == "go2rtc":
                    LOGGER.info("Video track started, streaming HLS for go2rtc")

                    # Start HLS HTTP server if not already running
                    if self.hls_server is None:
                        self._start_hls_server(device_id)

                    # Initialize HLS muxer for this device
                    if device_id not in self.hls_muxers:
                        self._init_hls_muxer(device_id)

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
                    # Initialize HLS muxer if not exists
                    if device_id not in self.hls_muxers:
                        LOGGER.info("[AUDIO] Creating new muxer for device {}".format(device_id))
                        self._init_hls_muxer(device_id)
                    else:
                        LOGGER.info("[AUDIO] Using existing muxer for device {}".format(device_id))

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
                if pc.iceConnectionState in ["connected", "completed"]:
                    LOGGER.info("ICE connection successful!")
                    return
            if pc.iceConnectionState in ["new", "checking"]:
                LOGGER.warning(
                    "ICE connection timeout - state stuck at {}, closing connection".format(pc.iceConnectionState)
                )
                await pc.close()

        task = asyncio.create_task(check_ice_connection_state())
        self.active_tasks.add(task)
        task.add_done_callback(self.active_tasks.discard)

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
        self.send_websocket(response)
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
                    self.send_websocket(candidate_msg)
                    LOGGER.info(
                        "Sent ICE candidate for mid={}: {}...".format(
                            current_mid,
                            candidate_str[:50],
                        )
                    )

        LOGGER.info("All ICE candidates sent via trickle ICE")

    def _send_ice_candidate(self, candidate, session_id):
        """Send ICE candidate via WebSocket"""
        message = {
            "key": "video.webrtc.candidate",
            "session_id": session_id,
            "candidate": {
                "sdpMid": candidate.sdpMid,
                "sdpMLineIndex": candidate.sdpMLineIndex,
                "sdp": candidate.candidate,
            },
            "forward": True,
        }
        self.send_websocket(message)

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

        if session_id in self._pending_candidates:
            self._pending_candidates[session_id].append(candidate_data)
            return
        pc = self.peer_connections.get(session_id)
        if not pc:
            LOGGER.warning("No peer connection found for session {}".format(session_id))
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
        """Notify the WebSocket layer once playable video is observed for a session."""
        if not self._on_video_received:
            return
        session_id = self.device_sessions.get(device_id)
        if session_id and session_id not in self._notified_video_sessions:
            self._notified_video_sessions.add(session_id)
            self._on_video_received(session_id)

    @staticmethod
    async def _send_pli_to_video_receivers(video_receivers) -> bool:
        """Send a PLI for every video SSRC available on the given receivers."""
        sent = False
        for receiver in video_receivers:
            for source in receiver.getSynchronizationSources():
                try:
                    await receiver._send_rtcp_pli(source.source)  # pylint: disable=protected-access
                    sent = True
                except Exception as e:  # pylint: disable=broad-exception-caught
                    LOGGER.debug("PLI send skipped: {}".format(e))
        return sent

    @classmethod
    async def _request_keyframe(cls, pc) -> None:
        """Wait briefly for a video SSRC and send a PLI once available."""
        deadline = time.monotonic() + PLI_WAIT_SECONDS
        while True:
            if getattr(pc, "connectionState", None) in ("closed", "failed"):
                return
            video_receivers = [t.receiver for t in pc.getTransceivers() if t.kind == "video"]
            if not video_receivers:
                return
            if await cls._send_pli_to_video_receivers(video_receivers):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                LOGGER.debug("Timed out waiting for video SSRC before sending PLI")
                return
            await asyncio.sleep(min(PLI_POLL_INTERVAL, remaining))

    async def close_session(self, session_id):
        """
        Close WebRTC session and cleanup

        Args:
            session_id: WebRTC session ID
        """
        offer_task = self._offer_tasks.pop(session_id, None)
        if offer_task is not None and offer_task is not asyncio.current_task():
            offer_task.cancel()
            await asyncio.gather(offer_task, return_exceptions=True)
        self._pending_candidates.pop(session_id, None)
        self._notified_video_sessions.discard(session_id)
        pc = self.peer_connections.pop(session_id, None)
        self.turn_configs.pop(session_id, None)
        for device_id, current_session in list(self.device_sessions.items()):
            if current_session == session_id:
                self.device_sessions.pop(device_id, None)
                await self._reset_hls_muxer(device_id)
        if pc is not None:
            await pc.close()
            LOGGER.info(f"Closed and removed peer connection for session {session_id}")

    async def cleanup(self):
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
        if hasattr(self, "_notified_video_sessions"):
            self._notified_video_sessions.clear()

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

        # Clear HLS resources (close open containers and remove temp dirs)
        if hasattr(self, "hls_muxers"):
            for dev_id, muxer_data in self.hls_muxers.items():
                # Close any open PyAV container
                container = muxer_data.get("container")
                if container is not None:
                    try:
                        container.close()
                        LOGGER.debug("Closed open container for device {}".format(dev_id))
                    except (OSError, RuntimeError, ValueError) as e:
                        LOGGER.debug("Error closing container for device {}: {}".format(dev_id, e))
                # Remove temp directory
                temp_dir = muxer_data.get("temp_dir")
                if temp_dir and os.path.isdir(temp_dir):
                    try:
                        shutil.rmtree(temp_dir)
                        LOGGER.debug("Removed temp dir {}".format(temp_dir))
                    except OSError as e:
                        LOGGER.debug("Error removing temp dir {}: {}".format(temp_dir, e))
            self.hls_muxers.clear()
        if hasattr(self, "hls_segments"):
            self.hls_segments.clear()

        # Stop HLS server if running
        if hasattr(self, "hls_server") and self.hls_server:
            try:
                self.hls_server.shutdown()
                self.hls_server.server_close()
                self.hls_server = None
                LOGGER.info("HLS server stopped")
            except (OSError, RuntimeError) as e:
                LOGGER.error("Error stopping HLS server: {}".format(e))

        LOGGER.info("WebRTC handler cleanup completed")

    def _start_hls_server(self, device_id=None):
        """Start HTTP server for HLS streaming"""
        HLSHandler.handler = self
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
            server = ReusableHTTPServer((self.hls_host, self.hls_port), HLSHandler)
        except OSError as e:
            LOGGER.error("Unable to start HLS HTTP server on {}:{}: {}".format(self.hls_host, self.hls_port, e))
            raise
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.hls_server = server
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
        """Stop device tasks and release their temporary HLS files.

        hls_segments is intentionally left intact so the HTTP server can
        still serve any in-flight playlist or segment requests until the
        next session overwrites it via _init_hls_muxer.
        """
        muxer = self.hls_muxers.pop(device_id, None)
        if muxer is None:
            return
        for task in muxer["tasks"]:
            task.cancel()
        await asyncio.gather(*muxer["tasks"], return_exceptions=True)
        container = muxer.get("container")
        if container is not None:
            try:
                container.close()
            except (OSError, RuntimeError, ValueError) as e:
                LOGGER.warning(f"Unable to close HLS container for {device_id}: {e}")
        try:
            shutil.rmtree(muxer["temp_dir"])
        except OSError as e:
            LOGGER.warning(f"Unable to remove HLS files for {device_id}: {e}")

    def _init_hls_muxer(self, device_id):
        """Initialize HLS muxer for a device"""
        # Create temporary directory for HLS segments
        temp_dir = tempfile.mkdtemp(prefix=f"hls_{device_id}_")
        # Overwrite any stale segments from a previous session immediately
        # so the HTTP server does not serve old data for the new session.
        self.hls_segments[device_id] = {
            "playlist": b"",
        }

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
            "frame_count": 0,
            "audio_pts": 0,
            "video_pts": 0,
            "video_first_time": None,
            "video_ready": False,
            "audio_ready": False,
            "audio_failed": False,
            "stopped": False,
            "tasks": set(),
            "no_frame_retries": 0,
            "segments": [],
            "segment_durations": {},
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
                try:
                    muxer = self.hls_muxers.get(device_id)
                    if muxer:
                        if muxer.get("video_info") is None:
                            muxer["video_info"] = (frame.width, frame.height)
                        muxer["video_queue"].put_nowait((frame, received_at))
                        muxer["video_ready"] = True
                except asyncio.QueueFull:
                    LOGGER.debug("Video queue full for {}, dropping frame".format(device_id))
        except MediaStreamError:
            muxer = self.hls_muxers.get(device_id)
            if muxer:
                muxer["stopped"] = True
            LOGGER.info("Video stream ended for device {}".format(device_id))
        except (OSError, RuntimeError, ValueError) as e:
            LOGGER.error("Error reading video frames: {}".format(e))

    async def _read_audio_frames(self, device_id, track):
        """Read audio frames and put them in the queue"""
        LOGGER.info("[AUDIO] Audio track started for device {}".format(device_id))
        try:
            first_frame = True
            audio_frame_count = 0
            error_count = 0

            while True:
                try:
                    frame = await asyncio.wait_for(track.recv(), timeout=2.0)
                    audio_frame_count += 1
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
                            muxer["audio_queue"].put_nowait(frame)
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
            # Wait for video track to arrive (mandatory) and audio (best effort)
            wait_start = time.time()
            while not muxer["video_ready"]:
                elapsed = time.time() - wait_start
                if elapsed > HLS_TRACK_WAIT_SECONDS:
                    LOGGER.error("[TRACKS] Timeout waiting for video track (>{:.1f}s), aborting muxer".format(elapsed))
                    session_id = self.device_sessions.get(device_id)
                    if session_id:
                        # Separate task: close_session cancels this muxer task and awaits it
                        task = asyncio.create_task(self.close_session(session_id))
                        self.active_tasks.add(task)
                        task.add_done_callback(self.active_tasks.discard)
                    return
                await asyncio.sleep(0.1)

            # Give audio up to 1s but continue without it if absent
            wait_start = time.time()
            while not muxer["audio_ready"] and (time.time() - wait_start) < 1:
                await asyncio.sleep(0.1)

            LOGGER.info(
                "[TRACKS] Starting muxer - Video: {}, Audio: {}".format(
                    muxer["video_ready"],
                    muxer["audio_ready"],
                )
            )

            audio_no_stream_warns = 0

            while True:
                if muxer.get("stopped"):
                    return
                current_time = time.time()

                # Initialize segment if needed
                if muxer["container"] is None:
                    await self._create_hls_segment(device_id)
                    if muxer["container"] is None:
                        await asyncio.sleep(0.05)
                        continue

                # Check if we need to close current segment
                if (
                    muxer["segment_start_time"]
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
                            muxer["video_pts"] = 0
                        elapsed = time.monotonic() - muxer["video_first_time"]
                        video_frame.pts = int(elapsed * 90000)
                        # The timestamp overlay creates a frame without a time base.
                        video_frame.time_base = Fraction(1, 90000)
                        muxer["video_pts"] = video_frame.pts
                        for packet in muxer["video_stream"].encode(video_frame):
                            muxer["container"].mux(packet)
                        muxer["frame_count"] += 1
                    except (OSError, RuntimeError, ValueError) as e:
                        LOGGER.warning("Error encoding video: {}".format(e))

                # Audio arrives more often than video, so drain every queued frame.
                for audio_frame in audio_frames:
                    if muxer.get("audio_failed"):
                        continue

                    if muxer["audio_stream"]:
                        try:
                            # Reformat audio if needed
                            if audio_frame.format.name != "s16":
                                LOGGER.debug("[AUDIO] Reformatting from {} to s16".format(audio_frame.format.name))
                                audio_frame = audio_frame.reformat(format="s16")

                            audio_frame.pts = muxer.get("audio_pts", 0)
                            muxer["audio_pts"] = audio_frame.pts + (audio_frame.samples or 0)

                            packets = list(muxer["audio_stream"].encode(audio_frame))
                            if packets:
                                for packet in packets:
                                    muxer["container"].mux(packet)
                                LOGGER.debug("[AUDIO] Encoded frame into {} packets".format(len(packets)))
                            else:
                                LOGGER.debug("[AUDIO] No packets produced")
                        except (OSError, RuntimeError, ValueError) as e:
                            LOGGER.error("[AUDIO] Encoding error: {}".format(e), exc_info=True)
                    else:
                        audio_no_stream_warns += 1
                        if audio_no_stream_warns == 1 or audio_no_stream_warns % 200 == 0:
                            LOGGER.warning("[AUDIO] Frame available but no audio stream created yet")

                # Small sleep to prevent CPU spinning
                if not video_frame and not audio_frames:
                    await asyncio.sleep(0.001)

        except (OSError, RuntimeError, ValueError) as e:
            LOGGER.error("Error in HLS muxer task: {}".format(e))
            LOGGER.exception("Details:")

    async def _create_hls_segment(self, device_id):
        """Create a new HLS segment"""
        muxer = self.hls_muxers.get(device_id)
        if not muxer:
            return

        segment_index = muxer["segment_index"]
        segment_filename = f"segment{segment_index}.ts"
        segment_path = f"{muxer['temp_dir']}/{segment_filename}"

        # Create container
        container = av.open(segment_path, "w", format="mpegts")

        # Add video stream if ready
        if muxer["video_ready"]:
            try:
                width = height = None
                if muxer.get("video_info") is not None:
                    width, height = muxer["video_info"]

                if width is None:
                    # Wait up to 0.2 seconds for a video frame to get correct dimensions
                    video_frame = None
                    wait_count = 0
                    while wait_count < 40 and not video_frame:
                        try:
                            video_item = muxer["video_queue"].get_nowait()
                            if isinstance(video_item, tuple):
                                video_frame, _ = video_item
                            else:
                                video_frame = video_item
                        except asyncio.QueueEmpty:
                            await asyncio.sleep(0.005)
                            wait_count += 1

                    if not video_frame:
                        LOGGER.warning("Video ready but no frame available to start segment; retrying later")
                        container.close()
                        muxer["no_frame_retries"] += 1
                        muxer["container"] = None
                        await asyncio.sleep(min(0.5, 0.05 * muxer["no_frame_retries"]))
                        return
                    muxer["no_frame_retries"] = 0

                    width = video_frame.width
                    height = video_frame.height
                    muxer["video_info"] = (width, height)
                    # Put the frame back in the queue (safe: we just removed one)
                    try:
                        muxer["video_queue"].put_nowait(video_frame)
                    except asyncio.QueueFull:
                        LOGGER.debug("[VIDEO] Queue full when returning peeked frame, frame will be skipped")

                # Force a stable framerate to avoid mis-detected 120fps and segment glitches
                fps = 30
                gop = int(self.hls_segment_duration * fps)
                LOGGER.debug(
                    "[VIDEO] Creating video stream {}x{} @ {:.2f}fps (gop={})".format(
                        width,
                        height,
                        fps,
                        gop,
                    )
                )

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
                    "x264-params": (
                        f"keyint={gop}:min-keyint={gop}:scenecut=0:open-gop=0:force-idr=1:aud=1:force-cfr=1"
                    ),
                }
                muxer["video_stream"] = video_stream
            except (OSError, RuntimeError, ValueError) as e:
                LOGGER.warning("Error adding video stream: {}".format(e))
                try:
                    container.close()
                except OSError, RuntimeError:
                    pass
                muxer["container"] = None
                return

        # Add audio stream if ready and not previously failed
        if muxer["audio_ready"] and not muxer.get("audio_failed"):
            try:
                num_channels = sample_rate = None
                if muxer.get("audio_info") is not None:
                    num_channels, sample_rate = muxer["audio_info"]

                if num_channels is None:
                    # Wait up to 1 second for an audio frame to get correct parameters
                    audio_frame = None
                    wait_count = 0
                    while wait_count < 100 and not audio_frame:
                        try:
                            audio_frame = muxer["audio_queue"].get_nowait()
                        except asyncio.QueueEmpty:
                            await asyncio.sleep(0.01)
                            wait_count += 1

                    if audio_frame:
                        num_channels = len(audio_frame.layout.channels)
                        sample_rate = audio_frame.sample_rate
                        muxer["audio_info"] = (num_channels, sample_rate)
                        try:
                            muxer["audio_queue"].put_nowait(audio_frame)
                        except asyncio.QueueFull:
                            LOGGER.debug("[AUDIO] Queue full when returning peeked frame, frame will be skipped")

                if num_channels is not None:
                    LOGGER.debug(
                        "[AUDIO] Creating audio stream: {}ch @ {}Hz".format(
                            num_channels,
                            sample_rate,
                        )
                    )

                    try:
                        audio_stream = container.add_stream("aac", rate=sample_rate)
                        audio_stream.layout = "mono" if num_channels == 1 else "stereo"
                        audio_stream.time_base = Fraction(1, sample_rate)
                        muxer["audio_stream"] = audio_stream
                    except OSError, RuntimeError, ValueError:
                        # Fallback to MP3 if AAC fails
                        try:
                            audio_stream = container.add_stream("libmp3lame", rate=sample_rate)
                            audio_stream.layout = "mono" if num_channels == 1 else "stereo"
                            audio_stream.time_base = Fraction(1, sample_rate)
                            muxer["audio_stream"] = audio_stream
                            LOGGER.info("[AUDIO] Using MP3 codec (AAC unavailable)")
                        except (OSError, RuntimeError, ValueError) as e:
                            LOGGER.error("[AUDIO] Failed to create audio stream: {}".format(e))
                            muxer["audio_stream"] = None
                            muxer["audio_failed"] = True
            except (OSError, RuntimeError, ValueError) as e:
                LOGGER.error("[AUDIO] Error adding audio stream: {}".format(e))
                muxer["audio_failed"] = True

        muxer["container"] = container
        muxer["current_segment_path"] = segment_path
        muxer["segment_start_time"] = time.time()
        muxer["segment_index"] += 1
        self.device_segment_indices[device_id] = muxer["segment_index"]
        muxer["frame_count"] = 0

    async def _close_hls_segment(self, device_id):
        """Close current HLS segment and update playlist"""
        muxer = self.hls_muxers.get(device_id)
        if not muxer or not muxer["container"]:
            return

        try:
            # Flush encoders
            if muxer["video_stream"]:
                video_packets = list(muxer["video_stream"].encode(None))
                for packet in video_packets:
                    muxer["container"].mux(packet)
                LOGGER.debug("[VIDEO] Flushed {} packets".format(len(video_packets)))

            if muxer["audio_stream"]:
                audio_packets = list(muxer["audio_stream"].encode(None))
                for packet in audio_packets:
                    muxer["container"].mux(packet)

            # Close container
            muxer["container"].close()

            # Debug segment stats to trace freezes
            LOGGER.debug(
                "[HLS] Closed segment {} with {} video frames".format(
                    muxer["segment_index"] - 1,
                    muxer["frame_count"],
                )
            )

            segment_index = muxer["segment_index"] - 1
            segment_filename = f"segment{segment_index}.ts"
            segment_path = f"{muxer['temp_dir']}/{segment_filename}"
            # Compute actual segment duration from wall-clock time
            actual_duration = (
                time.time() - muxer["segment_start_time"] if muxer["segment_start_time"] else self.hls_segment_duration
            )
            if os.path.exists(segment_path):
                with open(segment_path, "rb") as f:
                    segment_data = f.read()
                    if len(segment_data) > 0:
                        self.hls_segments[device_id][segment_filename] = segment_data
                        muxer["segments"].append(segment_filename)
                        muxer["segment_durations"][segment_filename] = actual_duration
                        if muxer["frame_count"] > 0:
                            self._notify_video_received(device_id)

            # Update playlist
            self._update_hls_playlist(device_id)

            # Reset for next segment
            muxer["container"] = None
            muxer["video_stream"] = None
            muxer["audio_stream"] = None
            muxer["segment_start_time"] = None

        except (OSError, RuntimeError, ValueError) as e:
            LOGGER.error("Error closing HLS segment: {}".format(e))

    def _update_hls_playlist(self, device_id):
        """Update HLS playlist for a device"""
        muxer = self.hls_muxers.get(device_id)
        if not muxer:
            return

        # Keep only last 8 segments in memory (short window to reduce latency)
        max_segments = 8
        segments = muxer.get("segments", [])
        segment_durations = muxer.get("segment_durations", {})
        if len(segments) > max_segments:
            drop_count = len(segments) - max_segments
            for _ in range(drop_count):
                old_segment = segments.pop(0)
                old_segment_path = f"{muxer['temp_dir']}/{old_segment}"
                if old_segment in self.hls_segments[device_id]:
                    del self.hls_segments[device_id][old_segment]
                segment_durations.pop(old_segment, None)
                if os.path.exists(old_segment_path):
                    try:
                        os.remove(old_segment_path)
                    except OSError as e:
                        LOGGER.debug("Unable to remove old segment {}: {}".format(old_segment_path, e))

        segment_index = muxer["segment_index"]
        start_index = max(0, segment_index - len(segments))

        # Compute accurate target duration (must be >= every EXTINF, rounded up)
        max_duration = self.hls_segment_duration
        for segment_filename in segments:
            dur = segment_durations.get(segment_filename, self.hls_segment_duration)
            max_duration = max(max_duration, dur)
        target_duration = max(1, int(math.ceil(max_duration)))

        # Build playlist for live sliding-window streaming (no PLAYLIST-TYPE tag)
        playlist = "#EXTM3U\n"
        playlist += "#EXT-X-VERSION:3\n"
        playlist += "#EXT-X-INDEPENDENT-SEGMENTS\n"
        playlist += f"#EXT-X-TARGETDURATION:{target_duration}\n"
        playlist += f"#EXT-X-MEDIA-SEQUENCE:{start_index}\n"

        segment_count = 0
        for segment_filename in segments:
            if segment_filename in self.hls_segments[device_id]:
                dur = segment_durations.get(segment_filename, self.hls_segment_duration)
                playlist += f"#EXTINF:{dur:.3f},\n"
                playlist += f"{segment_filename}\n"
                segment_count += 1

        self.hls_segments[device_id]["playlist"] = playlist.encode("utf-8")
        LOGGER.debug("Updated playlist for {} with {} segments".format(device_id, segment_count))

        muxer["segments"] = segments
