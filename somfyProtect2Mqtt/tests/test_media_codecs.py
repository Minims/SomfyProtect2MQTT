"""Exercise the native codecs used by the camera bridge."""

import array
import asyncio
import math
import time
from fractions import Fraction
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import av
import pytest
import somfy_protect.webrtc_handler as webrtc
from aiortc import AudioStreamTrack, VideoStreamTrack
from PIL import Image
from somfy_protect.webrtc_handler import SilenceAudioTrack, WebRTCHandler


class _RealtimeAudioTrack(AudioStreamTrack):
    """Generate camera-rate audio using aiortc's absolute playback clock."""

    def __init__(self):
        super().__init__()
        self.resampler = av.AudioResampler(format="s16", layout="stereo", rate=48000)

    async def recv(self):
        while True:
            frames = self.resampler.resample(await super().recv())
            if frames:
                return frames[0]


class _ToneAudioTrack(_RealtimeAudioTrack):
    async def recv(self):
        frame = await super().recv()
        samples = array.array("h")
        for index in range(frame.samples):
            amplitude = int(6000 * math.sin(2 * math.pi * 440 * (frame.pts + index) / 48000))
            samples.extend((amplitude, amplitude))
        frame.planes[0].update(samples.tobytes().ljust(frame.planes[0].buffer_size, b"\0"))
        return frame


class _DelayedVideoTrack(VideoStreamTrack):
    async def recv(self):
        if not hasattr(self, "_timestamp"):
            await asyncio.sleep(1.2)
        return await super().recv()


def test_live_hls_audio_waits_for_delayed_video_and_preserves_sound():
    _check_live_hls_timestamps(with_audio=True, delayed_video=True)


def test_hls_segment_encodes_and_decodes_video_and_audio():
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        handler._init_hls_muxer("camera")
        muxer = handler.hls_muxers["camera"]
        # Drive segment creation directly, without wall-clock segmentation.
        for task in muxer["tasks"]:
            task.cancel()
        await asyncio.gather(*muxer["tasks"], return_exceptions=True)
        track = SilenceAudioTrack()
        try:
            video = av.VideoFrame.from_image(Image.new("RGB", (320, 240), "red"))
            audio = await track.recv()
            muxer["video_ready"] = muxer["audio_ready"] = True
            muxer["video_info"] = (video.width, video.height)
            muxer["audio_info"] = (len(audio.layout.channels), audio.sample_rate)
            await handler._create_hls_segment("camera")
            assert muxer["video_stream"] is not None
            assert muxer["audio_stream"] is not None
            for index in range(30):
                video.pts = index * 3000
                video.time_base = Fraction(1, 90000)
                for packet in muxer["video_stream"].encode(video):
                    handler._mux_hls_packet(muxer, packet, is_video=True)
                audio.pts = index * audio.samples
                for packet in muxer["audio_stream"].encode(audio):
                    handler._mux_hls_packet(muxer, packet)
            await handler._close_hls_segment("camera")
            cache = handler.hls_cache
            assert b"segment0.ts" in cache.snapshot("camera", "playlist.m3u8")
            with av.open(BytesIO(cache.snapshot("camera", "segment0.ts"))) as container:
                frames = list(container.decode(video=0))
                assert len(frames) == 30
                assert {(frame.width, frame.height) for frame in frames} == {(320, 240)}
            with av.open(BytesIO(cache.snapshot("camera", "segment0.ts"))) as container:
                frames = list(container.decode(audio=0))
                assert frames
                assert all(frame.sample_rate == 48000 for frame in frames)
        finally:
            track.stop()
            await handler.cleanup()

    asyncio.run(scenario())


def test_live_hls_video_timestamps_match_playlist_durations():
    _check_live_hls_timestamps(with_audio=False)


def test_live_hls_audio_and_video_stay_synchronized():
    _check_live_hls_timestamps(with_audio=True)


def test_live_hls_stays_synchronized_during_slow_timestamp_rendering(monkeypatch):
    overlay_timestamp = webrtc._overlay_timestamp

    def slow_overlay(frame, timestamp):
        time.sleep(0.025)
        return overlay_timestamp(frame, timestamp)

    monkeypatch.setattr(webrtc, "_overlay_timestamp", slow_overlay)
    _check_live_hls_timestamps(with_audio=True)


def _check_live_hls_timestamps(with_audio, delayed_video=False):
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        handler._init_hls_muxer("camera")
        muxer = handler.hls_muxers["camera"]
        tracks = [_DelayedVideoTrack() if delayed_video else VideoStreamTrack()]
        readers = [handler._read_video_frames]
        if with_audio:
            tracks.append(_ToneAudioTrack())
            readers.append(handler._read_audio_frames)
        for reader, track in zip(readers, tracks):
            task = asyncio.create_task(reader("camera", track))
            muxer["tasks"].add(task)
            handler.active_tasks.add(task)
            task.add_done_callback(handler.active_tasks.discard)
        try:
            async with asyncio.timeout(10):
                while not handler.hls_cache.snapshot("camera", "segment1.ts"):
                    await asyncio.sleep(0.05)
            previous_video_end = None
            for filename in ("segment0.ts", "segment1.ts"):
                payload = handler.hls_cache.snapshot("camera", filename)
                with av.open(BytesIO(payload)) as container:
                    video_times = [frame.time for frame in container.decode(video=0)]
                assert len(video_times) >= 10
                playlist = handler.hls_cache.snapshot("camera", "playlist.m3u8").decode()
                duration = float(playlist.split(f",\n{filename}")[0].rsplit("#EXTINF:", 1)[1])
                assert 0.5 * duration < video_times[-1] - video_times[0] < 1.5 * duration
                assert all(0 <= later - earlier < 0.2 for earlier, later in zip(video_times, video_times[1:]))
                if previous_video_end is not None:
                    assert 0 <= video_times[0] - previous_video_end < 0.2
                previous_video_end = video_times[-1]
                if with_audio:
                    with av.open(BytesIO(payload)) as container:
                        audio_frames = list(container.decode(audio=0))
                        audio_times = [frame.time for frame in audio_frames]
                        samples = [
                            sample
                            for frame in audio_frames
                            for sample in array.array("f", bytes(frame.planes[0]))[: frame.samples]
                        ]
                        assert math.sqrt(sum(sample * sample for sample in samples) / len(samples)) > 0.05
                    assert len(audio_times) >= 10
                    assert abs(audio_times[-1] - video_times[-1]) < 0.5
        finally:
            for track in tracks:
                track.stop()
            await handler.cleanup()

    asyncio.run(scenario())


def test_hls_rejects_empty_audio_only_and_oversized_segments():
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        cache = handler.hls_cache
        handler._init_hls_muxer("camera")
        muxer = handler.hls_muxers["camera"]
        for task in muxer["tasks"]:
            task.cancel()
        await asyncio.gather(*muxer["tasks"], return_exceptions=True)
        video = av.VideoFrame.from_image(Image.new("RGB", (32, 32), "red"))
        track = SilenceAudioTrack()
        audio = await track.recv()
        muxer["video_info"] = (video.width, video.height)
        muxer["audio_info"] = (len(audio.layout.channels), audio.sample_rate)

        async def segment(index, video_end=None, with_audio=False):
            muxer["video_ready"] = True
            muxer["audio_ready"] = with_audio
            await handler._create_hls_segment("camera")
            if video_end is not None:
                for pts in (0, video_end):
                    video.pts = pts
                    video.time_base = Fraction(1, 90000)
                    for packet in muxer["video_stream"].encode(video):
                        handler._mux_hls_packet(muxer, packet, is_video=True)
            if with_audio:
                for packet in muxer["audio_stream"].encode(audio):
                    handler._mux_hls_packet(muxer, packet)
            await handler._close_hls_segment("camera")
            assert list(Path(muxer["temp_dir"]).iterdir()) == []
            return cache.snapshot("camera", f"segment{index}.ts")

        try:
            assert await segment(0) is None
            assert await segment(1, with_audio=True) is None
            assert cache.snapshot("camera", "playlist.m3u8") == b""
            # Without encoded packet durations, the nominal last-frame duration is 1/30 s.
            assert await segment(2, 221910)
            playlist = cache.snapshot("camera", "playlist.m3u8")
            assert b"#EXTINF:2.499,\nsegment2.ts\n" in playlist
            assert await segment(3) is None
            assert cache.snapshot("camera", "playlist.m3u8") == playlist
            assert await segment(4, 222000) is None
            assert cache.snapshot("camera", "playlist.m3u8") == playlist
            assert await segment(5, 87000)
            playlist = cache.snapshot("camera", "playlist.m3u8")
            assert b"#EXT-X-MEDIA-SEQUENCE:0" in playlist
            assert b"#EXT-X-TARGETDURATION:2" in playlist
            assert b"#EXT-X-DISCONTINUITY\n#EXTINF:1.000,\nsegment5.ts" in playlist
        finally:
            track.stop()
            await handler.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["flush", "close", "read"])
def test_hls_finalization_failures_clear_resources_and_preserve_publication(monkeypatch, stage):
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        handler._init_hls_muxer("camera")
        muxer = handler.hls_muxers["camera"]
        for task in muxer["tasks"]:
            task.cancel()
        await asyncio.gather(*muxer["tasks"], return_exceptions=True)
        cache = handler.hls_cache
        cache.publish("camera", "old.ts", b"video", 1, ("video",), False)
        old_playlist = cache.snapshot("camera", "playlist.m3u8")
        segment = Path(muxer["temp_dir"]) / "segment0.ts"
        segment.write_bytes(b"unfinished")
        container = Mock()
        video_stream = Mock()
        video_stream.encode.return_value = []
        muxer.update(
            container=container,
            video_stream=video_stream,
            current_segment_path=segment,
            segment_start_time=1,
            video_muxed=True,
            packet_start=0,
            packet_end=1,
        )
        error = OSError(stage)
        if stage == "flush":
            video_stream.encode.side_effect = error
        elif stage == "close":
            container.close.side_effect = error
        else:
            monkeypatch.setattr(Path, "read_bytes", Mock(side_effect=error))

        try:
            with pytest.raises(OSError, match=stage):
                await handler._close_hls_segment("camera")
            container.close.assert_called_once()
            assert all(
                muxer[key] is None for key in ("container", "video_stream", "audio_stream", "segment_start_time")
            )
            assert not segment.exists()
            assert cache.snapshot("camera", "playlist.m3u8") == old_playlist
        finally:
            await handler.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["blocked_recv", "oversized_segments", "close_error"])
def test_hls_video_failure_is_reported_once_while_audio_and_loop_progress(monkeypatch, failure):
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        handler.device_sessions["camera"] = "session"
        handler.peer_connections["session"] = AsyncMock()
        handler.hls_segment_duration = 0.06
        monkeypatch.setattr(webrtc, "HLS_VIDEO_TIMEOUT", 0.6)
        handler.fail_session = AsyncMock(wraps=handler.fail_session)
        track = VideoStreamTrack()
        audio_track = SilenceAudioTrack()
        never = asyncio.Event()
        frames = 0
        audio_frames = 0
        closes = 0
        recv, recv_audio = track.recv, audio_track.recv
        close_segment = handler._close_hls_segment

        async def receive_video():
            nonlocal frames
            frames += 1
            if failure == "blocked_recv" and frames > 1:
                await never.wait()
            return await recv()

        async def receive_audio():
            nonlocal audio_frames
            audio_frames += 1
            return await recv_audio()

        async def close(device_id):
            nonlocal closes
            closes += 1
            muxer = handler.hls_muxers[device_id]
            if failure == "oversized_segments" and closes > 1 and muxer["packet_start"] is not None:
                muxer["packet_end"] = muxer["packet_start"] + 3
            if failure == "close_error" and closes == 2:
                monkeypatch.setattr(Path, "read_bytes", Mock(side_effect=OSError("read failure")))
            await close_segment(device_id)

        track.recv = receive_video
        audio_track.recv = receive_audio
        handler._close_hls_segment = close
        handler._init_hls_muxer("camera")
        muxer = handler.hls_muxers["camera"]
        for reader, source in ((handler._read_video_frames, track), (handler._read_audio_frames, audio_track)):
            task = asyncio.create_task(reader("camera", source))
            muxer["tasks"].add(task)
        saw_publication = False
        heartbeats = 0
        try:
            async with asyncio.timeout(3):
                while "session" in handler.peer_connections:
                    saw_publication |= bool(handler.hls_cache.snapshot("camera", "playlist.m3u8"))
                    heartbeats += 1
                    await asyncio.sleep(0.005)
            assert saw_publication
            assert audio_frames >= 3
            assert heartbeats >= 3
            if failure == "oversized_segments":
                assert closes >= 3
            reason = "hls_muxer_failed" if failure == "close_error" else "video_stalled"
            handler.fail_session.assert_awaited_once_with("session", reason)
            assert handler.hls_cache.snapshot("camera", "playlist.m3u8") == b""
            assert handler.hls_cache.snapshot("camera", "segment0.ts")
        finally:
            track.stop()
            audio_track.stop()
            await handler.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize("source", ["pause", "loss", "fast"])
def test_hls_audio_stays_in_sync_when_source_timing_changes(source):
    async def scenario():
        handler = WebRTCHandler(None, {}, lambda message: None, "go2rtc")
        video, audio = VideoStreamTrack(), SilenceAudioTrack()
        receive_audio = audio.recv
        frames = 0

        async def receive_with_drift():
            nonlocal frames
            frames += 1
            if source == "pause" and frames == 45:
                await asyncio.sleep(1.75)
            elif source == "loss":
                await receive_audio()  # Lose every other frame without a long pause (#317).
            return await receive_audio()

        if source == "fast":
            audio.samples_per_frame *= 2
        audio.recv = receive_with_drift
        handler._init_hls_muxer("camera")
        for reader, track in ((handler._read_video_frames, video), (handler._read_audio_frames, audio)):
            task = asyncio.create_task(reader("camera", track))
            handler.hls_muxers["camera"]["tasks"].add(task)
        cache = handler.hls_cache
        try:
            async with asyncio.timeout(6):
                while not (payload := cache.snapshot("camera", "segment3.ts")):
                    await asyncio.sleep(0.02)
            assert all(cache.snapshot("camera", f"segment{i}.ts") for i in range(3))

            def endpoint(kind):
                with av.open(BytesIO(payload)) as container:
                    frames = list(container.decode(**{kind: 0}))
                    assert frames
                    return frames[-1].time

            assert abs(endpoint("video") - endpoint("audio")) < 0.5
        finally:
            video.stop()
            audio.stop()
            await handler.cleanup()

    asyncio.run(scenario())
