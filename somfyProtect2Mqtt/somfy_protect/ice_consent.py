"""Allow delayed Somfy consent replies while enforcing RFC 7675 expiry."""

import asyncio
import logging
import random
from types import MethodType

from aioice import Connection, ice, stun
from aiortc import RTCPeerConnection

LOGGER = logging.getLogger(__name__)
CONSENT_INTERVAL = 5
CONSENT_EXPIRY = 30
CONSENT_RESPONSE_TIMEOUT = CONSENT_EXPIRY


class _ConsentTransaction(stun.Transaction):
    """Keep native STUN authentication and accept only the selected remote pair."""

    is_consent = True

    def __init__(self, request, addr, protocol, key):
        super().__init__(request, addr, protocol, retransmissions=0, integrity_key=key)
        # aioice 0.15.1 has no public per-transaction response timeout.
        self._Transaction__timeout_delay = CONSENT_RESPONSE_TIMEOUT
        self._remote_addr = addr

    def response_received(self, message, addr):
        if addr == self._remote_addr and message.message_method == stun.Method.BINDING:
            message.consent_received_at = asyncio.get_running_loop().time()
            super().response_received(message, addr)


async def _request_consent(connection: Connection, pair: ice.CandidatePair) -> float:
    request = connection.build_request(pair, nominate=False)
    key = connection.remote_password.encode("utf8")
    request.add_message_integrity(key)
    transaction = _ConsentTransaction(request, pair.remote_addr, pair.protocol, key)
    pair.protocol.transactions[request.transaction_id] = transaction
    pair.stats.consent_requests_sent += 1
    started = asyncio.get_running_loop().time()
    try:
        response, _ = await transaction.run()
        received_at = response.consent_received_at
        rtt = received_at - started
        pair.stats.responses_received += 1
        pair.stats.current_round_trip_time = rtt
        pair.stats.total_round_trip_time += rtt
        return received_at
    finally:
        pair.protocol.transactions.pop(request.transaction_id, None)


async def _query_consent(connection: Connection) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CONSENT_EXPIRY
    next_check = loop.time() + random.uniform(0.8, 1.2) * CONSENT_INTERVAL
    pending = {}
    try:
        while True:
            async with asyncio.timeout_at(deadline):
                delay = max(0, next_check - loop.time())
                if pending:
                    done, _ = await asyncio.wait(pending, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
                else:
                    await asyncio.sleep(delay)
                    done = ()
                if loop.time() >= deadline:
                    raise TimeoutError
                revoked = False
                for task in done:
                    pair = pending.pop(task)
                    try:
                        received_at = task.result()
                    except stun.TransactionError as e:
                        if (
                            e.response is not None
                            and e.response.error_code == 403
                            and connection._nominated.get(1) is pair
                        ):
                            revoked = True
                    else:
                        if connection._nominated.get(1) is pair:
                            # A later collection of a completed request must not extend consent.
                            deadline = max(deadline, received_at + CONSENT_EXPIRY)
                if revoked:
                    LOGGER.warning("Somfy ICE consent explicitly revoked")
                    break
                if loop.time() >= next_check:
                    # The 30-second transaction lifetime and 4–6 s cadence bound pending requests.
                    pair = connection._nominated[1]
                    task = asyncio.create_task(_request_consent(connection, pair))
                    pending[task] = pair
                    next_check = loop.time() + random.uniform(0.8, 1.2) * CONSENT_INTERVAL
    except TimeoutError:
        LOGGER.warning("Somfy ICE consent expired after 30 seconds without a valid reply")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        LOGGER.error(f"Somfy ICE consent check failed: {type(e).__name__}")
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    # aioice.close() must not cancel and await this task itself.
    connection._query_consent_task = None
    await connection.close()


def configure_consent(pc: RTCPeerConnection) -> None:
    """Install consent handling on this peer's ICE transports before connecting."""
    connections = {receiver.transport.transport._connection for receiver in pc.getReceivers()}
    for connection in connections:
        if connection._components != {1}:
            raise ValueError("Somfy consent requires single-component ICE")
        connection.query_consent = MethodType(_query_consent, connection)
