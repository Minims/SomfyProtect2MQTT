"""Check the HTTP responses consumed by HLS players."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest
import somfy_protect.webrtc_handler as webrtc
from somfy_protect.webrtc_handler import HLSHandler, WebRTCHandler
from somfy_protect.websocket.state import WebsocketState


def _get(handler, filename):
    port = handler.hls_server.server_port
    try:
        with urlopen(f"http://127.0.0.1:{port}/camera/{filename}", timeout=2) as response:
            return response.status, response.headers, response.read()
    except HTTPError as e:
        with e:
            return e.code, e.headers, e.read()


def test_hls_responses_advertise_the_complete_body_length():
    handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc", "127.0.0.1", 0)
    handler.hls_cache.register("camera")
    handler._start_hls_server("camera")
    try:
        status, headers, body = _get(handler, "playlist.m3u8")
        assert (status, headers["Retry-After"], body) == (503, "1", b"")
        segment = b"\x47" + bytes(187)
        handler.hls_cache.publish("camera", "segment0.ts", segment, 1, ("video",), False)
        for filename in ("playlist.m3u8", "segment0.ts"):
            status, headers, body = _get(handler, filename)
            assert status == 200
            assert headers["Content-Length"] == str(len(body))
            if filename.endswith(".ts"):
                assert body == segment
            else:
                assert b"segment0.ts" in body
    finally:
        asyncio.run(handler.cleanup())


def test_slow_segment_does_not_block_playlist_or_follow_a_new_handler(monkeypatch):
    legacy = WebRTCHandler(None, {}, lambda message: None, "go2rtc", "127.0.0.1", 0)
    other = WebRTCHandler(None, {}, lambda message: None, "go2rtc", "127.0.0.1", 0)
    for handler, filename in ((legacy, "segment0.ts"), (other, "segment1.ts")):
        handler.hls_cache.register("camera")
        handler.hls_cache.publish("camera", filename, b"data", 1, ("video",), False)
        handler._start_hls_server("camera")
    waiting = Event()
    release = Event()
    end_headers = HLSHandler.end_headers

    def suspend_segment(request):
        if request.path.endswith(".ts"):
            waiting.set()
            assert release.wait(5)
        return end_headers(request)

    monkeypatch.setattr(HLSHandler, "end_headers", suspend_segment)
    try:
        with ThreadPoolExecutor() as pool:
            slow = pool.submit(_get, legacy, "segment0.ts")
            try:
                assert waiting.wait(2)
                assert b"segment0.ts" in _get(legacy, "playlist.m3u8")[2]
                assert b"segment1.ts" in _get(other, "playlist.m3u8")[2]
            finally:
                release.set()
            assert slow.result()[2] == b"data"
    finally:
        asyncio.run(legacy.cleanup())
        asyncio.run(other.cleanup())


@pytest.mark.parametrize("stop", [False, True])
def test_stop_or_expiry_withdraws_manifest_but_retains_announced_segment(monkeypatch, stop):
    now = 100
    monkeypatch.setattr(webrtc, "_hls_time", lambda: now)
    handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc", "127.0.0.1", 0)
    handler.hls_cache.register("camera")
    handler.hls_cache.publish("camera", "segment0.ts", b"segment", 1, ("video",), False)
    handler._start_hls_server("camera")
    replacement = WebRTCHandler(None, {}, lambda message: None, "go2rtc", hls_cache=handler.hls_cache)
    try:
        if stop:
            handler.hls_cache.withdraw("camera")
        else:
            now += 15
        asyncio.run(handler.cleanup(preserve_hls=True))
        assert replacement.hls_server is handler.hls_server
        status, headers, _ = _get(replacement, "playlist.m3u8")
        assert (status, headers["Retry-After"]) == (503, "1")
        now += 1.99
        assert _get(replacement, "segment0.ts")[2] == b"segment"
        now += 0.02
        assert _get(replacement, "segment0.ts")[0] == 404
        assert _get(replacement, "playlist.m3u8")[0] == 503
    finally:
        asyncio.run(replacement.cleanup())


def test_hls_window_preserves_sequence_and_retains_removed_segments(monkeypatch):
    now = 100
    monkeypatch.setattr(webrtc, "_hls_time", lambda: now)
    handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
    cache = handler.hls_cache
    cache.register("camera")

    def publish(index, tracks):
        cache.publish("camera", f"segment{index}.ts", b"video", 1, tracks, False)
        return cache.snapshot("camera", "playlist.m3u8")

    video = ("video",)
    av_tracks = ("video", "audio")
    try:
        assert b"#EXT-X-DISCONTINUITY\n" not in publish(0, video)
        assert b"#EXT-X-DISCONTINUITY\n#EXTINF:1.000,\nsegment1.ts" in publish(1, av_tracks)
        for index in range(2, 8):
            assert b"#EXT-X-MEDIA-SEQUENCE:0" in publish(index, av_tracks)
        assert b"#EXT-X-MEDIA-SEQUENCE:1" in publish(8, av_tracks)
        playlist = publish(9, av_tracks)
        assert b"#EXT-X-MEDIA-SEQUENCE:2" in playlist
        assert b"#EXT-X-DISCONTINUITY-SEQUENCE:1" in playlist
        assert b"#EXT-X-DISCONTINUITY\n" not in playlist
        now += 8.999
        assert cache.snapshot("camera", "segment0.ts") == b"video"
        now += 0.002
        assert cache.snapshot("camera", "segment0.ts") is None
        cache.withdraw("camera")
        cache.register("camera")
        playlist = publish(10, av_tracks)
        assert b"#EXT-X-MEDIA-SEQUENCE:10" in playlist
        assert b"#EXT-X-DISCONTINUITY\n#EXTINF:1.000,\nsegment10.ts" in playlist
    finally:
        asyncio.run(handler.cleanup())


@pytest.mark.parametrize("end", ["resume", "stop", "expire"])
def test_hls_playlist_during_webrtc_recovery(monkeypatch, end):
    """Keep the live window across retries until STOP or the original deadline."""
    now = 100
    monkeypatch.setattr(webrtc, "_hls_time", lambda: now)
    state = WebsocketState(SimpleNamespace())
    state.attach(Mock())
    state.start_webrtc_stream("site", "camera")
    cache = state.hls_cache
    handler = WebRTCHandler(None, {}, lambda _: None, "go2rtc", "127.0.0.1", 0, hls_cache=cache)

    async def scenario():
        nonlocal now
        handler.device_sessions["camera"] = "old"
        handler._init_hls_muxer("camera")
        handler._start_hls_server("camera")
        for i in range(8):
            cache.publish("camera", f"segment{i}.ts", b"video", 1, ("video",), False)
        cache.indices["camera"] = 8
        before = _get(handler, "playlist.m3u8")[2]
        now += 2
        await handler.close_session("old")
        assert "camera" not in handler.hls_muxers
        assert _get(handler, "playlist.m3u8")[::2] == (200, before)
        if end == "stop":
            state.stop_webrtc_stream("site", "camera")
            cache.publish("camera", "segment8.ts", b"late", 1, ("video",), True)
        elif end == "expire":
            now += 13
        else:
            await handler._reset_hls_muxer("camera")
            handler._init_hls_muxer("camera")
            assert _get(handler, "playlist.m3u8")[::2] == (200, before)
            muxer = handler.hls_muxers["camera"]
            assert muxer["segment_index"] == 8
            cache.publish("camera", "segment8.ts", b"new", 1, ("video",), muxer["discontinuity"])
            status, _, body = _get(handler, "playlist.m3u8")
            assert status == 200 and body.count(b"#EXTINF:") == 8
            assert b"#EXT-X-MEDIA-SEQUENCE:1\n" in body
            assert body.count(b"#EXT-X-DISCONTINUITY\n") == 1
            assert b"#EXT-X-DISCONTINUITY\n#EXTINF:1.000,\nsegment8.ts" in body
            return
        assert _get(handler, "playlist.m3u8")[0] == 503
        assert _get(handler, "segment7.ts")[2] == b"video"

    with asyncio.Runner() as runner:
        try:
            runner.run(scenario())
        finally:
            runner.run(handler.cleanup())
