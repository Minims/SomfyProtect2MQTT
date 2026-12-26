"""ICE parsing and isolation of successive camera sessions."""

import asyncio
import json
import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiortc.mediastreams import MediaStreamError
from somfy_protect.webrtc_handler import WebRTCHandler

with patch.dict(sys.modules, {"cv2": ModuleType("cv2")}):
    from somfy_protect.websocket import SomfyProtectWebsocket
    from somfy_protect.websocket.state import WebsocketState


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
        handler.hls_cache.publish("camera", "segment0.ts", b"old video", 1, ("video",), False)
        await handler.close_session("s")
        assert handler.hls_cache.snapshot("camera", "playlist.m3u8") == b""
        assert handler.hls_cache.snapshot("camera", "segment0.ts") == b"old video"
        assert not Path(old["temp_dir"]).exists()
        assert all(task.done() for task in old["tasks"])
        handler._init_hls_muxer("camera")
        assert not handler.hls_muxers["camera"]["stopped"]
        assert handler.hls_cache.snapshot("camera", "playlist.m3u8") == b""
        await handler.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "request_id,use_rest,accepted", [(None, True, True), ("app", False, False), ("ours", False, True)]
)
def test_offers_from_other_clients_are_ignored(request_id, use_rest, accepted):
    async def scenario():
        client = _websocket_for_reconnect_tests()
        client._start_webrtc_stream("site", "camera", "ours", use_rest)
        message = _announcement("s", request_id)
        client._video_webrtc_session(message)
        await client._video_webrtc_offer(message)
        assert client.webrtc_handler.handle_offer.await_count == int(accepted)
        await client._cleanup_webrtc_resources()

    asyncio.run(scenario())


def test_late_hangup_does_not_remove_replacement_stream():
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        handler.peer_connections["old"] = AsyncMock()
        handler.peer_connections["new"] = AsyncMock()
        handler.device_sessions["camera"] = "new"
        handler._init_hls_muxer("camera")
        handler.hls_cache.publish("camera", "segment0.ts", b"new video", 1, ("video",), False)
        await handler.close_session("old")
        assert b"segment0.ts" in handler.hls_cache.snapshot("camera", "playlist.m3u8")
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
        client = _websocket_for_reconnect_tests()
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
            def getReceivers(self):
                return []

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


@pytest.mark.parametrize("event", ["hangup", "candidate", "early_candidate", "cleanup"])
def test_pending_offer_handles_session_events(monkeypatch, event):
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        negotiating = asyncio.Event()
        resume = asyncio.Event()
        peers = []

        class Peer:
            def getReceivers(self):
                return []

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

        if event == "early_candidate":
            handler.prepare_session("second")
            await handler.add_remote_candidate(
                "second", {"sdp": "candidate:1 1 udp 123 192.0.2.1 4567 typ host", "sdpMid": "0"}
            )
        first = asyncio.create_task(handler.handle_offer(offer("first")))
        await asyncio.wait_for(negotiating.wait(), 1)
        second = asyncio.create_task(handler.handle_offer(offer("second")))
        await asyncio.sleep(0)
        if event == "hangup":
            await handler.close_session("second")
        elif event == "cleanup":
            await handler.cleanup()
        elif event == "candidate":
            await handler.add_remote_candidate("second", None)
        resume.set()
        await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 2)
        try:
            if event == "hangup":
                assert set(handler.peer_connections) == {"first"}
            elif event == "cleanup":
                assert not handler.peer_connections
            elif event == "early_candidate":
                assert len(peers[1].candidates) == 1
                assert peers[1].candidates[0].ip == "192.0.2.1"
            else:
                assert peers[1].candidates == [None]
        finally:
            await handler.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize("video_ready", [False, True])
def test_audio_timeout_is_reported_only_after_video_starts(video_ready, caplog):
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
    """An announced segment remains available after the muxer restarts."""

    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        cache = handler.hls_cache
        handler._init_hls_muxer("camera")
        cache.publish("camera", "segment0.ts", b"video", 1, ("video",), False)
        await handler._reset_hls_muxer("camera")
        handler._init_hls_muxer("camera")
        assert cache.snapshot("camera", "playlist.m3u8") == b""
        assert cache.snapshot("camera", "segment0.ts") == b"video"
        await handler.cleanup()

    asyncio.run(scenario())


CAMERA = ("site", "camera")


def _websocket_for_reconnect_tests():
    from unittest.mock import patch

    token = SimpleNamespace(get_token=lambda: {"access_token": "test"})
    with patch("somfy_protect.websocket.threading.Thread"):
        client = SomfyProtectWebsocket(token, {"mqtt": {}}, None, None)
    client.loop.close()
    client.loop = asyncio.get_running_loop()
    client._ready = True
    client.webrtc_handler = AsyncMock()
    client.webrtc_handler.prepare_session = Mock()
    client.send_websocket_message = lambda message: True
    return client


def _announcement(session_id, request_id):
    return {"site_id": CAMERA[0], "device_id": CAMERA[1], "session_id": session_id, "request_session_id": request_id}


def test_early_candidate_is_accepted_only_for_announced_session():
    async def scenario():
        client = _websocket_for_reconnect_tests()
        handler = WebRTCHandler(None, {}, lambda message: None)
        client.webrtc_handler = handler
        client._start_webrtc_stream(*CAMERA, "ours")
        client._video_webrtc_session(_announcement("s", "ours"))
        await client._video_webrtc_candidate({"session_id": "s", "candidate": None})
        assert handler._pending_candidates["s"] == [None]
        await handler.close_session("s")
        await client._video_webrtc_candidate({"session_id": "s", "candidate": None})
        assert "s" not in handler._pending_candidates
        await client._cleanup_webrtc_resources()

    asyncio.run(scenario())


def test_late_hangup_offer_and_candidate_cannot_replace_current_session():
    async def scenario():
        client = _websocket_for_reconnect_tests()
        old = _announcement("old", "A")
        new = _announcement("new", "B")
        client._start_webrtc_stream(*CAMERA, "A")
        client._video_webrtc_session(old)
        client._start_webrtc_stream(*CAMERA, "B")
        client._video_webrtc_session(new)
        await client._video_webrtc_offer(new)

        await client._video_webrtc_hang_up(old)
        await client._video_webrtc_offer(old)
        await client._video_webrtc_candidate(old)
        await client._cleanup_webrtc_resources()

        client.webrtc_handler.close_session.assert_awaited_once_with("old")
        assert client.webrtc_handler.handle_offer.await_count == 1
        client.webrtc_handler.add_remote_candidate.assert_not_awaited()

    asyncio.run(scenario())


def test_offer_waiting_for_media_lock_is_invalidated_by_replacement(monkeypatch):
    async def scenario():
        client = _websocket_for_reconnect_tests()
        client.webrtc_handler = WebRTCHandler(None, {}, lambda _: True)
        negotiate = AsyncMock()
        monkeypatch.setattr(client.webrtc_handler, "_handle_offer", negotiate)
        lock = asyncio.Lock()
        client.webrtc_handler._offer_locks[CAMERA[1]] = lock
        old = _announcement("old", "A")
        new = _announcement("new", "B")
        client._start_webrtc_stream(*CAMERA, "A")
        client._video_webrtc_session(old)
        async with lock:
            pending = asyncio.create_task(client._video_webrtc_offer(old))
            await asyncio.sleep(0)
            assert "old" in client.webrtc_handler._offer_tasks
            client._start_webrtc_stream(*CAMERA, "B")
            client._video_webrtc_session(new)
        await asyncio.gather(pending, return_exceptions=True)
        await client._video_webrtc_offer(new)
        assert negotiate.await_count == 1
        assert negotiate.await_args.args == (new,)
        await client._cleanup_webrtc_resources()

    asyncio.run(scenario())


def test_local_failure_and_late_hangup_schedule_one_retry(monkeypatch):
    async def scenario():
        client = _websocket_for_reconnect_tests()
        sleep = AsyncMock()
        monkeypatch.setattr("somfy_protect.websocket.asyncio.sleep", sleep)
        client._start_webrtc_stream(*CAMERA, "ours")
        announcement = _announcement("s", "ours")
        client._video_webrtc_session(announcement)
        client._on_session_failed("s", "first_video_timeout")
        retry = client._webrtc_reconnect_tasks[CAMERA]
        await client._video_webrtc_hang_up(announcement)
        assert client._webrtc_reconnect_tasks[CAMERA] is retry
        await retry

        sleep.assert_awaited_once_with(1)
        assert not client._webrtc_session_context
        assert not client._owned_webrtc_sessions
        assert CAMERA in client._requested_webrtc_sessions
        await client._cleanup_webrtc_resources()

    asyncio.run(scenario())


@pytest.mark.parametrize("signal", ["announcement", "offer", "send"])
def test_signaling_failure_exhausts_retry_budget(monkeypatch, signal):
    async def scenario():
        client = _websocket_for_reconnect_tests()
        original_sleep = asyncio.sleep
        sleep = AsyncMock(side_effect=lambda delay: None)

        async def yielding_sleep(delay):
            await sleep(delay)
            await original_sleep(0)

        monkeypatch.setattr("somfy_protect.websocket.asyncio.sleep", yielding_sleep)
        if signal == "send":
            client.send_websocket_message = lambda message: False
        client._start_webrtc_stream(*CAMERA, "ours")

        for attempt in range(4):
            if signal != "send":
                if signal == "offer":
                    request_id, _ = client._requested_webrtc_sessions[CAMERA]
                    announcement_timer = client._webrtc_signaling_timers[CAMERA]
                    client._video_webrtc_session(_announcement(str(attempt), request_id))
                    assert announcement_timer.cancelled()
                timer = client._webrtc_signaling_timers[CAMERA]
                assert timer.when() - client.loop.time() == pytest.approx(15, abs=0.1)
                timer._run()
            if attempt < 3:
                await client._webrtc_reconnect_tasks[CAMERA]

        assert [call.args[0] for call in sleep.await_args_list] == [1, 2, 5]
        assert not client._webrtc_reconnect_tasks
        assert not client._webrtc_signaling_timers
        assert not client._requested_webrtc_sessions
        assert not client._webrtc_session_context
        assert client._webrtc_reconnect_attempts[CAMERA] == 3
        client._replay_webrtc_intents()
        assert not client._requested_webrtc_sessions
        await client._cleanup_webrtc_resources()

    asyncio.run(scenario())


@pytest.mark.parametrize("ice_reason", ["ice_no_inbound", None])
def test_announcement_timeout_after_hangup_only_recovers_with_ice_evidence(monkeypatch, ice_reason):
    async def scenario():
        client = _websocket_for_reconnect_tests()
        state = WebsocketState(Mock())
        intent = state.start_webrtc_stream(*CAMERA)
        state.attach(client)
        client.ws_state = state
        client._webrtc_reconnect_attempts = state.attempts
        client.webrtc_handler.ice_failure_reason.return_value = ice_reason
        monkeypatch.setattr("somfy_protect.websocket.WEBRTC_RETRY_DELAYS", (0, 0, 0))
        try:
            client._start_webrtc_stream(*CAMERA, intent)
            client._video_webrtc_session(_announcement("initial", intent))
            await client._video_webrtc_hang_up({"session_id": "initial"})
            await client._webrtc_reconnect_tasks[CAMERA]
            client._webrtc_signaling_timers[CAMERA]._run()

            if ice_reason:
                assert state.reserve_recovery() is client
                assert state.intents[CAMERA] == intent
                assert CAMERA not in client._webrtc_reconnect_tasks
            else:
                assert state.reserve_recovery() is None
                assert CAMERA in client._webrtc_reconnect_tasks
        finally:
            await client._cleanup_webrtc_resources()

    asyncio.run(scenario())


def test_stop_signals_hangup_once_for_the_current_session():
    async def scenario():
        client = _websocket_for_reconnect_tests()
        sent = []
        client._start_webrtc_stream(*CAMERA, "request")
        client._video_webrtc_session(_announcement("current", "request"))
        client.send_websocket_message = sent.append
        client.stop_webrtc_stream(*CAMERA)
        client.stop_webrtc_stream(*CAMERA)
        await asyncio.sleep(0)
        await client._cleanup_webrtc_resources()
        assert sent == [
            {
                "key": "video.webrtc.hang_up",
                "forward": True,
                "site_id": CAMERA[0],
                "device_id": CAMERA[1],
                "session_id": "current",
            }
        ]
        client.webrtc_handler.close_session.assert_awaited_once_with("current")

    asyncio.run(scenario())


@pytest.mark.parametrize("announced", [False, True])
def test_offer_timeout_releases_only_announced_session_before_retry(monkeypatch, announced):
    """Release the remote session before asking the camera for another offer."""

    async def scenario():
        client = _websocket_for_reconnect_tests()
        sent = []
        client.send_websocket_message = lambda message: not sent.append(message)
        monkeypatch.setattr("somfy_protect.websocket.asyncio.sleep", AsyncMock())
        try:
            client._start_webrtc_stream(*CAMERA, "request")
            if announced:
                client._video_webrtc_session(_announcement("accepted", "request"))
            client._webrtc_signaling_timers[CAMERA]._run()
            await client._webrtc_reconnect_tasks[CAMERA]
            assert [message["key"] for message in sent] == (
                ["video.webrtc.start", "video.webrtc.hang_up", "video.webrtc.start"]
                if announced
                else ["video.webrtc.start", "video.webrtc.start"]
            )
            if announced:
                assert sent[1]["session_id"] == "accepted"
            assert CAMERA in client._webrtc_intents
        finally:
            await client._cleanup_webrtc_resources()

    asyncio.run(scenario())


def test_hangup_diagnostics_keep_session_ownership(caplog):
    """Ignored hang-ups must be explainable without closing the active peer."""

    async def scenario():
        client = _websocket_for_reconnect_tests()
        client._start_webrtc_stream(*CAMERA, "request")
        client._video_webrtc_session(_announcement("current-private-session", "request"))
        with caplog.at_level("DEBUG", logger="somfy_protect.websocket"):
            for session in (None, 42, "foreign-private-session"):
                await client._video_webrtc_hang_up({**_announcement(session, "request")})
        assert client._webrtc_current_sessions[CAMERA] == "current-private-session"
        client.webrtc_handler.close_session.assert_not_awaited()
        assert "reason=missing_or_invalid_session" in caplog.text
        assert "reason=session_not_current" in caplog.text
        assert "foreign-private-session" not in caplog.text
        assert "current-private-session" not in caplog.text
        await client._cleanup_webrtc_resources()

    asyncio.run(scenario())


@pytest.mark.parametrize("end", ["stop", "remote", "replace", "failure", "shutdown"])
def test_keep_alive_follows_playable_session(monkeypatch, caplog, end):
    """Send one keep-alive every 30 seconds until the active session ends."""

    async def scenario():
        client = _websocket_for_reconnect_tests()
        now = client.loop.time()
        monkeypatch.setattr(client.loop, "time", lambda: now)

        async def advance(seconds):
            nonlocal now
            now += seconds
            # Run due timers, then resume after their callbacks.
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        client._start_webrtc_stream(*CAMERA, "request")
        message = _announcement("stream", "request")
        client._video_webrtc_session(message)
        await client._video_webrtc_offer(message)
        sent = []
        client.send_websocket_message = lambda payload: sent.append(payload) is None
        client._mark_webrtc_video_received("stream")
        await advance(29)
        client._mark_webrtc_video_received("stream")
        assert not sent
        expected = {"key": "video.webrtc.keep_alive", "session_id": "stream", "forward": True}
        await advance(1)
        assert sent == [expected]
        await advance(30)
        assert sent == [expected, expected]
        if end == "stop":
            client._stop_webrtc_stream(*CAMERA)
            assert sent[-1]["key"] == "video.webrtc.hang_up"
        elif end == "remote":
            with caplog.at_level(logging.DEBUG):
                await client._video_webrtc_hang_up({**message, "cause": "test_reason"})
            assert "cause=test_reason" in caplog.text
        elif end == "replace":
            client._start_webrtc_stream(*CAMERA, "new")
            client._video_webrtc_session(_announcement("replacement", "new"))
            await client._video_webrtc_offer(_announcement("replacement", "new"))
            client._mark_webrtc_video_received("replacement")
        elif end == "failure":
            client._on_session_failed("stream", "ice_failed")
        else:
            await client._cleanup_webrtc_resources()
        sent.clear()
        await advance(30)
        assert [item for item in sent if item["key"] == "video.webrtc.keep_alive"] == (
            [{**expected, "session_id": "replacement"}] if end == "replace" else []
        )
        await client._cleanup_webrtc_resources()

    asyncio.run(scenario())


def test_stop_cancels_pending_reconnect():
    async def scenario():
        client = _websocket_for_reconnect_tests()
        client._start_webrtc_stream(*CAMERA, "ours")
        client._video_webrtc_session(_announcement("s", "ours"))
        client._on_session_failed("s", "ice_failed")
        reconnect = client._webrtc_reconnect_tasks[CAMERA]
        client._stop_webrtc_stream(*CAMERA)
        await asyncio.gather(reconnect, return_exceptions=True)
        assert reconnect.cancelled()
        assert not client._webrtc_reconnect_tasks
        assert not client._requested_webrtc_sessions
        await client._cleanup_webrtc_resources()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "lifetime,had_video,expected_attempts",
    [(44.9, True, 3), (45, True, 1), (59.3, True, 1), (70, False, 3)],
)
def test_only_stable_sessions_with_video_reset_retry_budget(monkeypatch, lifetime, had_video, expected_attempts):
    async def scenario():
        client = _websocket_for_reconnect_tests()
        monkeypatch.setattr("somfy_protect.websocket.asyncio.sleep", AsyncMock())
        now = [1000.0]
        monkeypatch.setattr("somfy_protect.websocket.time.monotonic", lambda: now[0])
        client._start_webrtc_stream(*CAMERA, "ours")
        client._webrtc_reconnect_attempts[CAMERA] = 2
        announcement = _announcement("s", "ours")
        client._video_webrtc_session(announcement)
        if had_video:
            client._mark_webrtc_video_received("s")
        now[0] += lifetime
        await client._video_webrtc_hang_up(announcement)
        await asyncio.gather(*client._webrtc_reconnect_tasks.values())
        assert client._webrtc_reconnect_attempts[CAMERA] == expected_attempts
        assert "s" not in client._webrtc_video_sessions
        await client._cleanup_webrtc_resources()

    asyncio.run(scenario())


def test_repeated_33_second_streams_do_not_exhaust_retries(monkeypatch):
    """Keep recovering while each session delivers sustained playable video."""

    async def scenario():
        client = _websocket_for_reconnect_tests()
        monkeypatch.setattr("somfy_protect.websocket.asyncio.sleep", AsyncMock())
        now = 1000
        monkeypatch.setattr("somfy_protect.websocket.time.monotonic", lambda: now)
        client._start_webrtc_stream(*CAMERA, "ours")
        try:
            for index in range(5):
                session = str(index)
                request = client._requested_webrtc_sessions[CAMERA][0]
                client._video_webrtc_session(_announcement(session, request))
                for _ in range(30):
                    now += 1
                    client._mark_webrtc_video_received(session)
                now += 3
                client._on_session_failed(session, "video_receive_failed")
                await asyncio.gather(*client._webrtc_reconnect_tasks.values())
                assert CAMERA in client._requested_webrtc_sessions
        finally:
            await client._cleanup_webrtc_resources()

    asyncio.run(scenario())


def test_video_overload_keeps_latest_decoded_frames():
    """A slow encoder must not leave the live view stuck on old frames."""

    async def scenario():
        handler = WebRTCHandler(None, {}, lambda _: None, "go2rtc")
        handler._init_hls_muxer("camera")
        try:
            muxer = handler.hls_muxers["camera"]
            queue = muxer["video_queue"] = asyncio.Queue(maxsize=2)
            frames = [SimpleNamespace(width=320, height=240, pts=i) for i in range(4)]
            track = SimpleNamespace(recv=AsyncMock(side_effect=[*frames, MediaStreamError()]))
            await handler._read_video_frames("camera", track)
            assert [queue.get_nowait()[0].pts for _ in range(2)] == [2, 3]
        finally:
            await handler.cleanup()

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


@pytest.mark.parametrize("video_muxed,expected_notified", [(False, []), (True, ["s"])])
def test_hls_segment_notifies_video_received_only_with_video_packets(video_muxed, expected_notified):
    """Issue #302: only HLS segments containing muxed video mark the session as receiving video."""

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
        muxer.update(video_muxed=video_muxed, packet_start=0, packet_end=1)
        segment_path = Path(muxer["temp_dir"]) / "segment0.ts"
        segment_path.write_bytes(b"\x47" * 188)
        muxer["current_segment_path"] = segment_path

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


@pytest.mark.parametrize("during_negotiation", [False, True])
@pytest.mark.parametrize("different_sdp", [False, True])
def test_repeated_offer_preserves_peer_or_reports_change(monkeypatch, caplog, during_negotiation, different_sdp):
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda _: None)
        entered, resume = asyncio.Event(), asyncio.Event()
        peer = SimpleNamespace(close=AsyncMock())
        resets = AsyncMock()
        monkeypatch.setattr(handler, "_reset_hls_muxer", resets)

        async def negotiate(message):
            previous = handler.device_sessions.get("camera")
            if previous:
                await handler.close_session(previous)
            handler.peer_connections["private-session"] = peer
            handler.device_sessions["camera"] = "private-session"
            entered.set()
            await resume.wait()

        negotiate_mock = AsyncMock(side_effect=negotiate)
        monkeypatch.setattr(handler, "_handle_offer", negotiate_mock)
        message = {
            "device_id": "camera",
            "site_id": "home",
            "session_id": "private-session",
            "offer": {"type": "offer", "sdp": "private-original-sdp"},
        }
        repeated = dict(
            message,
            offer=json.dumps(
                {
                    "type": "offer",
                    "sdp": "private-changed-sdp" if different_sdp else "private-original-sdp",
                }
            ),
        )
        try:
            with caplog.at_level(logging.DEBUG, logger="somfy_protect.webrtc_handler"):
                first = asyncio.create_task(handler.handle_offer(message))
                await asyncio.wait_for(entered.wait(), 1)
                if not during_negotiation:
                    resume.set()
                    await first
                await handler.handle_offer(repeated)
                assert negotiate_mock.await_count == (2 if different_sdp and not during_negotiation else 1)
                assert peer.close.await_count == (1 if different_sdp and not during_negotiation else 0)
                assert resets.await_count == peer.close.await_count
                resume.set()
                await first
                assert handler.peer_connections["private-session"] is peer
                lines = [r.message for r in caplog.records if r.message.startswith("WebRTC offer session_ref=")]
                assert f"same_sdp={not different_sdp}" in lines[-1]
                assert "private-" not in " ".join(lines)
                await handler.close_session("private-session")
                assert not handler._session_offers
        finally:
            resume.set()
            await handler.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("payload", ["{", "1" * 4500, "[" * 1500])
def test_malformed_offer_keeps_failure_cleanup_or_pending_negotiation(monkeypatch, pending, payload):
    async def scenario():
        failed = Mock()
        handler = WebRTCHandler(None, {}, lambda _: None, on_session_failed=failed)
        handler.prepare_session("s")
        message = {"device_id": "camera", "site_id": "home", "session_id": "s", "offer": payload}
        try:
            if pending:
                entered, resume = asyncio.Event(), asyncio.Event()

                async def negotiate(_):
                    entered.set()
                    await resume.wait()

                monkeypatch.setattr(handler, "_handle_offer", negotiate)
                valid = dict(message, offer={"sdp": "v=0", "type": "offer"})
                task = asyncio.create_task(handler.handle_offer(valid))
                await asyncio.wait_for(entered.wait(), 1)
                await handler.handle_offer(message)
                assert not task.done()
                failed.assert_not_called()
                resume.set()
                await task
            else:
                with pytest.raises((ValueError, RecursionError)):
                    await handler.handle_offer(message)
                failed.assert_called_once_with("s", "negotiation_failed")
            assert not handler._pending_candidates
            assert not handler._offer_tasks
            assert not handler._session_offers
        finally:
            await handler.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["muxer_reset", "peer_close"])
def test_hangup_during_same_session_replacement_closes_previous_peer(monkeypatch, phase):
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda _: None)
        closed = asyncio.Event()
        resetting = asyncio.Event()

        async def close():
            if phase == "peer_close":
                resetting.set()
                await asyncio.sleep(0.02)
            closed.set()

        peer = SimpleNamespace(close=AsyncMock(side_effect=close))
        handler.peer_connections["s"] = peer
        handler.device_sessions["camera"] = "s"
        handler._session_offers["s"] = ("offer", "old")

        async def reset(_):
            if phase == "muxer_reset":
                resetting.set()
                await asyncio.Event().wait()

        monkeypatch.setattr(handler, "_reset_hls_muxer", reset)
        task = asyncio.create_task(
            handler.handle_offer(
                {
                    "device_id": "camera",
                    "site_id": "home",
                    "session_id": "s",
                    "offer": {"type": "offer", "sdp": "new"},
                }
            )
        )
        await asyncio.wait_for(resetting.wait(), 1)
        try:
            await asyncio.wait_for(handler.close_session("s"), 1)
            assert task.cancelled()
            peer.close.assert_awaited_once()
            assert closed.is_set()
            assert not handler.peer_connections
            assert not handler._session_offers
            assert not handler._offer_tasks
        finally:
            await handler.cleanup()

    asyncio.run(scenario())


def test_cancelled_hls_reset_releases_container_and_directory(tmp_path):
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda _: None)
        started, cancelling = asyncio.Event(), asyncio.Event()

        async def worker():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelling.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(worker())
        await started.wait()
        directory = tmp_path / "muxer"
        directory.mkdir()
        container = Mock()
        handler.hls_muxers["camera"] = {"tasks": {task}, "container": container, "temp_dir": str(directory)}
        reset = asyncio.create_task(handler._reset_hls_muxer("camera"))
        await asyncio.wait_for(cancelling.wait(), 1)
        reset.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await reset
            container.close.assert_called_once()
            assert not directory.exists()
        finally:
            await handler.cleanup()

    asyncio.run(scenario())
