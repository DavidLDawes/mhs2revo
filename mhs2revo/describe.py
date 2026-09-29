"""The capability manifest: structured facts, plus a plain-language description.

Same rule as mhs2core's `_describe_machine()`: the description is generated only
from facts the structured manifest also carries, and says what is off or untested as
plainly as what is on. Pure functions, no I/O - the server gathers the inputs.
"""

from __future__ import annotations

CAPTURE_OUTPUTS = ("depth", "ir", "rgb", "ply")


def summarize_modes(modes: list[dict]) -> list[dict]:
    """Group stream modes by format: [{format, resolutions: ["640x400@10", ...]}]."""
    grouped: dict[str, list[str]] = {}
    for m in modes:
        fps = m.get("fps")
        fps_text = f"@{fps:g}" if isinstance(fps, (int, float)) else ""
        grouped.setdefault(m.get("format", "?"), []).append(f"{m.get('width')}x{m.get('height')}{fps_text}")
    return [{"format": f, "resolutions": r} for f, r in grouped.items()]


def build_capabilities(bridge_info: dict, bridge_caps: dict, *, scan_dir: str | None, turntable: str) -> dict:
    """Combine the bridge's `info` and `capabilities` replies with this server's
    own configuration into the manifest served at device://{id}/capabilities."""
    properties = bridge_caps.get("properties", [])
    streams = bridge_caps.get("streams", {})
    simulated = bridge_info.get("sdk_version") == "FAKE"

    caps = {
        "camera": {
            "model": bridge_info.get("model"),
            "serial": bridge_info.get("serial"),
            "firmware_version": bridge_info.get("firmware_version"),
            "connection": bridge_info.get("connection"),
            "simulated": simulated,
        },
        "streams": {
            kind: {
                "supported": bool(s.get("supported")),
                "modes": s.get("modes", []),
                "summary": summarize_modes(s.get("modes", [])),
            }
            for kind, s in streams.items()
        },
        "properties": properties,
        "untested_properties": sorted(p["name"] for p in properties if not p.get("used_by_3dviewer", True)),
        "capture": {
            "enabled": scan_dir is not None,
            "outputs": bridge_caps.get("capture_outputs", list(CAPTURE_OUTPUTS)),
            "scan_dir": scan_dir,
        },
        "turntable": turntable,
        "verified_on_hardware": False,
        "versions": {
            "bridge": bridge_info.get("bridge_version"),
            "sdk": bridge_info.get("sdk_version"),
        },
    }
    caps["description"] = describe(caps)
    return caps


def describe(caps: dict) -> str:
    cam = caps["camera"]
    parts = []

    who = f"Revopoint {cam.get('model') or 'camera'}"
    if cam.get("serial"):
        who += f" (serial {cam['serial']}"
        who += f", firmware {cam['firmware_version']})" if cam.get("firmware_version") else ")"
    if cam.get("connection"):
        who += f" over {cam['connection'].upper() if cam['connection'] == 'usb' else cam['connection']}"
    parts.append(who + ".")
    if cam.get("simulated"):
        parts.append("SIMULATED: this is the fake bridge, not a real camera; nothing here reflects real hardware.")

    for kind, label in (("depth", "Depth"), ("rgb", "Color")):
        s = caps["streams"].get(kind)
        if not s or not s["supported"]:
            parts.append(f"{label} stream: not supported.")
            continue
        formats = "; ".join(f"{g['format']} {', '.join(g['resolutions'])}" for g in s["summary"])
        parts.append(f"{label} stream: {formats or 'no modes reported'}.")

    props = caps["properties"]
    writable = [p["name"] for p in props if p.get("writable")]
    parts.append(f"{len(writable)} adjustable settings.")
    if caps["untested_properties"]:
        parts.append(
            "Declared by the SDK but never used by 3DViewer, so unknown whether this camera "
            f"honors them: {', '.join(caps['untested_properties'])}."
        )

    capture = caps["capture"]
    if capture["enabled"]:
        parts.append(f"Captures write {', '.join(capture['outputs'])} files into scans under {capture['scan_dir']}.")
    else:
        parts.append("Capture is disabled: MHS_SCAN_DIR is not set.")

    parts.append(f"Turntable: {caps['turntable']}.")
    parts.append(
        "Point clouds are single views; merging views into one object is not implemented. "
        "None of this has been verified against real hardware yet."
    )
    return " ".join(parts)
