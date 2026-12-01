"""Test the base class."""

import pytest

from homewizard_energy.errors import UnsupportedError
from homewizard_energy.homewizard_energy import HomeWizardEnergy

pytestmark = [pytest.mark.asyncio]


@pytest.mark.parametrize(
    ("function", "exception"),
    [
        ("device", NotImplementedError),
        ("measurement", NotImplementedError),
        ("telegram", NotImplementedError),
        ("system", NotImplementedError),
        ("state", UnsupportedError),
        ("identify", NotImplementedError),
        ("reboot", UnsupportedError),
        ("batteries", UnsupportedError),
    ],
)
async def test_base_class_raises_notimplementederror(
    function: str, exception: Exception
):
    """Test the base class raises NotImplementedError."""
    with pytest.raises(exception):
        async with HomeWizardEnergy("host") as api:
            await getattr(api, function)()


@pytest.mark.parametrize(
    ("host", "url_host"),
    [
        ("192.168.1.10", "192.168.1.10"),
        ("example.com", "example.com"),
        ("p1meter-ddeeff.local", "p1meter-ddeeff.local"),
        ("2001:db8::1", "[2001:db8::1]"),
        ("fd00::5ecf:7fff:fe12:3456", "[fd00::5ecf:7fff:fe12:3456]"),
    ],
)
async def test_url_host_brackets_ipv6(host: str, url_host: str):
    """Test IPv6 addresses are wrapped in brackets for use in a URL."""
    api = HomeWizardEnergy(host)
    # pylint: disable=protected-access
    assert api._url_host == url_host
    assert api.host == host
