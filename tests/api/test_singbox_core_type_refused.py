import random

from fastapi import status

from tests.api import client
from tests.api.helpers import auth_headers, create_core, delete_core, unique_name


def singbox_config() -> dict:
    return {
        "log": {"level": "error"},
        "inbounds": [
            {
                "type": "hysteria2",
                "tag": unique_name("refused_sb"),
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
    }


def singbox_payload(name: str) -> dict:
    return {
        "name": name,
        "config": singbox_config(),
        "type": "singbox",
        "exclude_inbound_tags": [],
        "fallbacks_inbound_tags": [],
    }


def stored_core_types(access_token: str) -> dict[str, str]:
    response = client.get("/api/cores", headers=auth_headers(access_token), params={"limit": 1000})
    assert response.status_code == status.HTTP_200_OK
    return {core["name"]: core["type"] for core in response.json()["cores"]}


def test_a_singbox_core_cannot_be_created(access_token):
    name = unique_name("refused_singbox")
    response = client.post("/api/core", headers=auth_headers(access_token), json=singbox_payload(name))
    if response.status_code == status.HTTP_201_CREATED:
        delete_core(access_token, response.json()["id"])

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.text
    assert "singbox" in response.json()["detail"]
    assert name not in stored_core_types(access_token)


def test_an_existing_core_cannot_be_turned_into_a_singbox_core(access_token):
    core = create_core(access_token)
    try:
        response = client.put(
            f"/api/core/{core['id']}",
            headers=auth_headers(access_token),
            params={"restart_nodes": False},
            json=singbox_payload(core["name"]),
        )
        stored = client.get(f"/api/core/{core['id']}", headers=auth_headers(access_token))
    finally:
        delete_core(access_token, core["id"])

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.text
    assert "singbox" in response.json()["detail"]
    assert stored.status_code == status.HTTP_200_OK
    assert stored.json()["type"] == "xray"
    assert stored.json()["config"] == core["config"]
