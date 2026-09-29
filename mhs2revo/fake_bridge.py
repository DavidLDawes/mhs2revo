"""A stand-in for revo-bridge: same protocol, a synthetic camera, no SDK, no hardware.

    python -m mhs2revo.fake_bridge

It lets the whole server run in CI and on a machine with no camera - the same role
mhs2core's mocked transport plays. It proves mhs2revo's own logic and nothing about a
real camera: its stream modes, property ranges and behavior are guesses modelled on
the SDK headers and 3DViewer, not measurements. Its ready event reports
`"sdk_version": "FAKE"`, and the server says so wherever it describes the camera.

It follows `3DViewer/src/csbridge/README.md` (protocol 1): the same commands, error
codes, file names and file formats (16-bit depth PNG, 8-bit IR PNGs, RGB PNG, binary
PLY with normals). Differences are bugs in the fake.

Test hooks (environment variables):
    FAKE_BRIDGE_CAMERAS      number of cameras to report (default 1)
    FAKE_BRIDGE_EXIT_AFTER   exit (simulating a crash) after this many requests
    FAKE_BRIDGE_HANG_ON      never answer this command (simulating a stuck SDK call)
and two commands a real bridge doesn't have:
    _fake_unplug             emits camera_removed for the connected camera
    _fake_plug               emits camera_added for it again
"""

from __future__ import annotations

import json
import math
import os
import struct
import sys
import threading
import time
import zlib
from pathlib import Path

PROTOCOL = 1
VERSION = "fake-0.1.0"

W, H = 64, 40            # depth resolution (small: the fake writes real files)
RGB_W, RGB_H = 32, 20
DEPTH_SCALE = 0.1        # mm per raw unit
PLANE_RAW = 5000         # the synthetic scene: a plane 500 mm away...
BUMP_RAW = 4500          # ...with a nearer square in the middle

_out_lock = threading.Lock()


def emit(obj: dict) -> None:
    line = json.dumps(obj, separators=(",", ":"))
    with _out_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


class Fail(Exception):
    def __init__(self, code: str, message: str, sdk_error: str | None = None):
        super().__init__(message)
        self.code, self.message, self.sdk_error = code, message, sdk_error

    def to_json(self) -> dict:
        err = {"code": self.code, "message": self.message}
        if self.sdk_error:
            err["sdk_error"] = self.sdk_error
            err["sdk_code"] = {"NOT_SUPPORT": 8, "FRAME_TIMEOUT": 7}.get(self.sdk_error, 14)
        return err


# ------------------------------------------------------------------ file writers

def _png(width: int, height: int, bit_depth: int, color_type: int, rows: list[bytes]) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + row for row in rows)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def _depth_map() -> list[int]:
    depth = []
    for v in range(H):
        for u in range(W):
            inside = W // 4 <= u < 3 * W // 4 and H // 4 <= v < 3 * H // 4
            depth.append(BUMP_RAW if inside else PLANE_RAW)
    depth[0] = 0  # one invalid pixel, as real depth maps have holes
    return depth


def _intrinsics(width: int, height: int) -> dict:
    f = width * 0.9
    return {"width": width, "height": height, "fx": f, "fy": f, "cx": width / 2, "cy": height / 2}


# ----------------------------------------------------------------------- camera

PROPERTIES = [
    # name, type, readable, writable, used_by_3dviewer, units, range
    ("depth.gain", "float", True, True, True, "", (1.0, 16.0, 1.0)),
    ("depth.exposure", "float", True, True, True, "us", (3000.0, 60000.0, 1.0)),
    ("depth.frame_time", "float", True, True, True, "", None),
    ("rgb.gain", "float", True, True, True, "", (0.0, 100.0, 1.0)),
    ("rgb.auto_exposure", "bool", True, True, True, "", None),
    ("rgb.auto_white_balance", "bool", True, True, True, "", None),
    ("rgb.white_balance", "float", True, True, True, "", (2800.0, 6500.0, 1.0)),
    ("depth.scale", "float", True, False, True, "mm/unit", None),
    ("depth.range", "range", True, True, True, "mm", None),
    ("depth.roi", "roi", True, True, True, "percent", None),
    ("depth.auto_exposure_mode", "enum", True, True, True, "", None),
    ("depth.hdr_mode", "enum", True, True, True, "", None),
    ("depth.contrast_min", "int", True, True, True, "", None),
    ("trigger_mode", "enum", True, True, True, "", None),
    ("rgb.exposure_time", "int", True, True, True, "us", None),
    ("cpu_temperature", "int", True, False, False, "degC", None),
    ("gyro_supported", "bool", True, False, False, "", None),
    ("fast_scan_mode", "bool", True, True, False, "", None),
    ("multiframe_fusion", "bool", True, True, False, "", None),
    ("fringe_pattern", "enum", True, True, False, "", None),
    ("led", "int", True, True, False, "", None),
    ("led_ctrl", "led_ctrl", False, True, False, "", None),
    ("laser.on", "int", True, True, False, "", None),
    ("laser.brightness", "int", True, True, False, "", None),
]
ENUMS = {
    "depth.auto_exposure_mode": ["close", "fix_frametime", "high_quality", "foreground"],
    "depth.hdr_mode": ["off", "high_reflect", "low_reflect", "all_reflect"],
    "trigger_mode": ["off", "hardware", "software"],
    "fringe_pattern": ["standard", "standard_white_added", "multi_depth", "multi_depth_white_added",
                       "multi_depth_double_white_added", "3freq4step", "3freq4step_multi_depth"],
}
DEPTH_MODES = [("Z16", W, H, 10.0), ("Z16Y8Y8", W, H, 10.0), ("PAIR", W, H, 10.0)]
RGB_MODES = [("RGB8", RGB_W, RGB_H, 10.0), ("MJPG", RGB_W, RGB_H, 10.0)]
# properties this fake pretends the camera refuses, to exercise SDK_ERROR paths
UNSUPPORTED = {"laser.on", "laser.brightness", "led", "fast_scan_mode"}


class FakeCamera:
    def __init__(self, cameras: int):
        self.cameras = [
            {"name": "3DCamera", "serial": f"FAKEPOP2{i:04d}", "unique_id": f"usb-{i}",
             "firmware_version": "fake-fw", "algorithm_version": "fake-alg", "model": "POP2 (fake)",
             "connection": "usb"}
            for i in range(cameras)
        ]
        self.connected: dict | None = None
        self.unplugged: set[str] = set()
        self.depth_stream: dict | None = None
        self.rgb_stream: dict | None = None
        self.values = {
            "depth.gain": 1.0, "depth.exposure": 7000.0, "depth.frame_time": 100.0, "rgb.gain": 10.0,
            "rgb.auto_exposure": True, "rgb.auto_white_balance": True, "rgb.white_balance": 4500.0,
            "depth.scale": DEPTH_SCALE, "depth.range": {"min": 50, "max": 2000},
            "depth.roi": {"left": 0, "top": 0, "right": 100, "bottom": 100},
            "depth.auto_exposure_mode": "close", "depth.hdr_mode": "off", "depth.contrast_min": 5,
            "trigger_mode": "off", "rgb.exposure_time": 10000, "cpu_temperature": 42,
            "gyro_supported": False, "multiframe_fusion": False, "fringe_pattern": "multi_depth_white_added",
        }
        self.soft_triggers = 0

    # -------------------------------------------------------------- helpers

    def _visible(self) -> list[dict]:
        return [c for c in self.cameras if c["serial"] not in self.unplugged]

    def _status(self, cam: dict) -> str:
        return "connected_by_this_process" if self.connected is cam else "idle"

    def _camera_json(self, cam: dict) -> dict:
        return {**cam, "status": self._status(cam)}

    def _need_connected(self) -> None:
        if self.connected is None:
            raise Fail("NOT_CONNECTED", "no camera connected; call connect first")

    def _prop(self, name: str) -> tuple:
        for p in PROPERTIES:
            if p[0] == name:
                return p
        raise Fail("UNKNOWN_PROPERTY", f"unknown property '{name}'; see the properties command")

    def _describe(self, p: tuple, with_range: bool) -> dict:
        name, typ, readable, writable, used, units, rng = p
        d = {"name": name, "type": typ, "readable": readable, "writable": writable,
             "used_by_3dviewer": used, "description": f"(fake) {name}"}
        if units:
            d["units"] = units
        if name in ENUMS:
            d["values"] = ENUMS[name]
        if typ == "led_ctrl":
            d["leds"] = ["ir", "rgb", "laser"]
            d["modes"] = ["steady", "blink", "enable", "disable"]
        if with_range and typ == "float":
            if rng:
                d["range"] = {"min": rng[0], "max": rng[1], "step": rng[2]}
            else:
                d["range_error"] = "NOT_SUPPORT"
        return d

    # -------------------------------------------------------------- commands

    def hello(self, args):
        return {"protocol": PROTOCOL, "bridge_version": VERSION, "sdk_version": "FAKE"}

    def list(self, args):
        return {"cameras": [self._camera_json(c) for c in self._visible()]}

    def connect(self, args):
        serial = args.get("serial")
        if serial is not None and not isinstance(serial, str):
            raise Fail("BAD_VALUE", '"serial" must be a string')
        if self.connected is not None:
            if not serial or serial == self.connected["serial"]:
                return {**self._camera_json(self.connected), "already_connected": True}
            raise Fail("ALREADY_CONNECTED", f"connected to {self.connected['serial']}; disconnect first")
        visible = self._visible()
        if not serial:
            if not visible:
                raise Fail("CAMERA_NOT_FOUND", "no camera found")
            if len(visible) > 1:
                raise Fail("AMBIGUOUS_CAMERA", f"{len(visible)} cameras found; pass \"serial\"")
            cam = visible[0]
        else:
            cam = next((c for c in visible if c["serial"] == serial), None)
            if cam is None:
                raise Fail("CAMERA_NOT_FOUND", f"no camera with serial {serial}")
        self.connected = cam
        return {**self._camera_json(cam), "depth_supported": True, "rgb_supported": True}

    def disconnect(self, args):
        was = self.connected is not None
        self.connected = None
        self.depth_stream = self.rgb_stream = None
        return {"was_connected": was}

    def info(self, args):
        self._need_connected()
        return {**self._camera_json(self.connected), "sdk_version": "FAKE", "bridge_version": VERSION,
                "depth_supported": True, "rgb_supported": True,
                "depth_stream": self.depth_stream, "rgb_stream": self.rgb_stream,
                "depth_intrinsics": _intrinsics(W, H), "rgb_intrinsics": _intrinsics(RGB_W, RGB_H),
                "extrinsics": {"rotation": [1, 0, 0, 0, 1, 0, 0, 0, 1], "translation": [0, 0, 0]}}

    def capabilities(self, args):
        self._need_connected()
        mode = lambda m: {"format": m[0], "width": m[1], "height": m[2], "fps": m[3]}
        return {
            "streams": {"depth": {"supported": True, "modes": [mode(m) for m in DEPTH_MODES]},
                        "rgb": {"supported": True, "modes": [mode(m) for m in RGB_MODES]}},
            "properties": [self._describe(p, True) for p in PROPERTIES],
            "capture_outputs": ["depth", "ir", "rgb", "ply"],
        }

    def properties(self, args):
        return {"properties": [self._describe(p, False) for p in PROPERTIES]}

    def get(self, args):
        self._need_connected()
        name = args.get("name")
        p = self._prop(name)
        if not p[2]:
            raise Fail("NOT_READABLE", f"{name} is write-only")
        if name in UNSUPPORTED:
            raise Fail("SDK_ERROR", f"reading {name} failed: fake unsupported", "NOT_SUPPORT")
        return {"name": name, "value": self.values.get(name)}

    def set(self, args):
        self._need_connected()
        name = args.get("name")
        p = self._prop(name)
        if "value" not in args:
            raise Fail("BAD_REQUEST", '"value" is required')
        if not p[3]:
            raise Fail("NOT_WRITABLE", f"{name} is read-only")
        value = args["value"]
        typ, rng = p[1], p[6]
        if typ == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise Fail("BAD_VALUE", "expected a number")
            if rng and not rng[0] <= value <= rng[1]:
                raise Fail("BAD_VALUE", f"{value} is outside the camera's range [{rng[0]}, {rng[1]}]")
            value = float(value)
        elif typ == "bool" and not isinstance(value, bool):
            raise Fail("BAD_VALUE", f"{name}: expected true or false")
        elif typ == "enum" and value not in ENUMS[name]:
            raise Fail("BAD_VALUE", f"{name}: expected one of: {', '.join(ENUMS[name])}")
        elif typ == "int" and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise Fail("BAD_VALUE", f"{name}: expected a non-negative integer")
        elif typ == "range" and not (isinstance(value, dict) and isinstance(value.get("min"), int)
                                     and isinstance(value.get("max"), int) and 0 <= value["min"] < value["max"]):
            raise Fail("BAD_VALUE", f"{name}: expected 0 <= min < max")
        if name in UNSUPPORTED:
            raise Fail("SDK_ERROR", f"setting {name} failed: fake unsupported", "NOT_SUPPORT")
        result = {"name": name}
        if typ != "led_ctrl":
            self.values[name] = value
        if p[2]:
            result["value"] = self.values.get(name)
        return result

    def start_stream(self, args):
        self._need_connected()
        if self.depth_stream or self.rgb_stream:
            raise Fail("ALREADY_STREAMING", "streams already started; stop_stream first")

        def choose(modes, req, default):
            fmt = req.get("format", default)
            for m in modes:
                if (m[0] == fmt and req.get("width", m[1]) == m[1] and req.get("height", m[2]) == m[2]
                        and req.get("fps", m[3]) == m[3]):
                    return {"format": m[0], "width": m[1], "height": m[2], "fps": m[3]}
            raise Fail("BAD_VALUE", "no reported stream mode matches the request; see capabilities")

        depth_req = args.get("depth") or {}
        rgb_arg = args.get("rgb", True)
        self.depth_stream = choose(DEPTH_MODES, depth_req, "Z16")
        self.rgb_stream = None
        if rgb_arg is not False:
            try:
                self.rgb_stream = choose(RGB_MODES, rgb_arg if isinstance(rgb_arg, dict) else {}, "RGB8")
            except Fail:
                self.depth_stream = None
                raise
        return {"depth": self.depth_stream, "rgb": self.rgb_stream, "depth_scale": DEPTH_SCALE}

    def stop_stream(self, args):
        was = bool(self.depth_stream or self.rgb_stream)
        self.depth_stream = self.rgb_stream = None
        return {"was_streaming": was}

    def capture(self, args):
        self._need_connected()
        if not self.depth_stream:
            raise Fail("NOT_STREAMING", "start_stream first")
        directory, name = args.get("dir", ""), args.get("name", "")
        if not directory or not os.path.isabs(directory):
            raise Fail("BAD_VALUE", "dir must be an absolute path")
        if not name or "/" in name or "\\" in name or ".." in name:
            raise Fail("BAD_VALUE", "name must be 1-100 characters of A-Z a-z 0-9 . _ - (no path separators)")
        outputs = args.get("outputs") or (["depth", "ply"] + (["rgb"] if self.rgb_stream else []))
        for o in outputs:
            if o not in ("depth", "ir", "rgb", "ply"):
                raise Fail("BAD_VALUE", f"unknown output '{o}', expected: depth, ir, rgb, ply")
        Path(directory).mkdir(parents=True, exist_ok=True)

        software = self.values["trigger_mode"] == "software"
        if software:
            self.soft_triggers += 1

        fmt = self.depth_stream["format"]
        depth = _depth_map()
        files, skipped = [], []

        def write(kind, filename, data):
            path = Path(directory) / filename
            path.write_bytes(data)
            files.append({"kind": kind, "path": path.as_posix(), "bytes": len(data)})

        if "depth" in outputs:
            if fmt == "PAIR":
                skipped.append({"kind": "depth", "reason": "the depth stream format carries no depth (PAIR is IR only)"})
            else:
                rows = [b"".join(struct.pack(">H", depth[v * W + u]) for u in range(W)) for v in range(H)]
                write("depth", f"{name}_depth.png", _png(W, H, 16, 0, rows))
        if "ir" in outputs:
            if fmt not in ("Z16Y8Y8", "PAIR"):
                skipped.append({"kind": "ir", "reason": "IR images need the Z16Y8Y8 or PAIR depth stream format"})
            else:
                for side, shade in (("left", 0), ("right", 40)):
                    rows = [bytes(((u * 4 + shade) % 256) for u in range(W)) for _ in range(H)]
                    write(f"ir_{side}", f"{name}_ir_{side}.png", _png(W, H, 8, 0, rows))
        if "rgb" in outputs:
            if not self.rgb_stream:
                skipped.append({"kind": "rgb", "reason": "no RGB frame (RGB stream not started or not supported)"})
            else:
                rows = [bytes([200, 100, 50] * RGB_W) for _ in range(RGB_H)]
                write("rgb", f"{name}_rgb.png", _png(RGB_W, RGB_H, 8, 2, rows))
        points = 0
        if "ply" in outputs:
            if fmt == "PAIR":
                skipped.append({"kind": "ply", "reason": "the depth stream format carries no depth (PAIR is IR only)"})
            else:
                intr = _intrinsics(W, H)
                body = bytearray()
                for v in range(H):
                    for u in range(W):
                        z = depth[v * W + u] * DEPTH_SCALE
                        if z <= 0:
                            continue
                        x = (u - intr["cx"]) * z / intr["fx"]
                        y = (v - intr["cy"]) * z / intr["fy"]
                        body += struct.pack("<6f", x, y, z, 0.0, 0.0, -1.0)
                        points += 1
                if args.get("texture"):
                    skipped.append({"kind": "ply_texture", "reason": "the fake bridge does not color point clouds"})
                header = ("ply\nformat binary_little_endian 1.0\ncomment pointcloud saved from 3DCamera\n"
                          f"element vertex {points}\nproperty float x\nproperty float y\nproperty float z\n"
                          "property float nx\nproperty float ny\nproperty float nz\nend_header\n")
                write("ply", f"{name}.ply", header.encode("ascii") + bytes(body))

        result = {
            "files": files, "skipped": skipped, "points": points,
            "trigger": "software" if software else "stream", "depth_scale": DEPTH_SCALE,
            "depth_frame": {"format": fmt, "width": W, "height": H, "timestamp": time.time()},
            "depth_intrinsics": _intrinsics(W, H),
        }
        if self.rgb_stream:
            result["rgb_frame"] = {"format": self.rgb_stream["format"], "width": RGB_W, "height": RGB_H,
                                   "timestamp": time.time()}
            result["rgb_intrinsics"] = _intrinsics(RGB_W, RGB_H)
            result["extrinsics"] = {"rotation": [1, 0, 0, 0, 1, 0, 0, 0, 1], "translation": [0, 0, 0]}
        return result

    def restart(self, args):
        self._need_connected()
        self.connected = None
        self.depth_stream = self.rgb_stream = None
        return {"restarting": True}

    def _fake_unplug(self, args):
        self._need_connected()
        serial = self.connected["serial"]
        self.unplugged.add(serial)
        self.connected = None
        self.depth_stream = self.rgb_stream = None
        emit({"event": "camera_removed", "serial": serial})
        return {"unplugged": serial}

    def _fake_plug(self, args):
        for serial in sorted(self.unplugged):
            emit({"event": "camera_added", "serial": serial})
        plugged, self.unplugged = sorted(self.unplugged), set()
        return {"plugged": plugged}


def main() -> int:
    cam = FakeCamera(int(os.environ.get("FAKE_BRIDGE_CAMERAS", "1")))
    exit_after = int(os.environ.get("FAKE_BRIDGE_EXIT_AFTER", "0"))
    hang_on = os.environ.get("FAKE_BRIDGE_HANG_ON", "")
    commands = {
        "hello", "list", "connect", "disconnect", "info", "capabilities", "properties", "get", "set",
        "start_stream", "stop_stream", "capture", "restart", "_fake_unplug", "_fake_plug",
    }

    emit({"event": "ready", "protocol": PROTOCOL, "bridge_version": VERSION, "sdk_version": "FAKE"})
    handled = 0
    for raw in sys.stdin:
        if not raw.strip():
            continue
        try:
            req = json.loads(raw)
            if not isinstance(req, dict):
                raise ValueError("not an object")
        except ValueError as e:
            emit({"id": None, "ok": False, "error": {"code": "BAD_REQUEST", "message": f"not a JSON object: {e}"}})
            continue

        rid, cmd, args = req.get("id"), req.get("cmd"), req.get("args") or {}
        if cmd == hang_on:
            continue  # never answer: like an SDK call that never returns
        try:
            if cmd == "shutdown":
                cam.disconnect({})
                emit({"id": rid, "ok": True, "result": {"bye": True}})
                return 0
            if cmd not in commands:
                raise Fail("UNKNOWN_COMMAND", f"unknown command '{cmd}'")
            result = getattr(cam, cmd)(args)
            emit({"id": rid, "ok": True, "result": result})
        except Fail as f:
            emit({"id": rid, "ok": False, "error": f.to_json()})

        handled += 1
        if exit_after and handled >= exit_after:
            sys.stderr.write("fake bridge: exiting on purpose (FAKE_BRIDGE_EXIT_AFTER)\n")
            return 3
    cam.disconnect({})
    return 0


if __name__ == "__main__":
    sys.exit(main())
