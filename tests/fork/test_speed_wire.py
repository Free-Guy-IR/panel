import pytest
from google.protobuf.unknown_fields import UnknownFieldSet
from PasarGuardNodeBridge.common import service_pb2

from app.fork.crud import speed as speed_crud
from app.fork.operation import speed_push
from app.fork.speed_wire import SpeedEntry, mbps_to_bps, set_user_speeds_request, speed_email
from app.node.user import _serialize_user_for_node
from tests.fork import speed_contract
from tests.fork.speed_helpers import use_contract_messages

UINT64_MAX = 2**64 - 1
NODE_AND_CORE_VECTOR = bytes.fromhex(
    "0a0b0a0231321080ade20420070a170a0231331080dac40918c096b1022081a0958bf8848a030a060a023134200910011889a0958bf8848a03"
)
SHARED_ENTRIES = [
    SpeedEntry("12", 10_000_000, 0, 7),
    SpeedEntry("13", 20_000_000, 5_000_000, 1_733_000_000_000_001),
    SpeedEntry("14", 0, 0, 9),
]
SHARED_SNAPSHOT = 1_733_000_000_000_009
REQUESTS = [
    ([], False, 0),
    ([], True, 0),
    ([SpeedEntry("7", 10_000_000, 0, 1)], False, 0),
    ([SpeedEntry("7", 10_000_000, 4_000_000, 3), SpeedEntry("12", 0, 0, 4)], True, 9),
    ([SpeedEntry("9" * 20, UINT64_MAX, UINT64_MAX, UINT64_MAX)], True, UINT64_MAX),
    ([SpeedEntry("کاربر", 1, 1, 1), SpeedEntry("", 0, 0, 0)], False, 1),
    ([SpeedEntry(str(user_id), 300_000_000, 0, user_id) for user_id in range(1, 400)], True, 401),
]

needs_bridge = pytest.mark.skipif(
    not hasattr(service_pb2, "SetUserSpeedsRequest"),
    reason="the installed bridge has no SetUserSpeedsRequest; it arrives with the bridge pin bump",
)


def _layout(message) -> dict[str, int]:
    return {field.name: field.number for field in message.DESCRIPTOR.fields}


def _node_proto_request(entries, replace_all, snapshot_revision):
    return speed_contract.SetUserSpeedsRequest(
        entries=[
            speed_contract.SpeedEntry(
                email=entry.email, down_bps=entry.down_bps, up_bps=entry.up_bps, revision=entry.revision
            )
            for entry in entries
        ],
        replace_all=replace_all,
        snapshot_revision=snapshot_revision,
    )


@needs_bridge
def test_the_bridge_messages_carry_the_node_field_numbers():
    for name in ("SpeedEntry", "SetUserSpeedsRequest", "SpeedRejection", "SetUserSpeedsResponse"):
        bridge, contract = _layout(getattr(service_pb2, name)), _layout(getattr(speed_contract, name))
        assert bridge.items() <= contract.items(), name
        assert set(contract) - set(bridge) <= {"inbound_tags"}, name
    assert _layout(service_pb2.BaseInfoResponse)["supports_speed_cap"] == 8


@pytest.mark.skipif(
    not hasattr(service_pb2, "SpeedEntry") or "inbound_tags" not in service_pb2.SpeedEntry.DESCRIPTOR.fields_by_name,
    reason="the installed bridge has no SpeedEntry.inbound_tags; it arrives with the bridge rev 7 pin bump",
)
def test_entry_points_travel_in_field_five_like_the_node_proto():
    entries = [SpeedEntry("12", 10_000_000, 0, 7, ("vless-b", "vless-a"))]

    request = set_user_speeds_request(entries)

    assert _layout(service_pb2.SpeedEntry)["inbound_tags"] == 5
    assert request.SerializeToString(deterministic=True) == speed_contract.SetUserSpeedsRequest(
        entries=[
            speed_contract.SpeedEntry(email="12", down_bps=10_000_000, revision=7, inbound_tags=["vless-b", "vless-a"])
        ]
    ).SerializeToString(deterministic=True)


@needs_bridge
def test_the_request_for_the_shared_entries_is_the_vector_the_node_and_core_decode():
    request = set_user_speeds_request(SHARED_ENTRIES, replace_all=True, snapshot_revision=SHARED_SNAPSHOT)

    assert isinstance(request, service_pb2.SetUserSpeedsRequest)
    assert request.SerializeToString() == NODE_AND_CORE_VECTOR


@needs_bridge
@pytest.mark.parametrize(("entries", "replace_all", "snapshot_revision"), REQUESTS)
def test_requests_are_the_bytes_the_node_proto_gives_the_same_values(entries, replace_all, snapshot_revision):
    request = set_user_speeds_request(entries, replace_all=replace_all, snapshot_revision=snapshot_revision)
    expected = _node_proto_request(entries, replace_all, snapshot_revision).SerializeToString(deterministic=True)

    assert request.SerializeToString(deterministic=True) == expected
    parsed = speed_contract.SetUserSpeedsRequest.FromString(expected)
    assert len(UnknownFieldSet(parsed)) == 0
    assert [(e.email, e.down_bps, e.up_bps, e.revision) for e in request.entries] == [
        (e.email, e.down_bps, e.up_bps, e.revision) for e in entries
    ]


@needs_bridge
@pytest.mark.parametrize("entry", [SpeedEntry("1", -1, 0, 1), SpeedEntry("1", 0, 2**64, 1), SpeedEntry("1", 0, 0, -5)])
def test_values_outside_uint64_are_refused(entry):
    with pytest.raises(ValueError):
        set_user_speeds_request([entry])
    with pytest.raises(ValueError):
        set_user_speeds_request([], snapshot_revision=-1)


class AnsweringNode:
    def __init__(self, answer):
        self.answer = answer
        self.requests = []

    async def set_user_speeds(self, request, timeout=None):
        self.requests.append(request)
        return self.answer


@needs_bridge
async def test_the_panel_reads_the_bridge_answer_as_it_came():
    answer = service_pb2.SetUserSpeedsResponse.FromString(
        speed_contract.SetUserSpeedsResponse(
            rejected=[speed_contract.SpeedRejection(email="12", backend="xray", reason="revision must not be zero")],
            high_water=1_733_000_000_000_009,
            stale=["13"],
        ).SerializeToString()
    )
    node = AnsweringNode(answer)

    read = await speed_push.send_set_user_speeds(
        node, SHARED_ENTRIES, replace_all=True, snapshot_revision=SHARED_SNAPSHOT
    )

    assert read is answer
    assert (read.high_water, list(read.stale)) == (1_733_000_000_000_009, ["13"])
    assert [(r.email, r.backend, r.reason) for r in read.rejected] == [("12", "xray", "revision must not be zero")]
    assert node.requests[0].SerializeToString() == NODE_AND_CORE_VECTOR


async def test_a_bridge_without_the_operation_is_not_supported(monkeypatch):
    monkeypatch.delattr(service_pb2, "SetUserSpeedsRequest", raising=False)

    with pytest.raises(speed_push.SpeedCapUnsupported):
        await speed_push.send_set_user_speeds(AnsweringNode(None), SHARED_ENTRIES)


async def test_a_node_object_without_the_method_is_not_supported():
    with pytest.raises(speed_push.SpeedCapUnsupported):
        await speed_push.send_set_user_speeds(object(), SHARED_ENTRIES)


def test_a_megabit_is_a_million_bits():
    assert mbps_to_bps(10) == 10_000_000
    assert mbps_to_bps(10_000) == 10_000_000_000
    assert mbps_to_bps(None) == 0


@pytest.mark.parametrize("user_id", [1, 42, 9_007_199_254_740_993])
def test_the_entry_email_is_the_node_user_email(user_id):
    assert speed_email(user_id) == _serialize_user_for_node(user_id, {}).email == str(user_id)


def test_a_scope_without_entry_points_sends_an_empty_tag_list_and_never_an_empty_tag(monkeypatch):
    use_contract_messages(monkeypatch)
    everywhere = speed_crud.cap_entry(12, 7, 10, None)
    elsewhere = speed_crud.cap_entry(13, 8, 10, None, speed_crud.Scope(frozenset({99}), ("vless-a",))).for_node(1)
    scoped = speed_crud.cap_entry(14, 9, 10, None, speed_crud.Scope(None, ("vless-a",)))

    request = set_user_speeds_request([everywhere, elsewhere, scoped])

    assert [list(entry.inbound_tags) for entry in request.entries] == [[], [], ["vless-a"]]
    assert request.SerializeToString(deterministic=True) == speed_contract.SetUserSpeedsRequest(
        entries=[
            speed_contract.SpeedEntry(email="12", down_bps=10_000_000, revision=7),
            speed_contract.SpeedEntry(email="13", revision=8),
            speed_contract.SpeedEntry(email="14", down_bps=10_000_000, revision=9, inbound_tags=["vless-a"]),
        ]
    ).SerializeToString(deterministic=True)
    assert all("" not in entry.inbound_tags for entry in request.entries)
