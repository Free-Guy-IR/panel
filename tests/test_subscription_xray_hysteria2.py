import json

import pytest

from app.models.subscription import SubscriptionInboundData, TCPTransportConfig, TLSConfig
from app.subscription.xray import XrayConfiguration

XRAY_TEMPLATE = json.dumps({"outbounds": [{"tag": "DIRECT", "protocol": "freedom"}]})
USER_ID = "11111111-1111-1111-1111-111111111111"
FINALMASK = {
    "udp": [{"type": "salamander", "settings": {"password": "obfs-pw"}}],
    "quicParams": {"brutalUp": "50 mbps", "brutalDown": "100 mbps"},
}


def _inbound(protocol: str, network: str) -> SubscriptionInboundData:
    return SubscriptionInboundData(
        remark="t",
        inbound_tag="T",
        protocol=protocol,
        address="histe.example.com",
        port=445,
        network=network,
        tls_config=TLSConfig(tls="tls", sni="histe.example.com"),
        transport_config=TCPTransportConfig(),
        finalmask=FINALMASK,
        priority=0,
    )


def _render(protocol: str, network: str, settings: dict, remark: str = "r"):
    conf = XrayConfiguration(xray_template_content=XRAY_TEMPLATE)
    conf.add(remark=remark, address="histe.example.com", inbound=_inbound(protocol, network), settings=settings)
    return json.loads(conf.render())


def test_legacy_hysteria_hosts_are_unchanged():
    outbound = _render("hysteria", "hysteria", {"auth": "legacy"})[0]["outbounds"][0]
    assert outbound["streamSettings"]["hysteriaSettings"]["auth"] == "legacy"


def test_other_protocols_are_untouched():
    outbound = _render("vless", "tcp", {"id": USER_ID})[0]["outbounds"][0]
    assert outbound["protocol"] == "vless"
    assert outbound["settings"]["vnext"][0]["users"][0]["id"] == USER_ID


def test_the_legacy_hysteria_builder_still_requires_its_auth_key():
    conf = XrayConfiguration(xray_template_content=XRAY_TEMPLATE)
    with pytest.raises(KeyError):
        conf.add(remark="x", address="h.example.com", inbound=_inbound("hysteria", "hysteria"), settings={})
