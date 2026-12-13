"""Backend changes should reach the Home Assistant selector before periodic polling."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from business import mqtt
from requests import RequestException


@pytest.mark.parametrize(
    "requested,readbacks",
    [("webrtc", ["evostream", "webrtc"]), ("evostream", ["evostream"]), ("evostream", ["webrtc", "webrtc"])],
)
def test_backend_change_publishes_only_camera_readbacks(monkeypatch, requested, readbacks):
    api, client = Mock(), Mock()
    monkeypatch.setattr(mqtt, "DEVICE_STATE_CACHE", {})
    timer = Mock()
    monkeypatch.setattr(mqtt.threading, "Timer", timer)
    config = {"topic_prefix": "protect"}
    topic = "protect/site/cam/video_backend"
    command = SimpleNamespace(topic=f"{topic}/command", payload=requested.encode())
    api.get_device.side_effect = [
        SimpleNamespace(
            id="cam",
            label="Camera",
            device_definition={"type": "camera"},
            video_backend=value,
            settings={},
            status={"shutter_state": "closed"},
        )
        for value in readbacks
    ]
    mqtt.consume_mqtt_message(command, config, api, client)
    api.action_device.assert_called_once_with(
        site_id="site", device_id="cam", action="change_video_backend", video_backend=requested
    )
    api.get_device.assert_not_called()
    client.client.publish.assert_not_called()
    for expected in readbacks:
        timer.return_value.start.assert_called_once()
        delay, callback = timer.call_args.args
        assert 0 < delay <= 2
        args = timer.call_args.kwargs["args"]
        timer.reset_mock()
        callback(*args)
        published = {entry.args[0]: entry for entry in client.client.publish.call_args_list}
        assert json.loads(published[topic].args[1]) == {"video_backend": expected}
        assert published[topic].kwargs["retain"] is True
        assert json.loads(published["protect/site/cam/state"].args[1]) == {"shutter_state": "closed"}
        client.client.publish.reset_mock()
    timer.assert_not_called()
    assert api.get_device.call_args_list == [call(site_id="site", device_id="cam")] * len(readbacks)
    api.get_devices.assert_not_called()


def test_backend_state_echo_cannot_write_camera_settings():
    api = Mock()
    msg = SimpleNamespace(topic="protect/site/cam/video_backend", payload=b'{"video_backend":"webrtc"}')
    mqtt.consume_mqtt_message(msg, {}, api, Mock())
    assert not api.method_calls


def test_failed_backend_command_does_not_schedule_refresh(monkeypatch):
    timer = Mock()
    monkeypatch.setattr(mqtt.threading, "Timer", timer)
    api = Mock()
    api.action_device.side_effect = RequestException("unavailable")
    msg = SimpleNamespace(topic="protect/site/cam/video_backend/command", payload=b"webrtc")
    mqtt.consume_mqtt_message(msg, {}, api, Mock())
    timer.assert_not_called()
