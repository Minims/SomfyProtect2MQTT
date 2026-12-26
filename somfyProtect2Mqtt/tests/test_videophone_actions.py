"""Handle videophone actions without changing unknown devices or cameras."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from business.mqtt import MqttContext, _handle_action, _handle_snapshot
from requests import HTTPError, Response


@pytest.mark.parametrize(
    "kind,backend,rest",
    [
        ("videophone", None, False),
        ("videophone-v500", None, False),
        ("camera", None, True),
        ("", None, True),
        ("videophone", "evostream", True),
    ],
)
def test_stop_only_skips_rest_for_identified_webrtc_videophone(monkeypatch, kind, backend, rest):
    api, mqtt = Mock(), Mock()
    api.get_device.return_value = SimpleNamespace(video_backend=backend, device_definition={"type": kind})
    context = MqttContext(api, mqtt, {}, ["root", "site", "device", "stream", "command"])
    monkeypatch.setattr("business.mqtt.threading.Timer", Mock())
    assert _handle_action("stream_stop", context)
    mqtt.websocket_state.stop_webrtc_stream.assert_called_once_with("site", "device")
    assert api.action_device.called is rest


def test_stop_releases_local_stream_even_if_device_read_fails():
    api, mqtt = Mock(), Mock()
    api.get_device.side_effect = HTTPError("device unavailable")
    context = MqttContext(api, mqtt, {}, ["root", "site", "device", "stream", "command"])
    with pytest.raises(HTTPError):
        _handle_action("stream_stop", context)
    mqtt.websocket_state.stop_webrtc_stream.assert_called_once_with("site", "device")


@pytest.mark.parametrize(
    "kind,status,handled",
    [("videophone", 400, True), ("camera", 400, False), ("videophone", 401, False), ("videophone", 500, False)],
)
def test_snapshot_rejection_never_publishes_an_old_image(kind, status, handled, caplog):
    api, mqtt = Mock(), Mock()
    response = Response()
    response.status_code = status
    api.camera_refresh_snapshot.side_effect = HTTPError("rejected", response=response)
    api.get_device.return_value = SimpleNamespace(device_definition={"type": kind})
    context = MqttContext(api, mqtt, {}, ["root", "site", "device", "snapshot", "command"])
    if handled:
        assert _handle_snapshot("true", context)
        assert "No fresh snapshot was published" in caplog.text
    else:
        with pytest.raises(HTTPError):
            _handle_snapshot("true", context)
    api.camera_snapshot.assert_not_called()
    mqtt.client.publish.assert_not_called()


@pytest.mark.parametrize("kind", ["videophone", "camera", "allinone"])
def test_supported_snapshot_keeps_refresh_and_fetch(kind):
    api, mqtt = Mock(), Mock()
    api.get_device.return_value = SimpleNamespace(device_definition={"type": kind})
    api.camera_snapshot.return_value = None
    context = MqttContext(api, mqtt, {}, ["root", "site", "device", "snapshot", "command"])
    assert _handle_snapshot("true", context)
    api.camera_refresh_snapshot.assert_called_once_with(site_id="site", device_id="device")
    api.camera_snapshot.assert_called_once_with(site_id="site", device_id="device")
