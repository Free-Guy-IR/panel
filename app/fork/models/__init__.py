from app.fork.models.named_lock import NamedLock
from app.fork.models.node_retirement import NodeRetirement
from app.fork.models.node_stat_ack import NodeStatAck
from app.fork.models.pending_node_removal import PendingNodeRemoval
from app.fork.models.pending_user_resync import PendingUserResync
from app.fork.models.proxy_secret_claim import ProxySecretClaim
from app.fork.models.speed import (
    PerNodeCapStatus,
    SpeedCommitCounter,
    SpeedLevel,
    UserSpeedAssignment,
    user_speed_nodes,
)
from app.fork.models.speed_rules import (
    SpeedFanout,
    SpeedRule,
    SpeedRuleMember,
    UserSpeedGroupCap,
    speed_rule_groups,
    speed_rule_nodes,
)

__all__ = [
    "ConnectionRestriction",
    "NamedLock",
    "NodeInboundUsage",
    "NodeRetirement",
    "NodeStatAck",
    "PendingNodeRemoval",
    "PendingUserResync",
    "PerNodeCapStatus",
    "ProxySecretClaim",
    "SpeedCommitCounter",
    "SpeedFanout",
    "SpeedLevel",
    "SpeedRule",
    "SpeedRuleMember",
    "UserConnectionLimit",
    "UserConnectionState",
    "UserSpeedAssignment",
    "UserSpeedGroupCap",
    "node_additional_cores_association",
    "speed_rule_groups",
    "speed_rule_nodes",
    "user_speed_nodes",
]


def __getattr__(name):
    if name == "node_additional_cores_association":
        from app.fork.models.node_additional_cores import node_additional_cores_association

        return node_additional_cores_association
    if name == "NodeInboundUsage":
        from app.fork.models.node_inbound_usage import NodeInboundUsage

        return NodeInboundUsage
    if name in {"ConnectionRestriction", "UserConnectionLimit", "UserConnectionState"}:
        from app.fork.models.connection import ConnectionRestriction, UserConnectionLimit, UserConnectionState

        return {
            "ConnectionRestriction": ConnectionRestriction,
            "UserConnectionLimit": UserConnectionLimit,
            "UserConnectionState": UserConnectionState,
        }[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
