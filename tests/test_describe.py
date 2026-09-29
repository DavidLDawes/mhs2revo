"""The capability manifest and its generated description."""

from mhs2revo.describe import build_capabilities, summarize_modes

INFO = {"model": "POP2", "serial": "P2X1", "firmware_version": "1.0", "connection": "usb",
        "bridge_version": "0.1.0", "sdk_version": "V3.2.23"}
CAPS = {
    "streams": {
        "depth": {"supported": True, "modes": [
            {"format": "Z16", "width": 640, "height": 400, "fps": 10},
            {"format": "Z16", "width": 1280, "height": 800, "fps": 5},
            {"format": "Z16Y8Y8", "width": 640, "height": 400, "fps": 10},
        ]},
        "rgb": {"supported": False},
    },
    "properties": [
        {"name": "depth.exposure", "writable": True, "used_by_3dviewer": True},
        {"name": "depth.scale", "writable": False, "used_by_3dviewer": True},
        {"name": "laser.on", "writable": True, "used_by_3dviewer": False},
    ],
    "capture_outputs": ["depth", "ir", "rgb", "ply"],
}


def test_summarize_modes_groups_by_format():
    assert summarize_modes(CAPS["streams"]["depth"]["modes"]) == [
        {"format": "Z16", "resolutions": ["640x400@10", "1280x800@5"]},
        {"format": "Z16Y8Y8", "resolutions": ["640x400@10"]},
    ]


def test_manifest_facts():
    caps = build_capabilities(INFO, CAPS, scan_dir="/scans", turntable="none")
    assert caps["camera"]["serial"] == "P2X1"
    assert not caps["camera"]["simulated"]
    assert caps["untested_properties"] == ["laser.on"]
    assert caps["capture"] == {"enabled": True, "outputs": CAPS["capture_outputs"], "scan_dir": "/scans"}
    assert caps["verified_on_hardware"] is False


def test_description_says_what_is_off_and_untested():
    d = build_capabilities(INFO, CAPS, scan_dir=None, turntable="none configured")["description"]
    assert d.startswith("Revopoint POP2 (serial P2X1, firmware 1.0) over USB.")
    assert "Depth stream: Z16 640x400@10, 1280x800@5; Z16Y8Y8 640x400@10." in d
    assert "Color stream: not supported." in d
    assert "2 adjustable settings." in d
    assert "laser.on" in d
    assert "Capture is disabled" in d
    assert "Turntable: none configured." in d
    assert "None of this has been verified against real hardware yet." in d
    assert "SIMULATED" not in d


def test_fake_bridge_is_called_out():
    caps = build_capabilities({**INFO, "sdk_version": "FAKE"}, CAPS, scan_dir="/s", turntable="none")
    assert caps["camera"]["simulated"]
    assert "SIMULATED" in caps["description"]
