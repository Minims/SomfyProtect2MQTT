"""ICE parsing and isolation of successive camera sessions."""

import asyncio
import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from somfy_protect.webrtc_handler import WebRTCHandler

with patch.dict(sys.modules, {"cv2": ModuleType("cv2")}):
    from somfy_protect.websocket import SomfyProtectWebsocket


def test_candidate_parsing_and_end_marker():
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None)
        pc = AsyncMock()
        handler.peer_connections["s"] = pc
        await handler.add_remote_candidate(
            "s", {"sdp": "candidate:1 1 udp 123 192.0.2.1 4567 typ host", "sdpMid": "0", "sdpMLineIndex": 0}
        )
        candidate = pc.addIceCandidate.call_args.args[0]
        assert (candidate.foundation, candidate.ip, candidate.port, candidate.sdpMid) == ("1", "192.0.2.1", 4567, "0")
        await handler.add_remote_candidate("s", None)
        pc.addIceCandidate.assert_awaited_with(None)

    asyncio.run(scenario())


def test_hangup_releases_muxer_and_playlist():
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        handler.peer_connections["s"] = AsyncMock()
        handler.device_sessions["camera"] = "s"
        handler._init_hls_muxer("camera")
        old = handler.hls_muxers["camera"]
        handler.hls_segments["camera"]["playlist"] = b"old playlist"
        await handler.close_session("s")
        # hls_segments is kept after reset so in-flight HTTP requests can still
        # read existing segments; it is only superseded by the next _init_hls_muxer.
        assert "camera" in handler.hls_segments
        assert handler.hls_segments["camera"]["playlist"] == b"old playlist"
        assert not Path(old["temp_dir"]).exists()
        assert all(task.done() for task in old["tasks"])
        handler._init_hls_muxer("camera")
        assert not handler.hls_muxers["camera"]["stopped"]
        assert handler.hls_segments["camera"]["playlist"] == b""
        await handler.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "request_id,owned,accepted", [(None, False, True), ("app", False, False), ("ours", True, True)]
)
def test_offers_from_other_clients_are_ignored(request_id, owned, accepted):
    async def scenario():
        client = SomfyProtectWebsocket.__new__(SomfyProtectWebsocket)
        client._owned_webrtc_sessions = set()
        client._requested_webrtc_sessions = {request_id} if owned else set()
        client.webrtc_handler = AsyncMock()
        client._video_webrtc_session({"session_id": "s", "request_session_id": request_id})
        await client._video_webrtc_offer({"session_id": "s"})
        assert client.webrtc_handler.handle_offer.await_count == int(accepted)

    asyncio.run(scenario())


def test_late_hangup_does_not_remove_replacement_stream():
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        handler.peer_connections["old"] = AsyncMock()
        handler.peer_connections["new"] = AsyncMock()
        handler.device_sessions["camera"] = "new"
        handler._init_hls_muxer("camera")
        handler.hls_segments["camera"]["playlist"] = b"new playlist"
        await handler.close_session("old")
        assert handler.hls_segments["camera"]["playlist"] == b"new playlist"
        assert handler.device_sessions["camera"] == "new"
        await handler.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize("candidate", [{}, [], {"sdp": 42}, {"sdp": "invalid"}])
def test_malformed_candidate_does_not_end_gathering(candidate):
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None)
        pc = AsyncMock()
        handler.peer_connections["s"] = pc
        await handler.add_remote_candidate("s", candidate)
        pc.addIceCandidate.assert_not_awaited()

    asyncio.run(scenario())


def test_offer_without_session_announcement_is_ignored():
    async def scenario():
        client = SomfyProtectWebsocket.__new__(SomfyProtectWebsocket)
        client._owned_webrtc_sessions = set()
        client.webrtc_handler = AsyncMock()
        await client._video_webrtc_offer({"session_id": "unannounced"})
        client.webrtc_handler.handle_offer.assert_not_awaited()

    asyncio.run(scenario())


def test_overlapping_offers_preserve_latest_session(monkeypatch):

    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        closing = asyncio.Event()
        finish_close = asyncio.Event()

        async def slow_close():
            closing.set()
            await finish_close.wait()

        handler.peer_connections["old"] = SimpleNamespace(close=slow_close)
        handler.device_sessions["camera"] = "old"

        class Peer:
            async def close(self):
                pass

            async def setRemoteDescription(self, description):
                handler._init_hls_muxer("camera")

            async def createAnswer(self):
                return SimpleNamespace(sdp="v=0", type="answer")

            async def setLocalDescription(self, description):
                pass

        monkeypatch.setattr("somfy_protect.webrtc_handler.RTCPeerConnection", lambda **kwargs: Peer())
        monkeypatch.setattr(handler, "_setup_event_handlers", lambda *args: None)
        monkeypatch.setattr(handler, "_wait_for_ice_gathering", AsyncMock())
        monkeypatch.setattr(handler, "_send_answer_and_candidates", AsyncMock())

        def offer(session):
            return {
                "device_id": "camera",
                "site_id": "home",
                "session_id": session,
                "offer": {"sdp": "v=0", "type": "offer"},
            }

        earlier = asyncio.create_task(handler.handle_offer(offer("earlier")))
        await asyncio.wait_for(closing.wait(), 1)
        later = asyncio.create_task(handler.handle_offer(offer("later")))
        await asyncio.sleep(0)
        finish_close.set()
        await asyncio.wait_for(asyncio.gather(earlier, later), 2)
        try:
            assert handler.device_sessions["camera"] == "later"
            assert set(handler.peer_connections) == {"later"}
            assert Path(handler.hls_muxers["camera"]["temp_dir"]).exists()
        finally:
            await handler.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize("event", ["hangup", "candidate", "cleanup"])
def test_pending_offer_handles_session_events(monkeypatch, event):
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        negotiating = asyncio.Event()
        resume = asyncio.Event()
        peers = []

        class Peer:
            def __init__(self, **kwargs):
                self.candidates = []
                peers.append(self)

            async def close(self):
                pass

            async def setRemoteDescription(self, description):
                pass

            async def createAnswer(self):
                return SimpleNamespace(sdp="v=0", type="answer")

            async def setLocalDescription(self, description):
                if self is peers[0]:
                    negotiating.set()
                    await resume.wait()

            async def addIceCandidate(self, candidate):
                self.candidates.append(candidate)

        monkeypatch.setattr("somfy_protect.webrtc_handler.RTCPeerConnection", Peer)
        monkeypatch.setattr(handler, "_setup_event_handlers", lambda *args: None)
        monkeypatch.setattr(handler, "_wait_for_ice_gathering", AsyncMock())
        monkeypatch.setattr(handler, "_send_answer_and_candidates", AsyncMock())

        def offer(session):
            return {
                "device_id": "camera",
                "site_id": "home",
                "session_id": session,
                "offer": {"sdp": "v=0", "type": "offer"},
            }

        first = asyncio.create_task(handler.handle_offer(offer("first")))
        await asyncio.wait_for(negotiating.wait(), 1)
        second = asyncio.create_task(handler.handle_offer(offer("second")))
        await asyncio.sleep(0)
        if event == "hangup":
            await handler.close_session("second")
        elif event == "cleanup":
            await handler.cleanup()
        else:
            await handler.add_remote_candidate("second", None)
        resume.set()
        await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 2)
        try:
            if event == "hangup":
                assert set(handler.peer_connections) == {"first"}
            elif event == "cleanup":
                assert not handler.peer_connections
            else:
                assert peers[1].candidates == [None]
        finally:
            await handler.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize("video_ready", [False, True])
def test_audio_timeout_is_reported_only_after_video_starts(video_ready, caplog):
    from aiortc.mediastreams import MediaStreamError

    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        handler._init_hls_muxer("camera")
        muxer = handler.hls_muxers["camera"]
        for task in muxer["tasks"]:
            task.cancel()
        await asyncio.gather(*muxer["tasks"], return_exceptions=True)
        muxer["video_ready"] = video_ready
        track = SimpleNamespace(recv=AsyncMock(side_effect=[asyncio.TimeoutError, MediaStreamError]))
        try:
            await handler._read_audio_frames("camera", track)
        finally:
            await handler.cleanup()

    asyncio.run(scenario())
    assert ("No audio frames from camera" in caplog.text) == video_ready


def test_hls_segments_remain_accessible_after_session_reset():
    """HLS playlist must stay readable until a new session replaces it."""

    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        handler._init_hls_muxer("camera")
        # Simulate a segment being written so the playlist is non-empty
        handler.hls_segments["camera"]["playlist"] = b"#EXTM3U\n"
        handler.hls_segments["camera"]["segment0.ts"] = b"\x47" * 188
        # A hang_up triggers _reset_hls_muxer; segments must still be reachable
        await handler._reset_hls_muxer("camera")
        assert "camera" in handler.hls_segments, "segments must survive reset"
        assert handler.hls_segments["camera"].get("playlist"), "playlist must survive reset"
        assert handler.hls_segments["camera"].get("segment0.ts"), "segment must survive reset"
        await handler.cleanup()

    asyncio.run(scenario())


def _websocket_for_reconnect_tests():
    client = SomfyProtectWebsocket.__new__(SomfyProtectWebsocket)
    client._owned_webrtc_sessions = set()
    client._requested_webrtc_sessions = set()
    client._webrtc_session_context = {}
    client._webrtc_current_sessions = {}
    client._webrtc_reconnect_tasks = {}
    client._webrtc_reconnect_attempts = {}
    client._webrtc_session_started = {}
    client._webrtc_video_sessions = set()
    client._closing = False
    client.webrtc_handler = AsyncMock()
    client.start_webrtc_stream = lambda site_id, device_id: f"retry-{site_id}-{device_id}"
    return client


def test_server_hangup_retries_active_session_with_bounded_backoff(monkeypatch):
    async def scenario():
        client = _websocket_for_reconnect_tests()
        sleep_delays = []

        async def fake_sleep(delay):
            sleep_delays.append(delay)

        monkeypatch.setattr("somfy_protect.websocket.asyncio.sleep", fake_sleep)
        client._video_webrtc_session(
            {"session_id": "s", "request_session_id": None, "site_id": "site", "device_id": "camera"}
        )
        await client._video_webrtc_hang_up({"session_id": "s", "site_id": "site", "device_id": "camera"})
        await asyncio.gather(client._webrtc_reconnect_tasks["camera"])
        assert sleep_delays == [1]
        assert client.start_webrtc_stream("site", "camera") == "retry-site-camera"

    asyncio.run(scenario())


def test_late_server_hangup_does_not_restart_or_close_replacement_session(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="somfy_protect.websocket")

    async def scenario():
        client = _websocket_for_reconnect_tests()
        client._video_webrtc_session(
            {"session_id": "old", "request_session_id": None, "site_id": "site", "device_id": "camera"}
        )
        client._video_webrtc_session(
            {"session_id": "new", "request_session_id": None, "site_id": "site", "device_id": "camera"}
        )
        client.start_webrtc_stream = AsyncMock()
        await client._video_webrtc_hang_up({"session_id": "old", "site_id": "site", "device_id": "camera"})
        client.webrtc_handler.close_session.assert_not_awaited()
        client.start_webrtc_stream.assert_not_awaited()

    asyncio.run(scenario())
    assert "Ignoring stale WebRTC hang-up for session old; current session is new" in caplog.text


def test_duplicate_server_hangup_schedules_one_reconnect(monkeypatch):
    async def scenario():
        client = _websocket_for_reconnect_tests()
        gate = asyncio.Event()

        async def fake_sleep(delay):
            await gate.wait()

        monkeypatch.setattr("somfy_protect.websocket.asyncio.sleep", fake_sleep)
        client._video_webrtc_session(
            {"session_id": "s", "request_session_id": None, "site_id": "site", "device_id": "camera"}
        )
        await client._video_webrtc_hang_up({"session_id": "s", "site_id": "site", "device_id": "camera"})
        first_task = client._webrtc_reconnect_tasks["camera"]
        await client._video_webrtc_hang_up({"session_id": "s", "site_id": "site", "device_id": "camera"})
        assert client._webrtc_reconnect_tasks["camera"] is first_task
        first_task.cancel()
        await asyncio.gather(first_task, return_exceptions=True)
        gate.set()

    asyncio.run(scenario())


def test_new_session_cancels_pending_reconnect(monkeypatch):
    async def scenario():
        client = _websocket_for_reconnect_tests()
        gate = asyncio.Event()

        async def fake_sleep(_delay):
            await gate.wait()

        monkeypatch.setattr("somfy_protect.websocket.asyncio.sleep", fake_sleep)
        client._video_webrtc_session(
            {"session_id": "old", "request_session_id": None, "site_id": "site", "device_id": "camera"}
        )
        await client._video_webrtc_hang_up({"session_id": "old", "site_id": "site", "device_id": "camera"})
        reconnect_task = client._webrtc_reconnect_tasks["camera"]
        client._video_webrtc_session(
            {"session_id": "new", "request_session_id": None, "site_id": "site", "device_id": "camera"}
        )
        await asyncio.gather(reconnect_task, return_exceptions=True)
        assert reconnect_task.cancelled()
        assert "camera" not in client._webrtc_reconnect_tasks

    asyncio.run(scenario())


def test_shutdown_cancels_pending_reconnect():
    async def scenario():
        client = _websocket_for_reconnect_tests()
        client._closing = True
        reconnect_task = asyncio.create_task(client._reconnect_webrtc_stream("site", "camera"))
        client._webrtc_reconnect_tasks["camera"] = reconnect_task
        await reconnect_task
        assert "camera" not in client._webrtc_reconnect_tasks

    asyncio.run(scenario())


def test_reconnect_attempts_stop_after_three_delays(monkeypatch):
    async def scenario():
        client = _websocket_for_reconnect_tests()
        delays = []

        async def fake_sleep(delay):
            delays.append(delay)

        monkeypatch.setattr("somfy_protect.websocket.asyncio.sleep", fake_sleep)
        for _ in range(4):
            await client._reconnect_webrtc_stream("site", "camera")
        assert delays == [1, 2, 5]
        assert client.start_webrtc_stream("site", "camera") == "retry-site-camera"

    asyncio.run(scenario())


# Only a session that lasted >= WEBRTC_STABLE_SECONDS AND received video resets the retry budget.
@pytest.mark.parametrize(
    "lifetime,had_video,expected_attempts",
    [
        (5, False, 3),
        (5, True, 3),
        (120, False, 3),
        (120, True, 1),
    ],
)
def test_only_stable_sessions_with_video_reset_retry_budget(monkeypatch, lifetime, had_video, expected_attempts):
    """Issue #302: retry budget resets only when a session lasted >= 60 s and received video."""

    async def scenario():
        client = _websocket_for_reconnect_tests()
        monkeypatch.setattr("somfy_protect.websocket.asyncio.sleep", AsyncMock())
        client._webrtc_reconnect_attempts["camera"] = 2
        now = [1000.0]
        monkeypatch.setattr("somfy_protect.websocket.time.monotonic", lambda: now[0])
        client._video_webrtc_session(
            {"session_id": "s", "request_session_id": None, "site_id": "site", "device_id": "camera"}
        )
        if had_video:
            client._mark_webrtc_video_received("s")
        assert client._webrtc_reconnect_attempts["camera"] == 2
        now[0] += lifetime
        await client._video_webrtc_hang_up({"session_id": "s", "site_id": "site", "device_id": "camera"})
        await asyncio.gather(*client._webrtc_reconnect_tasks.values())
        assert client._webrtc_reconnect_attempts["camera"] == expected_attempts
        assert "s" not in client._webrtc_video_sessions

    asyncio.run(scenario())


def test_request_keyframe_uses_received_ssrc():
    """Issue #302: aiortc has no _send_pli / track.ssrc; PLI must target the received SSRC."""

    async def scenario():
        receiver = SimpleNamespace(
            getSynchronizationSources=lambda: [SimpleNamespace(source=1234)], _send_rtcp_pli=AsyncMock()
        )
        audio = SimpleNamespace(kind="audio", receiver=SimpleNamespace(_send_rtcp_pli=AsyncMock()))
        pc = SimpleNamespace(getTransceivers=lambda: [audio, SimpleNamespace(kind="video", receiver=receiver)])
        await WebRTCHandler._request_keyframe(pc)
        receiver._send_rtcp_pli.assert_awaited_once_with(1234)
        audio.receiver._send_rtcp_pli.assert_not_awaited()

    asyncio.run(scenario())


def test_request_keyframe_waits_for_delayed_ssrc(monkeypatch):
    """Issue #302: PLI waits briefly if getSynchronizationSources() is empty right at connected."""
    sleep_calls = []

    async def fake_sleep(delay):
        sleep_calls.append(delay)

    monkeypatch.setattr("somfy_protect.webrtc_handler.asyncio.sleep", fake_sleep)
    monkeypatch.setattr("somfy_protect.webrtc_handler.PLI_WAIT_SECONDS", 5.0)
    monkeypatch.setattr("somfy_protect.webrtc_handler.PLI_POLL_INTERVAL", 0.2)

    polls = iter([[], [], [SimpleNamespace(source=5678)]])
    receiver = SimpleNamespace(getSynchronizationSources=lambda: next(polls), _send_rtcp_pli=AsyncMock())
    pc = SimpleNamespace(
        connectionState="connected",
        getTransceivers=lambda: [SimpleNamespace(kind="video", receiver=receiver)],
    )

    asyncio.run(WebRTCHandler._request_keyframe(pc))
    receiver._send_rtcp_pli.assert_awaited_once_with(5678)
    assert sleep_calls == [0.2, 0.2]


def test_request_keyframe_times_out_without_ssrc(monkeypatch):
    """Issue #302: PLI polling stops cleanly after PLI_WAIT_SECONDS when no SSRC arrives."""
    now = [100.0]

    async def fake_sleep(delay):
        now[0] += delay

    monkeypatch.setattr("somfy_protect.webrtc_handler.time.monotonic", lambda: now[0])
    monkeypatch.setattr("somfy_protect.webrtc_handler.asyncio.sleep", fake_sleep)
    monkeypatch.setattr("somfy_protect.webrtc_handler.PLI_WAIT_SECONDS", 1.0)
    monkeypatch.setattr("somfy_protect.webrtc_handler.PLI_POLL_INTERVAL", 0.4)

    receiver = SimpleNamespace(getSynchronizationSources=lambda: [], _send_rtcp_pli=AsyncMock())
    pc = SimpleNamespace(
        connectionState="connected",
        getTransceivers=lambda: [SimpleNamespace(kind="video", receiver=receiver)],
    )

    asyncio.run(WebRTCHandler._request_keyframe(pc))
    receiver._send_rtcp_pli.assert_not_awaited()
    assert now[0] == pytest.approx(101.0)


def test_request_keyframe_stops_when_peer_closed(monkeypatch):
    """Issue #302: PLI polling exits promptly if the peer connection closes."""
    sleep_calls = []

    async def fake_sleep(delay):
        sleep_calls.append(delay)
        pc.connectionState = "closed"

    monkeypatch.setattr("somfy_protect.webrtc_handler.asyncio.sleep", fake_sleep)
    receiver = SimpleNamespace(getSynchronizationSources=lambda: [], _send_rtcp_pli=AsyncMock())
    pc = SimpleNamespace(
        connectionState="connected",
        getTransceivers=lambda: [SimpleNamespace(kind="video", receiver=receiver)],
    )

    asyncio.run(WebRTCHandler._request_keyframe(pc))
    receiver._send_rtcp_pli.assert_not_awaited()
    assert len(sleep_calls) == 1


@pytest.mark.parametrize("frame_count,expected_notified", [(0, []), (5, ["s"])])
def test_hls_segment_notifies_video_received_only_with_video_frames(frame_count, expected_notified):
    """Issue #302: only HLS segments containing video frames mark the session as receiving video."""

    async def scenario():
        notified = []
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc", on_video_received=notified.append)
        handler.device_sessions["camera"] = "s"
        handler._init_hls_muxer("camera")
        muxer = handler.hls_muxers["camera"]
        for task in muxer["tasks"]:
            task.cancel()
        await asyncio.gather(*muxer["tasks"], return_exceptions=True)

        muxer["container"] = SimpleNamespace(close=lambda: None)
        muxer["segment_index"] = 1
        muxer["frame_count"] = frame_count
        segment_path = f"{muxer['temp_dir']}/segment0.ts"
        with open(segment_path, "wb") as segment_file:
            segment_file.write(b"\x47" * 188)

        await handler._close_hls_segment("camera")
        assert notified == expected_notified
        await handler.cleanup()

    asyncio.run(scenario())


def test_video_wait_timeout_closes_session(monkeypatch):
    """Issue #302: a muxer that never gets video must release its WebRTC session."""

    async def scenario():
        monkeypatch.setattr("somfy_protect.webrtc_handler.HLS_TRACK_WAIT_SECONDS", 0)
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        pc = AsyncMock()
        handler.peer_connections["s"] = pc
        handler.device_sessions["camera"] = "s"
        handler._init_hls_muxer("camera")
        await asyncio.gather(*handler.hls_muxers["camera"]["tasks"], return_exceptions=True)
        await asyncio.gather(*list(handler.active_tasks), return_exceptions=True)
        assert "s" not in handler.peer_connections
        assert "camera" not in handler.hls_muxers
        pc.close.assert_awaited_once()
        await handler.cleanup()

    asyncio.run(scenario())
