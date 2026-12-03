"""Test WebRTC ICE address filtering and webrtc_ip config."""

import aioice.ice
from somfy_protect.webrtc_handler import WebRTCHandler, _filtered_get_host_addresses


def test_filtered_get_host_addresses_with_webrtc_ip():
    handler = WebRTCHandler(None, {}, lambda m: None, webrtc_ip="192.168.1.150")
    try:
        addrs = _filtered_get_host_addresses(True, True)
        assert addrs == ["192.168.1.150"]
    finally:
        import asyncio

        asyncio.run(handler.cleanup())


def test_filtered_get_host_addresses_filtering():
    # Verify that get_host_addresses returns a list without crashing
    addrs = _filtered_get_host_addresses(True, True)
    assert isinstance(addrs, list)
    for addr in addrs:
        assert addr != "127.0.0.1"
