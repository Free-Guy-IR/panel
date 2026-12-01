import logging
from unittest.mock import patch

import pytest
from aiohttp import web
from grpclib.client import Channel
from grpclib.const import Cardinality, Handler, Status
from grpclib.exceptions import GRPCError
from grpclib.server import Server
from PasarGuardNodeBridge import NodeAPIError
from PasarGuardNodeBridge.aiohttp_compat import LazyClientSession, make_timeout
from PasarGuardNodeBridge.common import service_grpc, service_pb2
from PasarGuardNodeBridge.grpclib import Node as GrpcNode
from PasarGuardNodeBridge.rest import Node as RestNode
from PasarGuardNodeBridge.storage import InMemoryUserSyncStore

from app.fork.operation import speed_push
from tests.fork import speed_contract
from tests.fork.test_speed_wire import NODE_AND_CORE_VECTOR, SHARED_ENTRIES, SHARED_SNAPSHOT

API_KEY = "00000000-0000-0000-0000-000000000000"
SET_USER_SPEEDS = "/service.NodeService/SetUserSpeeds"

pytestmark = pytest.mark.skipif(
    not hasattr(service_pb2, "SetUserSpeedsRequest"),
    reason="the installed bridge has no SetUserSpeedsRequest; it arrives with the bridge pin bump",
)


def _node_answer_bytes() -> bytes:
    return speed_contract.SetUserSpeedsResponse(
        rejected=[speed_contract.SpeedRejection(email="12", backend="xray", reason="revision must not be zero")],
        high_water=SHARED_SNAPSHOT,
        stale=["13"],
    ).SerializeToString()


def _bridge_node(node_class, port: int):
    with patch("ssl.SSLContext.load_verify_locations"):
        return node_class(
            address="127.0.0.1",
            port=port,
            api_port=port,
            server_ca="test",
            api_key=API_KEY,
            node_id=f"speed-wire-{node_class.__module__}",
            user_sync_store=InMemoryUserSyncStore(),
            default_timeout=5,
            logger=logging.getLogger("speed-wire-test"),
        )


class RawRequest:
    def __init__(self, data: bytes):
        self.data = data

    @classmethod
    def FromString(cls, data: bytes):
        return cls(data)


class GrpcNodeServer:
    def __init__(self):
        self.received: list[tuple[bytes, str | None]] = []
        self.failure: GRPCError | None = None
        self.server = Server([self])

    def __mapping__(self):
        return {
            SET_USER_SPEEDS: Handler(
                self.set_user_speeds, Cardinality.UNARY_UNARY, RawRequest, service_pb2.SetUserSpeedsResponse
            )
        }

    async def set_user_speeds(self, stream):
        request = await stream.recv_message()
        self.received.append((request.data, dict(stream.metadata).get("x-api-key")))
        if self.failure is not None:
            raise self.failure
        await stream.send_message(service_pb2.SetUserSpeedsResponse.FromString(_node_answer_bytes()))

    async def __aenter__(self):
        await self.server.start("127.0.0.1", 0)
        self.port = self.server._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc_info):
        self.server.close()
        await self.server.wait_closed()


@pytest.fixture
async def grpc_node():
    async with GrpcNodeServer() as server:
        node = _bridge_node(GrpcNode, server.port)
        channel = Channel("127.0.0.1", server.port)
        node._client = service_grpc.NodeServiceStub(channel)
        try:
            yield server, node
        finally:
            channel.close()
            await node._json_client.close()
            node._close_chan()


@pytest.fixture
async def rest_node():
    seen: dict = {"received": [], "status": 200}

    async def set_user_speeds(request):
        seen["received"].append((request.method, request.path, await request.read(), request.headers.get("x-api-key")))
        if seen["status"] != 200:
            return web.Response(status=seen["status"], text="the node cannot take speed caps")
        return web.Response(body=_node_answer_bytes(), content_type="application/x-protobuf")

    app = web.Application()
    app.router.add_put("/user/speeds", set_user_speeds)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    port = runner.addresses[0][1]
    node = _bridge_node(RestNode, port)
    node._client = LazyClientSession(
        ssl_context=None,
        headers={"Content-Type": "application/x-protobuf", "x-api-key": API_KEY},
        base_url=f"http://127.0.0.1:{port}/",
        timeout=make_timeout(None),
    )
    try:
        yield seen, node
    finally:
        await node._json_client.close()
        await node._client.close()
        await runner.cleanup()


def _read_as_node(answer) -> tuple:
    return (
        [(rejection.email, rejection.backend, rejection.reason) for rejection in answer.rejected],
        answer.high_water,
        list(answer.stale),
    )


NODE_READING = ([("12", "xray", "revision must not be zero")], SHARED_SNAPSHOT, ["13"])


async def test_grpc_carries_exactly_the_node_proto_bytes_both_ways(grpc_node):
    server, node = grpc_node

    answer = await speed_push.send_set_user_speeds(
        node, SHARED_ENTRIES, replace_all=True, snapshot_revision=SHARED_SNAPSHOT
    )

    assert server.received == [(NODE_AND_CORE_VECTOR, API_KEY)]
    assert _read_as_node(answer) == NODE_READING


@pytest.mark.parametrize(
    ("status_code", "unsupported"),
    [(Status.UNIMPLEMENTED, True), (Status.UNAVAILABLE, False), (Status.INTERNAL, False)],
)
async def test_grpc_errors_land_in_the_right_panel_state(grpc_node, status_code, unsupported):
    server, node = grpc_node
    server.failure = GRPCError(status_code, "from the node")

    if unsupported:
        with pytest.raises(speed_push.SpeedCapUnsupported):
            await speed_push.send_set_user_speeds(node, SHARED_ENTRIES)
    else:
        with pytest.raises(NodeAPIError) as raised:
            await speed_push.send_set_user_speeds(node, SHARED_ENTRIES)
        assert raised.value.code not in speed_push.UNSUPPORTED_CODES


async def test_rest_carries_exactly_the_node_proto_bytes_both_ways(rest_node):
    seen, node = rest_node

    answer = await speed_push.send_set_user_speeds(
        node, SHARED_ENTRIES, replace_all=True, snapshot_revision=SHARED_SNAPSHOT
    )

    assert seen["received"] == [("PUT", "/user/speeds", NODE_AND_CORE_VECTOR, API_KEY)]
    assert _read_as_node(answer) == NODE_READING


@pytest.mark.parametrize(("status_code", "unsupported"), [(404, True), (405, True), (503, False), (500, False)])
async def test_rest_errors_land_in_the_right_panel_state(rest_node, status_code, unsupported):
    seen, node = rest_node
    seen["status"] = status_code

    if unsupported:
        with pytest.raises(speed_push.SpeedCapUnsupported):
            await speed_push.send_set_user_speeds(node, SHARED_ENTRIES)
    else:
        with pytest.raises(NodeAPIError) as raised:
            await speed_push.send_set_user_speeds(node, SHARED_ENTRIES)
        assert raised.value.code == status_code


def _spy_timeouts(node, name: str) -> list:
    timeouts = []
    real = getattr(node, name)

    async def spy(*args, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        return await real(*args, **kwargs)

    setattr(node, name, spy)
    return timeouts


async def test_grpc_set_user_speeds_waits_thirty_seconds_not_the_node_default(grpc_node):
    _, node = grpc_node
    timeouts = _spy_timeouts(node, "_handle_grpc_request")

    await speed_push.send_set_user_speeds(node, SHARED_ENTRIES)
    await speed_push.send_set_user_speeds(node, SHARED_ENTRIES, replace_all=True, snapshot_revision=SHARED_SNAPSHOT)

    assert timeouts == [speed_push.SET_USER_SPEEDS_TIMEOUT_SECONDS] * 2 == [30, 30]


async def test_rest_set_user_speeds_waits_thirty_seconds_not_the_node_default(rest_node):
    _, node = rest_node
    timeouts = _spy_timeouts(node, "_make_request")

    await speed_push.send_set_user_speeds(node, SHARED_ENTRIES)
    await speed_push.send_set_user_speeds(node, SHARED_ENTRIES, replace_all=True, snapshot_revision=SHARED_SNAPSHOT)

    assert timeouts == [speed_push.SET_USER_SPEEDS_TIMEOUT_SECONDS] * 2 == [30, 30]
