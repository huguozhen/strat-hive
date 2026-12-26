from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
import runpy

import pytest


setup = runpy.run_path(str(Path(__file__).parents[1] / "scripts/mcphub/ingress.py"))


def test_single_route_and_optional_compatibility():
    render = setup["render"]
    ip = IPv4Address("192.0.2.2")
    network = IPv4Network("192.0.2.0/24")
    for alias in (True, False):
        cfg = render(ip, network, 18080, "k" * 32, alias)
        assert ("workbuddy" in cfg) == alias and "@" not in cfg
        assert "192[.]0[.]2[.]2" in cfg
        assert "allow 192.0.2.0/24;" in cfg
        assert cfg.count("proxy_pass") == 1 and "hub;" in cfg
        assert "proxy_pass http://$service:3000/mcp/strathive;" in cfg
        assert "Authorization \"Bearer " in cfg
    with pytest.raises(ValueError):
        render(ip, IPv4Network("0.0.0.0/0"), 18080, "k" * 32, False)
    with pytest.raises(ValueError):
        render(ip, network, 18080, "k" * 32 + '"', False)
