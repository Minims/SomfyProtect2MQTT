"""Media-side regression tests for session recovery and negotiation."""

import asyncio
import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from aiortc.rtp import RTCP_PSFB_PLI, RtcpPsfbPacket, RtpPacket
from aiortc.sdp import candidate_from_sdp
from somfy_protect.webrtc_handler import WebRTCHandler


@pytest.mark.parametrize("offered,expected", [("passive", "active"), ("actpass", "passive"), ("active", "passive")])
def test_dtls_answer_respects_offered_role(offered, expected):
    offer = f"v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=setup:{offered}\r\n"
    answer = RTCSessionDescription(
        sdp=offer.replace(offered, "passive" if offered == "active" else "active"), type="answer"
    )
    assert f"a=setup:{expected}\r\n" in WebRTCHandler._camera_answer(offer, answer).sdp


def test_pli_on_rtx_uses_primary_ssrc():
    receiver = SimpleNamespace(
        getSynchronizationSources=lambda: [SimpleNamespace(source=222)], _send_rtcp_pli=AsyncMock()
    )
    offer = "v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=ssrc-group:FID 111 222\r\n"
    pc = SimpleNamespace(
        remoteDescription=RTCSessionDescription(sdp=offer, type="offer"),
        getTransceivers=lambda: [SimpleNamespace(kind="video", receiver=receiver)],
    )
    asyncio.run(WebRTCHandler._request_keyframe(pc))
    receiver._send_rtcp_pli.assert_awaited_once_with(111)


def test_ice_route_reports_pair_and_transport_progress_without_addresses(caplog):
    """Make a stalled selected pair distinguishable from overall receive progress."""
    handler = WebRTCHandler(None, {}, lambda _: None)
    pair = SimpleNamespace(
        type="candidate-pair",
        id="private-pair-id",
        localCandidateId="local",
        remoteCandidateId="remote",
        requestsSent=1,
        requestsReceived=2,
        responsesReceived=1,
        consentRequestsSent=3,
        packetsReceived=10,
        bytesReceived=1000,
    )
    transport = SimpleNamespace(
        type="transport", selectedCandidatePairId="pair", packetsReceived=15, bytesReceived=1500
    )
    report = {
        "pair": pair,
        "transport": transport,
        "local": SimpleNamespace(type="local-candidate", candidateType="host", address="192.0.2.1", port=1234),
        "remote": SimpleNamespace(type="remote-candidate", candidateType="host", address="192.0.2.2", port=5678),
    }
    try:
        with caplog.at_level(logging.DEBUG, logger="somfy_protect.webrtc_handler"):
            handler._log_ice_route("session", report, "camera")
            transport.packetsReceived, transport.bytesReceived = 25, 2500
            handler._log_ice_route("session", report, "camera")
            pair.id = "private-replacement-id"
            handler._log_ice_route("session", report, "camera")
        lines = [record.message for record in caplog.records if record.message.startswith("ICE session=")]
        assert "pair_rx_packets=10 pair_rx_bytes=1000 transport_rx_packets=15 transport_rx_bytes=1500" in lines[0]
        assert "pair_rx_packets=10 pair_rx_bytes=1000 transport_rx_packets=25 transport_rx_bytes=2500" in lines[1]
        refs = [re.search(r"pair_ref=([a-f0-9]{12})", line).group(1) for line in lines]
        assert refs[0] == refs[1] and refs[2] != refs[1]
        assert "192.0.2." not in caplog.text and "private-" not in caplog.text
    finally:
        asyncio.run(handler.cleanup())


@pytest.mark.parametrize(
    "discovery,inbound,reason", [(False, 0, "ice_failed"), (True, 1, "ice_failed"), (True, 0, "ice_no_inbound")]
)
def test_ice_failure_cleanup_and_qualification(discovery, inbound, reason):
    report = {
        "pair": SimpleNamespace(type="candidate-pair", requestsSent=8, requestsReceived=inbound, responsesReceived=0)
    }
    pc = SimpleNamespace(
        close=AsyncMock(),
        getStats=AsyncMock(return_value=report),
        iceConnectionState="checking",
        iceGatheringState="complete",
        localDescription=SimpleNamespace(
            sdp="a=candidate:1 1 udp 100 192.0.2.1 1234 typ srflx\r\n" if discovery else ""
        ),
    )
    callback = Mock()
    handler = WebRTCHandler(None, {}, lambda _: True, on_session_failed=callback)
    handler.peer_connections["session"] = pc
    handler.device_sessions["cam"] = "session"

    async def scenario():
        await asyncio.gather(
            handler.fail_session("session", "ice_failed"), handler.fail_session("session", "ice_failed")
        )
        await handler.cleanup()

    asyncio.run(scenario())
    pc.close.assert_awaited_once()
    callback.assert_called_once_with("session", reason)
    assert not handler.device_sessions


@pytest.mark.parametrize("offer_audio", [False, True])
def test_camera_offer_reaches_mqtt_over_local_ice(monkeypatch, offer_audio, caplog):
    """Negotiate an actual camera peer and receive video through the production handler."""

    async def scenario():
        caplog.set_level(logging.DEBUG, logger="somfy_protect.webrtc_handler")
        config = RTCConfiguration(iceServers=[])
        camera = RTCPeerConnection(config)
        messages = []
        frame = asyncio.Event()
        pli = asyncio.Event()
        handler = WebRTCHandler(
            None, {}, messages.append, "mqtt", webrtc_ip="127.0.0.1", on_video_received=lambda _: frame.set()
        )
        monkeypatch.setattr("somfy_protect.webrtc_handler.RTCPeerConnection", lambda **_: RTCPeerConnection(config))
        monkeypatch.setattr("somfy_protect.webrtc_handler.publish_snapshot_bytes", lambda *args: None)
        source = VideoStreamTrack()
        sender = camera.addTrack(source)
        handle_rtcp = sender._handle_rtcp_packet

        async def record_feedback(packet):
            if isinstance(packet, RtcpPsfbPacket) and packet.fmt == RTCP_PSFB_PLI and packet.media_ssrc == sender._ssrc:
                pli.set()
            await handle_rtcp(packet)

        monkeypatch.setattr(sender, "_handle_rtcp_packet", record_feedback)
        if offer_audio:
            camera.addTransceiver("audio", direction="recvonly")
        try:
            await camera.setLocalDescription(await camera.createOffer())
            await handler.handle_offer(
                {
                    "site_id": "home",
                    "device_id": "cam",
                    "session_id": "local",
                    "offer": {"sdp": camera.localDescription.sdp, "type": "offer"},
                }
            )
            for message in messages:
                if message["key"] == "video.webrtc.answer":
                    await camera.setRemoteDescription(RTCSessionDescription(**message["answer"]))
                else:
                    values = message["candidate"]
                    candidate = candidate_from_sdp(values["sdp"].removeprefix("candidate:"))
                    candidate.sdpMid = values["sdpMid"]
                    candidate.sdpMLineIndex = values["sdpMLineIndex"]
                    await camera.addIceCandidate(candidate)
            await asyncio.wait_for(asyncio.gather(frame.wait(), pli.wait()), timeout=6)
            async with asyncio.timeout(4):
                while True:
                    counts = re.findall(
                        r"pair_rx_packets=(\d+) pair_rx_bytes=(\d+) "
                        r"transport_rx_packets=(\d+) transport_rx_bytes=(\d+)",
                        caplog.text,
                    )
                    if any(all(int(value) > 0 for value in sample) for sample in counts):
                        break
                    await asyncio.sleep(0.05)
            assert "ICE session=local route=direct" in caplog.text
            assert "responses_received=" in caplog.text and "consent_sent=" in caplog.text
            # A valid SRTP packet with an unnegotiated PT is silently dropped by aiortc.
            unknown = RtpPacket(payload_type=120, ssrc=12345, payload=b"private-payload").serialize()
            await sender.transport._send_rtp(unknown)
            await sender.transport.transport._send(unknown)
            # Authenticated RTP with padding longer than its payload fails during parsing.
            malformed = RtpPacket(payload_type=120, ssrc=12345, sequence_number=1, payload=b"\xff").serialize()
            await sender.transport._send_rtp(bytes([malformed[0] | 0x20]) + malformed[1:])
            frame.clear()
            await asyncio.wait_for(frame.wait(), timeout=2)
            await handler.close_session("local")
            assert caplog.text.count("RTP routing for session local") == 1
            assert "rejected_by_pt={120: 1}" in caplog.text
            assert "srtp_errors=1 parse_errors=1" in caplog.text
            assert "Inbound video packets=" in caplog.text
            assert "private-payload" not in caplog.text
        finally:
            source.stop()
            await handler.cleanup()
            await camera.close()

    asyncio.run(scenario())


def test_answer_declining_video_closes_peer_before_signaling(monkeypatch):
    async def scenario():
        config = RTCConfiguration(iceServers=[])
        camera = RTCPeerConnection(config)
        camera.addTransceiver("audio", direction="sendonly")
        video = camera.addTransceiver("video", direction="sendonly")
        codecs = video.sender.getCapabilities("video").codecs
        video.setCodecPreferences([c for c in codecs if c.mimeType == "video/H264"])
        sent, failed = Mock(), Mock()
        handler = WebRTCHandler(None, {}, sent, "mqtt", on_session_failed=failed)
        monkeypatch.setattr("somfy_protect.webrtc_handler.RTCPeerConnection", lambda **_: RTCPeerConnection(config))
        try:
            offer = await camera.createOffer()
            sdp = re.sub(r"profile-level-id=[0-9a-f]{6}", "profile-level-id=4d0028", offer.sdp)
            with pytest.raises(ValueError, match="does not accept incoming video"):
                await handler.handle_offer(
                    {
                        "site_id": "home",
                        "device_id": "cam",
                        "session_id": "local",
                        "offer": {"sdp": sdp, "type": "offer"},
                    }
                )
            failed.assert_called_once_with("local", "negotiation_failed")
            sent.assert_not_called()
            assert not handler.peer_connections
        finally:
            await handler.cleanup()
            await camera.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("backend,reason", [("mqtt", "video_stalled"), ("go2rtc", "hls_listener_failed")])
def test_unpublishable_video_releases_the_peer(monkeypatch, backend, reason):
    async def scenario():
        failed = Mock()
        handler = WebRTCHandler(None, {}, lambda _: True, backend, on_session_failed=failed)
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        handler.peer_connections["s"] = pc
        handler.device_sessions["camera"] = "s"
        handler._setup_event_handlers(pc, "s", "site", "camera")
        source = VideoStreamTrack()
        monkeypatch.setattr("somfy_protect.webrtc_handler.HLS_TRACK_WAIT_SECONDS", 0.1)
        monkeypatch.setattr("somfy_protect.webrtc_handler.publish_snapshot_bytes", Mock(side_effect=OSError()))
        monkeypatch.setattr(handler, "_start_hls_server", Mock(side_effect=OSError("address in use")))
        try:
            async with asyncio.timeout(1):
                await pc.listeners("track")[0](source)
            failed.assert_called_once_with("s", reason)
            assert not handler.peer_connections
        finally:
            source.stop()
            await handler.cleanup()

    asyncio.run(scenario())
