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


def _fake_adapters(monkeypatch):
    from types import SimpleNamespace as NS

    import ifaddr

    adapters = [
        NS(name="eth0", ips=[NS(ip="172.20.0.5"), NS(ip=("2001:db8::1", 0, 0)), NS(ip=("fe80::1", 0, 2))]),
        NS(name="docker0", ips=[NS(ip="172.17.0.1")]),
        NS(name="hassio", ips=[NS(ip="172.30.32.1")]),  # HA OS supervisor bridge (#297)
        NS(name="lo", ips=[NS(ip="127.0.0.1"), NS(ip=("::1", 0, 0))]),
        NS(name="eth1", ips=[NS(ip="100.100.1.1")]),
    ]
    monkeypatch.setattr(ifaddr, "get_adapters", lambda: adapters)


def test_filter_keeps_lan_172_and_drops_link_local(monkeypatch):
    _fake_adapters(monkeypatch)
    assert _filtered_get_host_addresses(True, True) == ["172.20.0.5", "2001:db8::1"]


def test_filter_honours_ip_version_flags(monkeypatch):
    _fake_adapters(monkeypatch)
    assert _filtered_get_host_addresses(True, False) == ["172.20.0.5"]
    assert _filtered_get_host_addresses(False, True) == ["2001:db8::1"]
