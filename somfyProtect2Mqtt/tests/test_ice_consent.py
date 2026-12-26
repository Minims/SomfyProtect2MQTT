"""Exercise Somfy consent handling with actual loopback STUN transactions."""

import asyncio
import copy
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from aioice import Connection, ice, stun


@asynccontextmanager
async def connected_pair(monkeypatch):
    from somfy_protect.ice_consent import configure_consent

    monkeypatch.setattr(ice, "get_host_addresses", lambda **_: ["127.0.0.1"])
    a, b = [Connection(ice_controlling=role, use_ipv6=False) for role in (False, True)]
    receiver = SimpleNamespace(transport=SimpleNamespace(transport=SimpleNamespace(_connection=a)))
    configure_consent(SimpleNamespace(getReceivers=lambda: [receiver, receiver]))
    try:
        await asyncio.gather(a.gather_candidates(), b.gather_candidates())
        for connection, remote in ((a, b), (b, a)):
            connection.remote_username = remote.local_username
            connection.remote_password = remote.local_password
            await connection.add_remote_candidate(remote.local_candidates[0])
            await connection.add_remote_candidate(None)
        await asyncio.gather(a.connect(), b.connect())
        yield a, b
    finally:
        await asyncio.gather(a.close(), b.close())


@pytest.mark.parametrize("delay", [0.9, 1.4, 3.05])
def test_somfy_accepts_delayed_authenticated_reply_without_retransmitting(monkeypatch, delay):
    from somfy_protect.ice_consent import _request_consent

    async def scenario():
        async with connected_pair(monkeypatch) as (a, b):
            pair = a._nominated[1]
            received = []
            respond = b.request_received

            def slow_reply(*args):
                received.append(args[0].transaction_id)
                asyncio.get_running_loop().call_later(delay, respond, *args)

            b.request_received = slow_reply
            baseline = pair.stats.responses_received
            await _request_consent(a, pair)
            assert pair.stats.responses_received == baseline + 1
            assert pair.stats.current_round_trip_time >= delay
            assert len(received) == len(set(received)) == 1
            assert not pair.protocol.transactions
            # The upstream timeout on other connections remains unchanged.
            respond_a = a.request_received
            a.request_received = lambda *args: asyncio.get_running_loop().call_later(delay, respond_a, *args)
            with pytest.raises(stun.TransactionTimeout):
                other = b._nominated[1]
                await b._pair_request(other, b.build_request(other, nominate=False), consent=True)
            await asyncio.sleep(delay)

    asyncio.run(scenario())


@pytest.mark.parametrize("reply", ["missing", "unsigned", "wrong_key", "wrong_method", "wrong_address"])
def test_invalid_or_absent_consent_does_not_count_as_success(monkeypatch, reply):
    from somfy_protect import ice_consent

    monkeypatch.setattr(ice_consent, "CONSENT_RESPONSE_TIMEOUT", 0.1)

    async def scenario():
        async with connected_pair(monkeypatch) as (a, b):
            pair = a._nominated[1]
            baseline = pair.stats.responses_received

            def respond(request, addr, protocol):
                if reply == "missing":
                    return
                response = stun.Message(
                    stun.Method.ALLOCATE if reply == "wrong_method" else stun.Method.BINDING,
                    stun.Class.RESPONSE,
                    transaction_id=request.transaction_id,
                )
                if reply != "unsigned":
                    response.add_message_integrity(b"wrong" if reply == "wrong_key" else b.local_password.encode())
                if reply == "wrong_address":
                    pair.protocol.datagram_received(bytes(response), ("127.0.0.1", 1))
                else:
                    protocol.send_stun(response, addr)

            b.request_received = respond
            with pytest.raises(stun.TransactionTimeout):
                await ice_consent._request_consent(a, pair)
            assert pair.stats.responses_received == baseline
            assert not pair.protocol.transactions

    asyncio.run(scenario())


@pytest.mark.parametrize("forbidden", [False, True])
def test_consent_deadline_and_authenticated_revocation_close_connection(monkeypatch, forbidden):
    from somfy_protect import ice_consent

    monkeypatch.setattr(ice_consent, "CONSENT_INTERVAL", 0.02)
    monkeypatch.setattr(ice_consent, "CONSENT_EXPIRY", 0.2)
    # A response timeout longer than expiry must not extend consent.
    monkeypatch.setattr(ice_consent, "CONSENT_RESPONSE_TIMEOUT", 2)

    async def scenario():
        async with connected_pair(monkeypatch) as (a, b):
            started = asyncio.get_running_loop().time()

            def respond(request, addr, protocol):
                if forbidden:
                    response = stun.Message(
                        stun.Method.BINDING, stun.Class.ERROR, transaction_id=request.transaction_id
                    )
                    response.attributes["ERROR-CODE"] = (403, "Forbidden")
                    response.add_message_integrity(b.local_password.encode())
                    protocol.send_stun(response, addr)

            b.request_received = respond
            async with asyncio.timeout(0.5):
                while not a._closed:
                    await asyncio.sleep(0.005)
            elapsed = asyncio.get_running_loop().time() - started
            assert elapsed < (0.15 if forbidden else 0.27)
            if not forbidden:
                assert elapsed >= 0.19
            assert not a._protocols

    asyncio.run(scenario())


def test_close_cancels_pending_consent_transaction(monkeypatch):
    from somfy_protect import ice_consent

    monkeypatch.setattr(ice_consent, "CONSENT_INTERVAL", 0.02)

    async def scenario():
        async with connected_pair(monkeypatch) as (a, b):
            b.request_received = lambda *_: None
            protocol = a._nominated[1].protocol
            async with asyncio.timeout(1):
                while not protocol.transactions:
                    await asyncio.sleep(0.005)
            await a.close()
            assert not protocol.transactions

    asyncio.run(scenario())


def test_valid_replies_renew_consent_until_the_last_response_expires(monkeypatch):
    from somfy_protect import ice_consent

    monkeypatch.setattr(ice_consent, "CONSENT_INTERVAL", 0.02)
    monkeypatch.setattr(ice_consent, "CONSENT_EXPIRY", 0.2)

    async def scenario():
        async with connected_pair(monkeypatch) as (a, b):
            respond = b.request_received
            timers = []

            def slow_reply(*args):
                timers.append(asyncio.get_running_loop().call_later(0.1, respond, *args))

            b.request_received = slow_reply
            await asyncio.sleep(0.45)
            assert not a._closed
            pair = a._nominated[1]
            assert pair.stats.responses_received >= 4
            for timer in timers:
                timer.cancel()
            b.request_received = lambda *_: None
            async with asyncio.timeout(0.3):
                while not a._closed:
                    await asyncio.sleep(0.005)

    asyncio.run(scenario())


def test_reply_after_transaction_timeout_does_not_restore_consent(monkeypatch):
    from somfy_protect import ice_consent

    monkeypatch.setattr(ice_consent, "CONSENT_RESPONSE_TIMEOUT", 0.1)

    async def scenario():
        async with connected_pair(monkeypatch) as (a, b):
            respond = b.request_received
            b.request_received = lambda *args: asyncio.get_running_loop().call_later(0.15, respond, *args)
            pair = a._nominated[1]
            baseline = pair.stats.responses_received
            with pytest.raises(stun.TransactionTimeout):
                await ice_consent._request_consent(a, pair)
            await asyncio.sleep(0.1)
            assert pair.stats.responses_received == baseline
            assert not pair.protocol.transactions

    asyncio.run(scenario())


def test_reply_for_replaced_pair_does_not_renew_selected_route(monkeypatch):
    from somfy_protect import ice_consent

    monkeypatch.setattr(ice_consent, "CONSENT_INTERVAL", 0.02)
    monkeypatch.setattr(ice_consent, "CONSENT_EXPIRY", 0.2)

    async def scenario():
        async with connected_pair(monkeypatch) as (a, b):
            loop = asyncio.get_running_loop()
            started = loop.time()
            respond = b.request_received

            def first_reply_only(*args):
                b.request_received = lambda *_: None
                loop.call_later(0.1, respond, *args)

            b.request_received = first_reply_only
            pair = a._nominated[1]
            await asyncio.sleep(0.05)
            a._nominated[1] = copy.copy(pair)
            async with asyncio.timeout(0.4):
                while not a._closed:
                    await asyncio.sleep(0.005)
            assert 0.19 <= loop.time() - started < 0.27

    asyncio.run(scenario())


def test_check_spacing_does_not_add_response_latency(monkeypatch):
    from somfy_protect import ice_consent

    monkeypatch.setattr(ice_consent, "CONSENT_INTERVAL", 0.1)
    monkeypatch.setattr(ice_consent.random, "uniform", lambda *_: 1)

    async def scenario():
        async with connected_pair(monkeypatch) as (a, b):
            loop = asyncio.get_running_loop()
            sent_at = []
            respond = b.request_received
            timers = []

            def slow_reply(*args):
                sent_at.append(loop.time())
                timers.append(loop.call_later(0.06, respond, *args))

            b.request_received = slow_reply
            try:
                async with asyncio.timeout(1):
                    while len(sent_at) < 4:
                        await asyncio.sleep(0.005)
                assert all(0.09 <= right - left < 0.14 for left, right in zip(sent_at, sent_at[1:]))
            finally:
                for timer in timers:
                    timer.cancel()

    asyncio.run(scenario())


def test_overlapping_out_of_order_replies_renew_consent_and_keep_phase(monkeypatch):
    """Keep earlier requests pending while newer consent checks are sent."""
    import logging

    from somfy_protect import ice_consent
    from utils.log_filters import _stun_summary

    monkeypatch.setattr(ice_consent, "CONSENT_INTERVAL", 0.03)
    monkeypatch.setattr(ice_consent, "CONSENT_EXPIRY", 0.3)
    monkeypatch.setattr(ice_consent, "CONSENT_RESPONSE_TIMEOUT", 0.3)
    monkeypatch.setattr(ice_consent.random, "uniform", lambda *_: 1)

    async def scenario():
        async with connected_pair(monkeypatch) as (a, b):
            loop = asyncio.get_running_loop()
            requests, replies, timers, summaries = [], [], [], []
            respond = b.request_received
            pair = a._nominated[1]
            send = pair.protocol.send_stun

            def record_send(message, addr):
                record = logging.LogRecord(
                    "aioice.ice", logging.DEBUG, "", 1, "%s %s > %s %s", (a, pair.protocol, addr, message), None
                )
                summaries.append(_stun_summary(record))
                send(message, addr)

            pair.protocol.send_stun = record_send

            def receive(request, addr, protocol):
                requests.append(request.transaction_id)

                def reply():
                    replies.append(request.transaction_id)
                    respond(request, addr, protocol)

                # First request is answered after the next two requests.
                timers.append(loop.call_later(0.11 if len(requests) % 3 == 1 else 0.01, reply))

            b.request_received = receive
            try:
                await asyncio.sleep(0.45)
                assert not a._closed
                assert len(requests) == len(set(requests)) >= 8
                assert replies.index(requests[0]) > replies.index(requests[1])
                assert pair.stats.responses_received >= 8
                assert all("phase=consent" in line for line in summaries)
                await a.close()
                assert not pair.protocol.transactions
            finally:
                for timer in timers:
                    timer.cancel()

    asyncio.run(scenario())


def test_old_route_revocation_does_not_close_new_selected_pair(monkeypatch):
    """Only the currently selected route can revoke its consent."""
    from somfy_protect import ice_consent

    monkeypatch.setattr(ice_consent, "CONSENT_INTERVAL", 0.03)
    monkeypatch.setattr(ice_consent, "CONSENT_EXPIRY", 0.3)

    async def scenario():
        async with connected_pair(monkeypatch) as (a, b), connected_pair(monkeypatch) as (c, d):
            loop = asyncio.get_running_loop()
            old = a._nominated[1]
            new = ice.CandidatePair(old.protocol, c._nominated[1].remote_candidate)
            timers = []

            def revoke_old(request, addr, protocol):
                a._nominated[1] = new
                response = stun.Message(stun.Method.BINDING, stun.Class.ERROR, transaction_id=request.transaction_id)
                response.attributes["ERROR-CODE"] = (403, "Forbidden")
                response.add_message_integrity(b.local_password.encode())
                timers.append(loop.call_later(0.1, protocol.send_stun, response, addr))

            def reply_new(request, addr, protocol):
                response = stun.Message(stun.Method.BINDING, stun.Class.RESPONSE, transaction_id=request.transaction_id)
                response.add_message_integrity(b.local_password.encode())
                protocol.send_stun(response, addr)

            b.request_received = revoke_old
            d.request_received = reply_new
            try:
                await asyncio.sleep(0.2)
                assert new.stats.responses_received >= 1
                assert not a._closed
            finally:
                for timer in timers:
                    timer.cancel()

    asyncio.run(scenario())


def test_event_loop_delay_does_not_extend_consent(monkeypatch):
    """Expiry follows authenticated receipt rather than coroutine resumption."""
    import time

    from somfy_protect import ice_consent

    monkeypatch.setattr(ice_consent, "CONSENT_INTERVAL", 0.02)
    monkeypatch.setattr(ice_consent, "CONSENT_EXPIRY", 0.3)

    async def scenario():
        async with connected_pair(monkeypatch) as (a, b):
            loop = asyncio.get_running_loop()
            protocol = a._nominated[1].protocol
            receive, respond = protocol.datagram_received, b.request_received
            receipts = []

            def delayed_resume(data, addr):
                message = stun.parse_message(data)
                transaction = protocol.transactions.get(message.transaction_id)
                receive(data, addr)
                if getattr(transaction, "is_consent", False) and not receipts:
                    receipts.append(loop.time())
                    time.sleep(0.12)

            protocol.datagram_received = delayed_resume

            def reply_once(*args):
                b.request_received = lambda *_: None
                respond(*args)

            b.request_received = reply_once
            async with asyncio.timeout(0.7):
                while not a._closed:
                    await asyncio.sleep(0.005)
            assert len(receipts) == 1
            assert 0.29 <= loop.time() - receipts[0] < 0.38

    asyncio.run(scenario())
