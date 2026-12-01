from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

_FIELD = descriptor_pb2.FieldDescriptorProto


def _message(file_proto, name: str, fields: list[tuple[str, int, int, int, str]]) -> None:
    message = file_proto.message_type.add(name=name)
    for field_name, number, field_type, label, type_name in fields:
        field = message.field.add(name=field_name, number=number, type=field_type, label=label)
        if type_name:
            field.type_name = type_name


def _build_pool() -> descriptor_pool.DescriptorPool:
    file_proto = descriptor_pb2.FileDescriptorProto(
        name="speed_cap_contract.proto", package="speedcapcontract", syntax="proto3"
    )
    optional, repeated = _FIELD.LABEL_OPTIONAL, _FIELD.LABEL_REPEATED
    _message(
        file_proto,
        "SpeedEntry",
        [
            ("email", 1, _FIELD.TYPE_STRING, optional, ""),
            ("down_bps", 2, _FIELD.TYPE_UINT64, optional, ""),
            ("up_bps", 3, _FIELD.TYPE_UINT64, optional, ""),
            ("revision", 4, _FIELD.TYPE_UINT64, optional, ""),
            ("inbound_tags", 5, _FIELD.TYPE_STRING, repeated, ""),
        ],
    )
    _message(
        file_proto,
        "SetUserSpeedsRequest",
        [
            ("entries", 1, _FIELD.TYPE_MESSAGE, repeated, ".speedcapcontract.SpeedEntry"),
            ("replace_all", 2, _FIELD.TYPE_BOOL, optional, ""),
            ("snapshot_revision", 3, _FIELD.TYPE_UINT64, optional, ""),
        ],
    )
    _message(
        file_proto,
        "SpeedRejection",
        [
            ("email", 1, _FIELD.TYPE_STRING, optional, ""),
            ("backend", 2, _FIELD.TYPE_STRING, optional, ""),
            ("reason", 3, _FIELD.TYPE_STRING, optional, ""),
        ],
    )
    _message(
        file_proto,
        "SetUserSpeedsResponse",
        [
            ("rejected", 1, _FIELD.TYPE_MESSAGE, repeated, ".speedcapcontract.SpeedRejection"),
            ("high_water", 2, _FIELD.TYPE_UINT64, optional, ""),
            ("stale", 3, _FIELD.TYPE_STRING, repeated, ""),
        ],
    )
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file_proto)
    return pool


_POOL = _build_pool()


def _class(name: str):
    return message_factory.GetMessageClass(_POOL.FindMessageTypeByName(f"speedcapcontract.{name}"))


SpeedEntry = _class("SpeedEntry")
SetUserSpeedsRequest = _class("SetUserSpeedsRequest")
SpeedRejection = _class("SpeedRejection")
SetUserSpeedsResponse = _class("SetUserSpeedsResponse")
