import json

import pytest

from app.models.subscription import SubscriptionInboundData, TCPTransportConfig, TLSConfig
from app.subscription.clash import ClashConfiguration, ClashMetaConfiguration
from app.subscription.links import StandardLinks
from app.subscription.singbox import SingBoxConfiguration
from app.subscription.xray import XrayConfiguration

XRAY_TEMPLATE = json.dumps({"outbounds": [{"tag": "DIRECT", "protocol": "freedom"}]})

SUBSCRIPTION_FORMATS = (
    pytest.param(StandardLinks, lambda conf: conf.links, id="StandardLinks"),
    pytest.param(ClashConfiguration, lambda conf: conf.data["proxies"], id="ClashConfiguration"),
    pytest.param(ClashMetaConfiguration, lambda conf: conf.data["proxies"], id="ClashMetaConfiguration"),
    pytest.param(SingBoxConfiguration, lambda conf: conf.config["outbounds"], id="SingBoxConfiguration"),
    pytest.param(
        lambda: XrayConfiguration(xray_template_content=XRAY_TEMPLATE), lambda conf: conf.config, id="XrayConfiguration"
    ),
)


def _hysteria2_protocol_inbound() -> SubscriptionInboundData:
    return SubscriptionInboundData(
        remark="t",
        inbound_tag="T",
        protocol="hysteria2",
        address="edge.example.com",
        port=443,
        network="tcp",
        tls_config=TLSConfig(tls="tls", sni="edge.example.com"),
        transport_config=TCPTransportConfig(),
        finalmask=None,
        priority=0,
    )


@pytest.mark.parametrize(("make_format", "emitted"), SUBSCRIPTION_FORMATS)
def test_no_subscription_format_registers_a_hysteria2_protocol_builder(make_format, emitted):
    assert "hysteria2" not in make_format().protocol_handlers


@pytest.mark.parametrize(("make_format", "emitted"), SUBSCRIPTION_FORMATS)
def test_a_hysteria2_protocol_inbound_adds_nothing_to_the_subscription(make_format, emitted):
    conf = make_format()
    conf.add("r", "edge.example.com", _hysteria2_protocol_inbound(), {"password": "p"})

    assert emitted(conf) == []
