from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from PasarGuardNodeBridge.common import service_pb2

BITS_PER_MEGABIT = 1_000_000
BRIDGE_SPEED_MESSAGES = ("SetUserSpeedsRequest", "SpeedEntry")


@dataclass(frozen=True)
class SpeedEntry:
    email: str
    down_bps: int
    up_bps: int
    revision: int
    inbound_tags: tuple[str, ...] = ()
    nodes: frozenset[int] | None = None

    @property
    def clears(self) -> bool:
        return self.down_bps == 0 and self.up_bps == 0

    def for_node(self, node_id: int) -> SpeedEntry:
        if self.nodes is None or node_id in self.nodes:
            return SpeedEntry(self.email, self.down_bps, self.up_bps, self.revision, self.inbound_tags)
        return SpeedEntry(self.email, 0, 0, self.revision)


@dataclass(frozen=True)
class PushPlan:
    fallback: SpeedEntry
    per_node: Mapping[int, SpeedEntry] = field(default_factory=dict)

    @property
    def email(self) -> str:
        return self.fallback.email

    @property
    def revision(self) -> int:
        return self.fallback.revision

    @property
    def down_bps(self) -> int:
        return self.fallback.down_bps

    @property
    def up_bps(self) -> int:
        return self.fallback.up_bps

    @property
    def inbound_tags(self) -> tuple[str, ...]:
        return self.fallback.inbound_tags

    @property
    def nodes(self) -> frozenset[int] | None:
        return self.fallback.nodes

    @property
    def clears(self) -> bool:
        return self.fallback.clears

    def for_node(self, node_id: int) -> SpeedEntry:
        return self.per_node.get(node_id, self.fallback).for_node(node_id)


type SpeedPush = SpeedEntry | PushPlan


def mbps_to_bps(mbps: int | None) -> int:
    return 0 if mbps is None else mbps * BITS_PER_MEGABIT


def speed_email(user_id: int) -> str:
    return str(user_id)


def bridge_speaks_speed_caps() -> bool:
    return all(hasattr(service_pb2, name) for name in BRIDGE_SPEED_MESSAGES)


def bridge_speaks_entry_points() -> bool:
    return bridge_speaks_speed_caps() and "inbound_tags" in service_pb2.SpeedEntry.DESCRIPTOR.fields_by_name


def _wire_entry(entry: SpeedEntry):
    fields = {"email": entry.email, "down_bps": entry.down_bps, "up_bps": entry.up_bps, "revision": entry.revision}
    if entry.inbound_tags:
        fields["inbound_tags"] = list(entry.inbound_tags)
    return service_pb2.SpeedEntry(**fields)


def set_user_speeds_request(entries: Iterable[SpeedEntry], *, replace_all: bool = False, snapshot_revision: int = 0):
    return service_pb2.SetUserSpeedsRequest(
        entries=[_wire_entry(entry) for entry in entries],
        replace_all=replace_all,
        snapshot_revision=snapshot_revision,
    )
