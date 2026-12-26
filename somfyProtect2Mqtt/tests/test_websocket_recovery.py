"""Verify READY replay and qualified connection recovery without camera hardware."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from business import _publish_stream_command_topics
from business.mqtt import MqttContext, _handle_action
from homeassistant.ha_discovery import ha_discovery_devices
from mqtt import MQTTClient
from somfy_protect.websocket import SomfyProtectWebsocket
from somfy_protect.websocket.handlers.video import video_stream_ready
from somfy_protect.websocket.state import WebsocketState

CAMERA = ("site", "camera")
OTHER_CAMERA = ("site", "other")


@pytest.mark.parametrize("shutter", ["closed", "opened", None, "unknown"])
def test_closed_shutter_prevents_stream_requests(monkeypatch, shutter, caplog):
    """Block only an explicit closed state returned by the device API."""
    monkeypatch.setattr("business.mqtt.threading.Timer", Mock())
    api, mqtt = Mock(), Mock()
    api.get_device.return_value = SimpleNamespace(video_backend="webrtc", status={"shutter_state": shutter})
    context = MqttContext(api, mqtt, {}, ["root", *CAMERA, "stream", "command"])
    assert _handle_action("stream_start", context)
    if shutter == "closed":
        api.action_device.assert_not_called()
        mqtt.websocket_state.start_webrtc_stream.assert_not_called()
        mqtt.websocket_state.stop_webrtc_stream.assert_called_once_with(*CAMERA)
        assert "privacy shutter is closed" in caplog.text
    else:
        api.action_device.assert_called_once_with(site_id="site", device_id="camera", action="stream_start")


def test_stream_switch_tracks_playable_video_and_resets_on_restart(monkeypatch):
    """A retained ON must not survive a fresh process without a producer."""
    config = {"topic_prefix": "protect"}
    monkeypatch.setattr("business.mqtt.SUBSCRIBE_TOPICS", set())
    device = SimpleNamespace(
        id="camera",
        mac=None,
        label="Front",
        version="1",
        update_available=False,
        device_definition={"label": "Indoor Camera"},
    )
    switch = ha_discovery_devices("site", device, config, "stream")["config"]
    assert switch["state_topic"] == "protect/site/camera/stream/state"
    assert switch["command_topic"] == "protect/site/camera/stream/command"
    assert not switch.get("optimistic")
    broker = Mock()
    monkeypatch.setattr("mqtt.mqtt.Client", lambda **kwargs: broker)

    def startup():
        mqtt = MQTTClient(config, None)
        state = WebsocketState(mqtt)
        mqtt.websocket_state = state
        _publish_stream_command_topics(mqtt, config, *CAMERA)
        return state

    state = startup()
    ws = Mock()
    state.attach(ws)
    state.start_webrtc_stream(*CAMERA)
    state.record_video(ws, CAMERA)
    state.record_video(ws, CAMERA)
    _publish_stream_command_topics(state.mqtt_client, config, *CAMERA)
    state.mqtt_client.on_connect(None, None, None, 0)
    state.stop_webrtc_stream(*CAMERA)
    state.record_video(ws, CAMERA)
    state.start_webrtc_stream(*CAMERA)
    state.record_video(ws, CAMERA)
    startup()
    states = [
        call.args[1]
        for call in broker.publish.call_args_list
        if call.args[0] == switch["state_topic"] and call.kwargs.get("retain")
    ]
    assert states == ["OFF", "ON", "ON", "OFF", "ON", "OFF"]


def test_evostream_ready_preserves_url_and_sets_switch(monkeypatch):
    """Keep Evostream URLs transient and retain only the switch state."""
    broker = Mock()
    monkeypatch.setattr("mqtt.mqtt.Client", lambda **kwargs: broker)
    config = {"topic_prefix": "protect"}
    mqtt = MQTTClient(config, None)
    client = SimpleNamespace(mqtt_config=config, mqtt_client=mqtt, streaming_config=None)
    video_stream_ready(client, {"site_id": "site", "device_id": "camera", "stream_url": "rtmps://example.invalid"})
    WebsocketState(mqtt).stop_webrtc_stream(*CAMERA)
    assert [(call.args, call.kwargs["retain"]) for call in broker.publish.call_args_list] == [
        (("protect/site/camera/stream", "rtmps://example.invalid"), False),
        (("protect/site/camera/stream/state", "ON"), True),
        (("protect/site/camera/stream/state", "OFF"), True),
    ]


def test_failed_token_load_leaves_no_workers(monkeypatch):
    sso = Mock()
    sso.get_token.side_effect = OSError("Offline")
    start = Mock()
    monkeypatch.setattr(threading.Thread, "start", start)
    for _ in range(3):
        with pytest.raises(OSError):
            SomfyProtectWebsocket(sso, {"mqtt": {}}, None, None)
    start.assert_not_called()


def test_ready_replays_only_current_eligible_intents(monkeypatch):
    app = Mock()
    monkeypatch.setattr("somfy_protect.websocket.WebSocketApp", Mock(return_value=app))
    state = WebsocketState(Mock())
    state.start_webrtc_stream(*CAMERA)
    state.start_webrtc_stream(*OTHER_CAMERA)
    ws = SomfyProtectWebsocket(
        SimpleNamespace(get_token=lambda: {"access_token": "current"}), {"mqtt": {}}, None, None, ws_state=state
    )
    replay = Mock()
    monkeypatch.setattr(ws, "_replay_webrtc_intents", replay)
    try:
        assert state.attach(ws)
        ws._on_open(app)
        asyncio.run_coroutine_threadsafe(ws.on_message(Mock(), '{"key":"websocket.connection.ready"}'), ws.loop).result(
            1
        )
        replay.assert_not_called()
        for _ in range(2):
            asyncio.run_coroutine_threadsafe(
                ws.on_message(app, '{"key":"websocket.connection.ready"}'), ws.loop
            ).result(1)
        replay.assert_called_once()
        ws.run_forever()
        assert app.run_forever.call_args.kwargs["reconnect"] == 0
    finally:
        ws.close()


def test_duplicate_failure_and_healthy_camera_deferral(monkeypatch):
    now = Mock(return_value=0)
    monkeypatch.setattr("somfy_protect.websocket.state.time.monotonic", now)
    state = WebsocketState(Mock())
    ws = Mock()
    state.attach(ws)
    state.start_webrtc_stream(*CAMERA)
    state.start_webrtc_stream(*OTHER_CAMERA)
    assert not state.report_failure(ws, CAMERA, "one", "ice_no_inbound")
    assert not state.report_failure(ws, CAMERA, "one", "ice_no_inbound")
    assert not state.report_failure(ws, CAMERA, "unqualified", "ice_failed")
    assert state.report_failure(ws, CAMERA, "two", "ice_no_inbound")
    state.record_video(ws, OTHER_CAMERA)
    assert state.reserve_recovery() is None
    now.return_value = 120
    state.record_video(ws, OTHER_CAMERA)
    assert state.reserve_recovery() is None
    assert CAMERA in state.suspended


def test_recovery_reserved_once_and_cooldown_survives_replacement(monkeypatch):
    now = Mock(return_value=0)
    monkeypatch.setattr("somfy_protect.websocket.state.time.monotonic", now)
    state = WebsocketState(Mock())
    original = Mock()
    state.attach(original)
    state.start_webrtc_stream(*CAMERA)
    for session in ("one", "two"):
        state.report_failure(original, CAMERA, session, "ice_no_inbound")
    assert state.reserve_recovery() is original
    assert state.reserve_recovery() is None
    state.detach(original)
    replacement = Mock()
    state.attach(replacement)
    for session in ("three", "four"):
        state.report_failure(replacement, CAMERA, session, "ice_no_inbound")
    assert state.reserve_recovery() is None
    assert CAMERA in state.suspended
    assert state.mqtt_client.websocket_client is replacement
    state.detach(original)
    assert state.mqtt_client.websocket_client is replacement


@pytest.mark.parametrize("same_connection", [True, False])
def test_ice_evidence_survives_stop_and_combines_across_cameras_only_on_same_connection(same_connection):
    state = WebsocketState(Mock())
    ws = Mock()
    state.attach(ws)
    state.start_webrtc_stream(*CAMERA)
    assert not state.report_failure(ws, CAMERA, "one", "ice_no_inbound")
    state.stop_webrtc_stream(*CAMERA)
    if not same_connection:
        state.detach(ws)
        ws = Mock()
        state.attach(ws)

    state.start_webrtc_stream(*OTHER_CAMERA)
    assert state.report_failure(ws, OTHER_CAMERA, "two", "ice_no_inbound") is same_connection
    assert state.reserve_recovery() is (ws if same_connection else None)
    assert CAMERA not in state.intents


@pytest.mark.parametrize("camera,elapsed", [(OTHER_CAMERA, 15), (CAMERA, 121)])
def test_announcement_timeout_requires_recent_ice_evidence_for_same_camera(monkeypatch, camera, elapsed):
    now = Mock(return_value=0)
    monkeypatch.setattr("somfy_protect.websocket.state.time.monotonic", now)
    state = WebsocketState(Mock())
    ws = Mock()
    state.attach(ws)
    state.start_webrtc_stream(*CAMERA)
    state.start_webrtc_stream(*OTHER_CAMERA)
    assert not state.report_failure(ws, CAMERA, "one", "ice_no_inbound")

    now.return_value = elapsed
    assert not state.report_failure(ws, camera, "two", "announcement_timeout")
    assert state.reserve_recovery() is None


def test_token_rotation_waits_for_playback_and_pending_start():
    """Reconnect once after the last stream stops, even without ICE failures."""
    state = WebsocketState(Mock())
    ws = Mock(token={"access_token": "old"})
    state.attach(ws)
    assert state.reserve_recovery("old") is None
    assert state.reserve_recovery(None) is None
    state.start_webrtc_stream(*CAMERA)
    state.record_video(ws, CAMERA)
    assert state.reserve_recovery("new") is None
    state.start_webrtc_stream(*OTHER_CAMERA)
    state.stop_webrtc_stream(*CAMERA)
    assert state.reserve_recovery("new") is None
    state.stop_webrtc_stream(*OTHER_CAMERA)
    assert state.reserve_recovery("new") is ws
    assert state.instance is None
    assert state.reserve_recovery("new") is None

    replacement = Mock(token={"access_token": "new"})
    state.attach(replacement)
    assert state.reserve_recovery("new") is None
    state.start_webrtc_stream(*CAMERA)
    state.report_failure(replacement, CAMERA, "one", "ice_no_inbound")
    state.report_failure(replacement, CAMERA, "two", "announcement_timeout")
    assert state.reserve_recovery("new") is replacement


def test_suspended_request_does_not_block_token_rotation():
    """Keep an exhausted stream suspended across a token change."""
    state = WebsocketState(Mock())
    ws = Mock(token={"access_token": "old"})
    state.attach(ws)
    state.start_webrtc_stream(*CAMERA)
    state.suspended.add(CAMERA)
    assert state.reserve_recovery("new") is ws
    assert CAMERA in state.suspended


def test_rebuild_uses_current_token_and_replays_requested_cameras(monkeypatch):
    sso = Mock()
    sso.get_token.side_effect = [{"access_token": "old"}, {"access_token": "new"}]
    old_app, new_app = Mock(), Mock()
    make_app = Mock(side_effect=[old_app, new_app])
    monkeypatch.setattr("somfy_protect.websocket.WebSocketApp", make_app)
    state = WebsocketState(Mock())
    old_ws = SomfyProtectWebsocket(sso, {"mqtt": {}}, None, None, ws_state=state)
    try:
        assert state.attach(old_ws)
        state.start_webrtc_stream(*CAMERA)
        state.start_webrtc_stream(*OTHER_CAMERA)
        old_ws._on_open(old_app)
    finally:
        old_ws.close()
    assert state.mqtt_client.websocket_client is None

    new_ws = SomfyProtectWebsocket(sso, {"mqtt": {}}, None, None, ws_state=state)
    try:
        assert state.attach(new_ws)
        assert old_ws.webrtc_handler.hls_cache is new_ws.webrtc_handler.hls_cache
        state.stop_webrtc_stream(*OTHER_CAMERA)
        new_ws._on_open(new_app)
        assert not new_app.send.called
        ready = '{"key":"websocket.connection.ready"}'
        for app in (old_app, new_app, new_app):
            asyncio.run_coroutine_threadsafe(new_ws.on_message(app, ready), new_ws.loop).result(1)
        new_app.send.assert_called_once()
        assert '"device_id": "camera"' in new_app.send.call_args.args[0]
    finally:
        new_ws.close()
        state.hls_cache.close()
    assert make_app.call_args.args[0].endswith("token=new")


def test_ready_deadline_ignores_pongs(monkeypatch):
    app = Mock()
    disconnected = threading.Event()
    app.close.side_effect = lambda **kwargs: disconnected.set()
    monkeypatch.setattr("somfy_protect.websocket.WebSocketApp", Mock(return_value=app))
    monkeypatch.setattr("somfy_protect.websocket.WEBSOCKET_READY_TIMEOUT", 0.02)
    ws = SomfyProtectWebsocket(SimpleNamespace(get_token=lambda: {"access_token": "test"}), {"mqtt": {}}, None, None)
    try:
        ws._on_open(app)
        ws._on_pong(app, None)
        assert disconnected.wait(1)
        ready = '{"key":"websocket.connection.ready"}'
        asyncio.run_coroutine_threadsafe(ws.on_message(app, ready), ws.loop).result(1)
        assert not ws._ready
    finally:
        ws.close()


def test_explicit_rejection_rechecks_shared_token_on_rebuild(monkeypatch):
    app = Mock()
    make_app = Mock(return_value=app)
    monkeypatch.setattr("somfy_protect.websocket.WebSocketApp", make_app)
    sso = Mock()
    sso.get_token.return_value = {"access_token": "rejected"}
    sso.refresh_rejected_token.return_value = {"access_token": "current"}
    state = WebsocketState(Mock())
    first = SomfyProtectWebsocket(sso, {"mqtt": {}}, None, None, ws_state=state)
    try:
        assert state.attach(first)
        rejection = '{"key":"websocket.error.token"}'
        asyncio.run_coroutine_threadsafe(first.on_message(app, rejection), first.loop).result(1)
        app.close.assert_called_once()
    finally:
        first.close()
    second = SomfyProtectWebsocket(sso, {"mqtt": {}}, None, None, ws_state=state)
    try:
        sso.refresh_rejected_token.assert_called_once_with("rejected")
        assert make_app.call_args.args[0].endswith("token=current")
    finally:
        second.close()
        state.hls_cache.close()


def test_deferred_recovery_runs_if_other_camera_stalls(monkeypatch):
    now = Mock(return_value=0)
    monkeypatch.setattr("somfy_protect.websocket.state.time.monotonic", now)
    state = WebsocketState(Mock())
    ws = Mock()
    state.attach(ws)
    state.start_webrtc_stream(*CAMERA)
    state.start_webrtc_stream(*OTHER_CAMERA)
    for session in ("one", "two"):
        state.report_failure(ws, CAMERA, session, "ice_no_inbound")
    state.record_video(ws, OTHER_CAMERA)
    assert state.reserve_recovery() is None
    now.return_value = 120
    assert state.reserve_recovery() is ws


def test_recovery_quota_and_stop_survive_reconstruction(monkeypatch):
    now = Mock(return_value=0)
    monkeypatch.setattr("somfy_protect.websocket.state.time.monotonic", now)
    state = WebsocketState(Mock())
    state.start_webrtc_stream(*CAMERA)
    for generation in range(3):
        now.return_value = generation * 300
        ws = Mock()
        state.attach(ws)
        for session in ("one", "two"):
            state.report_failure(ws, CAMERA, f"{generation}-{session}", "ice_no_inbound")
        assert state.reserve_recovery() is (ws if generation < 2 else None)
    assert CAMERA in state.suspended
    state.stop_webrtc_stream(*CAMERA)
    assert CAMERA not in state.intents
    assert CAMERA not in state.suspended


def test_stop_during_connection_gap_withdraws_manifest():
    state = WebsocketState(Mock())
    state.hls_cache = Mock()
    state.start_webrtc_stream(*CAMERA)
    state.stop_webrtc_stream(*CAMERA)
    assert CAMERA not in state.intents
    state.hls_cache.withdraw.assert_called_once_with(CAMERA[1])


def test_simultaneous_failures_reserve_one_reconstruction():
    state = WebsocketState(Mock())
    ws = Mock()
    state.attach(ws)
    for camera in (CAMERA, OTHER_CAMERA):
        state.start_webrtc_stream(*camera)
        state.report_failure(ws, camera, "one", "ice_no_inbound")
    barrier = threading.Barrier(2, timeout=1)

    def report_and_reserve(camera):
        state.report_failure(ws, camera, "two", "ice_no_inbound")
        barrier.wait()
        return state.reserve_recovery()

    with ThreadPoolExecutor(max_workers=2) as workers:
        reservations = list(workers.map(report_and_reserve, (CAMERA, OTHER_CAMERA)))
    assert reservations.count(ws) == 1
    assert reservations.count(None) == 1
    assert not state.suspended


def test_rest_start_lost_with_socket_still_makes_a_later_null_ambiguous():
    state = WebsocketState(Mock())
    old, new = Mock(), Mock()
    state.attach(old)
    state.start_webrtc_stream(*CAMERA, "A", use_rest=True)
    state.detach(old)  # Its event loop never dispatched A, but the REST call was sent.
    state.stop_webrtc_stream(*CAMERA)
    state.attach(new)
    state.start_webrtc_stream(*CAMERA, "B", use_rest=True)
    assert old._submit_webrtc.call_args.args[-1] is True
    assert new._submit_webrtc.call_args.args[-1] is False


def test_mqtt_start_preserves_fresh_stream_but_restarts_stale_video(monkeypatch):
    """Ignore duplicate MQTT requests only while the camera delivers video."""
    now = 100
    monkeypatch.setattr("somfy_protect.websocket.state.time.monotonic", lambda: now)
    monkeypatch.setattr("business.mqtt.threading.Timer", Mock())
    state = WebsocketState(Mock())
    ws = Mock()
    state.attach(ws)
    api = Mock()
    api.get_device.return_value = SimpleNamespace(video_backend="webrtc")
    context = MqttContext(api, SimpleNamespace(websocket_state=state), {}, ["root", *CAMERA, "command"])
    assert _handle_action("stream_start", context)
    first = state.intents[CAMERA]
    state.record_video(ws, CAMERA)
    now += 14
    assert _handle_action("stream_start", context)
    assert state.intents[CAMERA] == first
    ws._submit_webrtc.assert_called_once()
    api.action_device.assert_called_once()
    now += 1
    assert _handle_action("stream_start", context)
    assert state.intents[CAMERA] != first
    assert api.action_device.call_count == ws._submit_webrtc.call_count == 2
