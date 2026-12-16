"""Door device adapters (16 Dec 2026).

The business rules (who may enter where and when) live in ``app.services.access`` and know
nothing about vendors. An adapter describes how one kind of device or gateway talks to the
backend. In every supported design the device, or a local gateway beside it, sends the
scanned code to ``POST /devices/access/scan`` with its device key and opens its relay only
on GRANTED. The backend never sends commands to a door.

BioMax N-MULTIBIO500: the protocol, SDK, QR support and relay control are NOT verified (no
official documentation or hardware test yet). Its adapter therefore claims nothing: a
device registered with it is listed for planning, and no vendor command is implemented.
Biometric templates are never copied into this system.
"""

from dataclasses import dataclass, field

from app.models.enums import AccessDeviceAdapter


@dataclass(frozen=True)
class Adapter:
    adapter: AccessDeviceAdapter
    name: str
    verified: bool
    summary: str
    capabilities: dict[str, str] = field(default_factory=dict)


ADAPTERS: dict[str, Adapter] = {
    AccessDeviceAdapter.SIMULATOR: Adapter(
        AccessDeviceAdapter.SIMULATOR,
        "Simulator",
        True,
        "Software stand-in for testing. Scans are entered in the admin app and logged as "
        "simulated. Opens no door.",
        {"scan_codes": "Yes (typed or pasted)", "door_relay": "No", "events": "Yes"},
    ),
    AccessDeviceAdapter.GATEWAY: Adapter(
        AccessDeviceAdapter.GATEWAY,
        "Generic QR gateway",
        True,
        "A QR reader or small computer at the door that posts each scanned code to the "
        "backend with its device key and drives the door relay itself on GRANTED.",
        {"scan_codes": "Yes, via POST /devices/access/scan", "door_relay": "Gateway's own"},
    ),
    AccessDeviceAdapter.BIOMAX: Adapter(
        AccessDeviceAdapter.BIOMAX,
        "BioMax N-MULTIBIO500",
        False,
        "Not verified. Needs the manufacturer's SDK or protocol documentation and a test "
        "on the actual unit before any integration. No commands are sent to it.",
        {
            "network": "Not verified",
            "sdk_or_api": "Not verified",
            "qr_reading": "Not verified",
            "door_relay": "Not verified",
            "remote_authorisation": "Not verified",
            "event_export": "Not verified",
            "biometrics": "Stay on the device; never copied here",
        },
    ),
}


def adapter_for(name: str) -> Adapter:
    return ADAPTERS[name]
