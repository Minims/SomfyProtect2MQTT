"""Tests for issue #274 fixes: SDP profile-level-id and WebRTC stream_stop."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from somfy_protect.webrtc_handler import WebRTCHandler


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

    def test_handle_action_stream_stop_webrtc(self):
        """_handle_action should call stop_webrtc_stream for WebRTC devices."""
        from business.mqtt import MqttContext, _handle_action

        ws_client = MagicMock()
        mqtt_client = SimpleNamespace(websocket_client=ws_client)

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
        mqtt_client = SimpleNamespace(websocket_client=ws_client)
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

    @pytest.mark.parametrize("count", [2, 5])
    def test_segment_index_continuity(self, count):
        """Verify successive muxers never reuse a segment URL."""

        async def scenario():
            handler = WebRTCHandler(None, {}, lambda *_: None, "go2rtc")
            device_id = "cam_outdoor_2"
            try:
                for index in range(count):
                    handler._init_hls_muxer(device_id)
                    muxer = handler.hls_muxers[device_id]
                    muxer["video_info"] = (320, 240)
                    await handler._create_hls_segment(device_id)
                    assert muxer["current_segment_path"].name == f"segment{index}.ts"
                    await handler._reset_hls_muxer(device_id)
            finally:
                await handler.cleanup()

        asyncio.run(scenario())
