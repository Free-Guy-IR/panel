from collections.abc import Iterable
from dataclasses import dataclass

from PasarGuardNodeBridge.common import service_pb2

from app.node.user import _serialize_user_for_node

BITS_PER_MEGABIT = 1_000_000
BRIDGE_SPEED_MESSAGES = ("SetUserSpeedsRequest", "SpeedEntry")


@dataclass(frozen=True)
class SpeedEntry:
    email: str
    down_bps: int
    up_bps: int
    revision: int

    @property
    def clears(self) -> bool:
        return self.down_bps == 0 and self.up_bps == 0


def mbps_to_bps(mbps: int | None) -> int:
    return 0 if mbps is None else mbps * BITS_PER_MEGABIT


def speed_email(user_id: int) -> str:
    return _serialize_user_for_node(user_id, {}).email


def bridge_speaks_speed_caps() -> bool:
    return all(hasattr(service_pb2, name) for name in BRIDGE_SPEED_MESSAGES)


def set_user_speeds_request(entries: Iterable[SpeedEntry], *, replace_all: bool = False, snapshot_revision: int = 0):
    return service_pb2.SetUserSpeedsRequest(
        entries=[
            service_pb2.SpeedEntry(
                email=entry.email, down_bps=entry.down_bps, up_bps=entry.up_bps, revision=entry.revision
            )
            for entry in entries
        ],
        replace_all=replace_all,
        snapshot_revision=snapshot_revision,
    )
