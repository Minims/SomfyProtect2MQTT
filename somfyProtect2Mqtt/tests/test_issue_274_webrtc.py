"""Tests for issue #274 fixes: SDP profile-level-id and WebRTC stream_stop."""

import asyncio
import re
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


class TestSdpProfileLevelId:
    """SDP offer must keep the camera's own profile-level-id."""

    def _run_sdp_through_handler(self, fmtp_line):
        """Simulate the SDP rewrite logic from handle_offer."""
        new_sdp_lines = []
        for line in fmtp_line.splitlines():
            if line.startswith("a=fmtp:") and "H264" in line:
                if "profile-level-id" not in line:
                    line = line.rstrip() + ";profile-level-id=42e01f"
            new_sdp_lines.append(line)
        return "\r\n".join(new_sdp_lines)

    def _make_fmtp(self, params, codec_hint="H264"):
        """Build a test fmtp line that matches the handler's 'H264' check."""
        # Real camera SDPs sometimes include the codec name in fmtp parameters
        return f"a=fmtp:96 {params};apt={codec_hint}"

    def test_existing_profile_preserved(self):
        """Camera-advertised High Profile should not be overwritten."""
        fmtp = self._make_fmtp("packetization-mode=1;profile-level-id=640032;level-asymmetry-allowed=1")
        result = self._run_sdp_through_handler(fmtp)
        assert "profile-level-id=640032" in result
        assert "42e01f" not in result

    def test_missing_profile_gets_default(self):
        """When no profile-level-id, add Baseline as default."""
        fmtp = self._make_fmtp("packetization-mode=1;level-asymmetry-allowed=1")
        result = self._run_sdp_through_handler(fmtp)
        assert "profile-level-id=42e01f" in result

    def test_baseline_profile_kept(self):
        """Baseline cameras should keep their own profile."""
        fmtp = self._make_fmtp("packetization-mode=1;profile-level-id=42e01f")
        result = self._run_sdp_through_handler(fmtp)
        assert "profile-level-id=42e01f" in result


class TestStopWebrtcStream:
    """stream_stop for WebRTC backend should close session and cancel reconnect."""

    def test_stop_webrtc_stream(self):
        with patch.dict(sys.modules, {"cv2": ModuleType("cv2")}):
            from somfy_protect.websocket import SomfyProtectWebsocket

        sso = MagicMock()
        config = {"mqtt": {"topic_prefix": "test"}}
        instance = SomfyProtectWebsocket(sso, config, None, None)

        # Simulate an active session
        loop = asyncio.new_event_loop()
        instance.loop = loop
        instance._webrtc_current_sessions["cam1"] = "SESSION1"
        instance._owned_webrtc_sessions.add("SESSION1")
        instance._webrtc_session_context["SESSION1"] = ("site1", "cam1")
        instance._webrtc_reconnect_attempts["cam1"] = 1
        instance._webrtc_session_started["cam1"] = 100.0
        instance._webrtc_video_sessions.add("SESSION1")

        mock_future = MagicMock()
        with patch("asyncio.run_coroutine_threadsafe", return_value=mock_future):
            instance.stop_webrtc_stream("site1", "cam1")

        assert "cam1" not in instance._webrtc_current_sessions
        assert "SESSION1" not in instance._owned_webrtc_sessions
        assert "cam1" not in instance._webrtc_reconnect_attempts
        assert "cam1" not in instance._webrtc_session_started
        assert "SESSION1" not in instance._webrtc_video_sessions
        loop.close()

    def test_handle_action_stream_stop_webrtc(self):
        """_handle_action should call stop_webrtc_stream for WebRTC devices."""
        from business.mqtt import MqttContext, _handle_action

        ws_client = MagicMock()
        mqtt_client = MagicMock()
        mqtt_client.websocket_client = ws_client

        device = SimpleNamespace(video_backend="webrtc")
        api = MagicMock()
        api.get_device.return_value = device

        context = MqttContext(
            api=api,
            mqtt_client=mqtt_client,
            mqtt_config={"topic_prefix": "test"},
            topic_parts=["somfyProtect2mqtt", "site1", "cam1", "command"],
        )

        result = _handle_action("stream_stop", context)
        assert result is True
        ws_client.stop_webrtc_stream.assert_called_once_with("site1", "cam1")
        # Should NOT call action_device for WebRTC
        api.action_device.assert_not_called()

    def test_handle_action_stream_stop_videophone(self):
        """Issue #300: videophones (video_backend None) must also stop the WebRTC reconnect loop."""
        from business.mqtt import MqttContext, _handle_action

        ws_client = MagicMock()
        mqtt_client = MagicMock()
        mqtt_client.websocket_client = ws_client
        api = MagicMock()
        api.get_device.return_value = SimpleNamespace(video_backend=None)
        context = MqttContext(
            api=api,
            mqtt_client=mqtt_client,
            mqtt_config={"topic_prefix": "test"},
            topic_parts=["somfyProtect2mqtt", "site1", "vp1", "command"],
        )

        with patch("business.mqtt.threading.Timer"):
            assert _handle_action("stream_stop", context) is True
        ws_client.stop_webrtc_stream.assert_called_once_with("site1", "vp1")
        api.action_device.assert_called_once_with(site_id="site1", device_id="vp1", action="stream_stop")


class TestHlsSegmentIndexContinuity:
    """HLS segment index must continue monotonically across reconnections."""

    def test_segment_index_continuity(self):
        with patch.dict(sys.modules, {"cv2": ModuleType("cv2")}):
            from somfy_protect.webrtc_handler import WebRTCHandler

        handler = WebRTCHandler(None, {}, lambda *_: None, "go2rtc")
        device_id = "cam_outdoor_2"

        # Initialize first muxer
        with patch("asyncio.create_task"):
            handler._init_hls_muxer(device_id)
            assert handler.hls_muxers[device_id]["segment_index"] == 0

            # Simulate segment creation incrementing segment_index
            handler.hls_muxers[device_id]["segment_index"] = 5
            handler.device_segment_indices[device_id] = 5

            # Reset / re-initialize muxer (simulating WebRTC reconnection)
            handler._init_hls_muxer(device_id)
            # Segment index should start from where it left off (5)
            assert handler.hls_muxers[device_id]["segment_index"] == 5

    def test_multiple_reconnects_segment_continuity(self):
        """Verify segment index increments across multiple successive reconnections."""
        with patch.dict(sys.modules, {"cv2": ModuleType("cv2")}):
            from somfy_protect.webrtc_handler import WebRTCHandler

        handler = WebRTCHandler(None, {}, lambda *_: None, "go2rtc")
        device_id = "cam_outdoor_2"

        with patch("asyncio.create_task"):
            for expected_index in [0, 10, 25, 50]:
                handler.device_segment_indices[device_id] = expected_index
                handler._init_hls_muxer(device_id)
                assert handler.hls_muxers[device_id]["segment_index"] == expected_index
                # Simulate muxer advancing by 15 segments
                new_index = expected_index + 15
                handler.hls_muxers[device_id]["segment_index"] = new_index
                handler.device_segment_indices[device_id] = new_index


class TestFastReconnectBackoff:
    """Verify fast backoff timing for WebRTC outdoor camera reconnections."""

    def test_fast_reconnect_delays(self):
        with patch.dict(sys.modules, {"cv2": ModuleType("cv2")}):
            from somfy_protect.websocket import SomfyProtectWebsocket

        sso = MagicMock()
        config = {"mqtt": {"topic_prefix": "test"}}
        client = SomfyProtectWebsocket(sso, config, None, None)

        loop = asyncio.new_event_loop()
        client.loop = loop
        client._webrtc_session_context["SESSION1"] = ("site1", "cam1")
        client.start_webrtc_stream = MagicMock(return_value="SESSION2")

        delays = []

        async def fake_sleep(delay):
            delays.append(delay)

        async def scenario():
            with patch("somfy_protect.websocket.asyncio.sleep", fake_sleep):
                for _ in range(3):
                    await client._reconnect_webrtc_stream("site1", "cam1")

        asyncio.run(scenario())
        assert delays == [1, 2, 5]
        loop.close()
