import asyncio
import random

import pytest
from fastapi import status
from sqlalchemy import update

from app.db.crud.node import create_node as db_create_node
from app.db.models import CoreType, Node, NodeStatus
from app.fork.crud import speed as speed_crud
from app.fork.operation import speed_push
from app.models.node import NodeCreate
from app.utils.crypto import generate_wireguard_keypair
from tests.api import TestSession, client
from tests.api.helpers import auth_headers, create_core, create_group, create_user, delete_user, unique_name
from tests.api.test_bulk_delete_entities import (
    delete_core_if_present,
    delete_db_node,
    delete_group_if_present,
    node_create_payload,
)
from tests.api.test_next_plan_renewal_vs_group_gaining_entitled_inbound import _l2tp_core
from tests.api.test_xray_wireguard import wireguard_config
from tests.fork.speed_helpers import assign, create_level, delete_level, user_speed

XRAY_TAG = "VMess TCP"


@pytest.fixture(autouse=True)
def no_push(monkeypatch):
    monkeypatch.setattr(speed_push, "schedule_push", lambda entries: None)


def _singbox_core(access_token: str, tag: str) -> dict:
    response = client.post(
        "/api/core",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("spd_singbox"),
            "config": {
                "log": {"level": "error"},
                "inbounds": [
                    {
                        "type": "hysteria2",
                        "tag": tag,
                        "listen": "127.0.0.1",
                        "listen_port": random.randint(20000, 60000),
                        "users": [],
                        "tls": {
                            "enabled": True,
                            "alpn": ["h3"],
                            "certificate_path": "/etc/ssl/certs/hy2.crt",
                            "key_path": "/etc/ssl/private/hy2.key",
                        },
                    }
                ],
                "outbounds": [{"type": "direct", "tag": "direct"}],
            },
            "type": "singbox",
            "exclude_inbound_tags": [],
            "fallbacks_inbound_tags": [],
        },
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text
    return response.json()


def _node(primary_core_id: int, additional_core_ids: list[int]) -> int:
    async def _make():
        async with TestSession() as session:
            payload = node_create_payload(unique_name("spd_node"), primary_core_id)
            payload["additional_core_config_ids"] = additional_core_ids
            db_node = await db_create_node(session, NodeCreate(**payload))
            await session.execute(update(Node).where(Node.id == db_node.id).values(status=NodeStatus.connected))
            await session.commit()
            return db_node.id

    return asyncio.run(_make())


def _on_node(access_token: str, username: str, node_id: int) -> dict:
    return next(row for row in user_speed(access_token, username)["per_node"] if row["node_id"] == node_id)


def test_each_node_names_the_cores_that_carry_a_capped_user_without_a_cap(access_token):
    xray = create_core(access_token)
    singbox_tag = unique_name("spd_sb")
    singbox = _singbox_core(access_token, singbox_tag)
    mixed_node = _node(xray["id"], [singbox["id"]])
    singbox_node = _node(singbox["id"], [])
    both = create_group(access_token, inbound_tags=[XRAY_TAG, singbox_tag])
    xray_only = create_group(access_token, inbound_tags=[XRAY_TAG])
    reaches_both = create_user(access_token, group_ids=[both["id"]])
    reaches_xray = create_user(access_token, group_ids=[xray_only["id"]])
    level = create_level(access_token)
    try:
        for user in (reaches_both, reaches_xray):
            assert assign(access_token, user["username"], level["id"]).status_code == status.HTTP_200_OK

        both_on_mixed = _on_node(access_token, reaches_both["username"], mixed_node)
        xray_on_mixed = _on_node(access_token, reaches_xray["username"], mixed_node)
        both_on_singbox = _on_node(access_token, reaches_both["username"], singbox_node)

        assert both_on_mixed["uncapped_backends"] == ["sing-box"]
        assert both_on_mixed["state"] != "not_supported"
        assert xray_on_mixed["uncapped_backends"] == []
        assert xray_on_mixed["state"] != "not_supported"
        assert both_on_singbox["state"] == "not_supported"
        assert both_on_singbox["uncapped_backends"] == ["sing-box"]
    finally:
        for user in (reaches_both, reaches_xray):
            assign(access_token, user["username"], None)
            delete_user(access_token, user["username"])
        for group in (both, xray_only):
            delete_group_if_present(access_token, group["id"])
        for node_id in (mixed_node, singbox_node):
            delete_db_node(node_id)
        for core in (singbox, xray):
            delete_core_if_present(access_token, core["id"])
        delete_level(access_token, level["id"])


@pytest.mark.parametrize(
    ("core_type", "name"),
    [
        (CoreType.wg, "wireguard"),
        (CoreType.openvpn, "openvpn"),
        (CoreType.l2tp, "l2tp"),
        (CoreType.mtproto, "mtproto"),
        (CoreType.singbox, "sing-box"),
    ],
)
def test_a_core_of_another_kind_is_named_only_when_it_carries_the_user(core_type, name):
    reach = speed_crud.CoreReach(core_type, frozenset({"theirs", "mine"}))

    assert speed_crud._uncapped([reach], {"mine"}) == [name]
    assert speed_crud._uncapped([reach], {"elsewhere"}) == []


def test_only_the_wireguard_inbounds_of_an_xray_core_are_named():
    reach = speed_crud.CoreReach(CoreType.xray, frozenset({"vmess", "wg"}), frozenset({"wg"}))

    assert speed_crud._uncapped([reach], {"wg"}) == ["wireguard (xray)"]
    assert speed_crud._uncapped([reach], {"vmess"}) == []
    assert speed_crud._uncapped([reach], {"vmess", "wg"}) == ["wireguard (xray)"]


def test_xray_wireguard_kernel_wireguard_and_l2tp_are_named_from_the_real_cores(access_token):
    secret, _ = generate_wireguard_keypair()
    xray_wg_tag, kernel_tag, l2tp_tag = unique_name("spd_xwg"), unique_name("spd_kwg"), unique_name("spd_l2tp")
    xray_wg = create_core(access_token, config=wireguard_config("xray", xray_wg_tag, secret, ["10.183.0.1/24"]))
    kernel = create_core(access_token, type="wg", config=wireguard_config("wg", kernel_tag, secret, ["10.184.0.1/24"]))
    l2tp = _l2tp_core(access_token, l2tp_tag)
    xray = create_core(access_token)
    wireguard_node = _node(xray_wg["id"], [])
    kernel_node = _node(xray["id"], [kernel["id"], l2tp["id"]])
    everything = create_group(access_token, inbound_tags=[XRAY_TAG, xray_wg_tag, kernel_tag, l2tp_tag])
    vmess_only = create_group(access_token, inbound_tags=[XRAY_TAG])
    reaches_all = create_user(access_token, group_ids=[everything["id"]])
    reaches_vmess = create_user(access_token, group_ids=[vmess_only["id"]])
    level = create_level(access_token)
    try:
        for user in (reaches_all, reaches_vmess):
            assert assign(access_token, user["username"], level["id"]).status_code == status.HTTP_200_OK

        assert _on_node(access_token, reaches_all["username"], wireguard_node)["uncapped_backends"] == [
            "wireguard (xray)"
        ]
        assert _on_node(access_token, reaches_all["username"], kernel_node)["uncapped_backends"] == [
            "l2tp",
            "wireguard",
        ]
        assert _on_node(access_token, reaches_vmess["username"], wireguard_node)["uncapped_backends"] == []
        assert _on_node(access_token, reaches_vmess["username"], kernel_node)["uncapped_backends"] == []
    finally:
        for user in (reaches_all, reaches_vmess):
            assign(access_token, user["username"], None)
            delete_user(access_token, user["username"])
        for group in (everything, vmess_only):
            delete_group_if_present(access_token, group["id"])
        for node_id in (wireguard_node, kernel_node):
            delete_db_node(node_id)
        for core in (xray_wg, kernel, l2tp, xray):
            delete_core_if_present(access_token, core["id"])
        delete_level(access_token, level["id"])
