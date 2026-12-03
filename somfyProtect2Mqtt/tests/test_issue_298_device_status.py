"""Tests for issue #298: device.status and device.doorlock_triggered publishing full merged payloads."""

from unittest.mock import MagicMock, patch

import pytest


def test_device_status_merges_with_cached_state():
    from business.mqtt import cache_device_state
    from somfy_protect.websocket.handlers.device import device_status

    ws_client = MagicMock()
    ws_client.mqtt_config = {"topic_prefix": "test"}

    site_id = "site1"
    device_id = "dev1"

    # Pre-populate cache with full state
    full_state = {
        "hdr_enabled": "True",
        "shutter_state": "opened",
        "battery_level": "50",
        "rlink_quality": "-50",
    }
    cache_device_state(site_id, device_id, full_state)

    message = {
        "site_id": site_id,
        "device_id": device_id,
        "key": "device.status",
        "battery_level": 100,
        "rlink_quality": -48,
        "last_status_at": "2026-12-03T18:28:20.000000Z",
    }

    with patch("somfy_protect.websocket.handlers.device.pulse_motion_sensor"):
        device_status(ws_client, message)

    # Verify mqtt_publish published the merged payload containing hdr_enabled, shutter_state, and updated telemetry
    publish_calls = ws_client.mqtt_client.client.publish.call_args_list
    state_calls = [c for c in publish_calls if f"{site_id}/{device_id}/state" in str(c)]
    assert len(state_calls) == 1

    # Extract published payload
    args, kwargs = state_calls[0]
    payload = kwargs.get("payload") or args[1]
    if isinstance(payload, bytes):
        import json

        payload = json.loads(payload.decode("utf8"))

    assert payload.get("hdr_enabled") == "True"
    assert payload.get("shutter_state") == "opened"
    assert payload.get("battery_level") == "100"
    assert payload.get("rlink_quality") == "-48"
    assert payload.get("last_status_at") == "2026-12-03T18:28:20.000000Z"


def test_device_doorlock_triggered_merges_with_cached_state():
    from business.mqtt import cache_device_state
    from somfy_protect.websocket.handlers.device import device_doorlock_triggered

    ws_client = MagicMock()
    ws_client.mqtt_config = {"topic_prefix": "test"}

    site_id = "site1"
    device_id = "dev_lock"

    cache_device_state(site_id, device_id, {"battery_level": "90", "door_lock_state": "locked"})

    message = {
        "site_id": site_id,
        "device_id": device_id,
        "key": "device.doorlock_triggered",
        "door_lock_status": "unlocked",
    }

    device_doorlock_triggered(ws_client, message)

    publish_calls = ws_client.mqtt_client.client.publish.call_args_list
    state_calls = [c for c in publish_calls if f"{site_id}/{device_id}/state" in str(c)]
    assert len(state_calls) == 1

    args, kwargs = state_calls[0]
    payload = kwargs.get("payload") or args[1]
    if isinstance(payload, bytes):
        import json

        payload = json.loads(payload.decode("utf8"))

    assert payload.get("battery_level") == "90"
    assert payload.get("door_lock_state") == "unlocked"
