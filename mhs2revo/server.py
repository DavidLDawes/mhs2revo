"""MHS for a Revopoint 3D camera: an MCP server over revo-bridge.

    MHS_REVO_BRIDGE=<path to revo-bridge> MHS_SCAN_DIR=<dir> python -m mhs2revo.server
    MHS_REVO_BRIDGE=fake MHS_SCAN_DIR=<dir> python -m mhs2revo.server    # no camera needed

Discovery (`info`, `capabilities`, `cameras`), input (`settings`, `state`), control
(`connect_camera`, `set_property`, `start_stream`, `capture`, ...) and results (`scans`,
per-scan manifests and files) - PLAN.md items 2-4. The camera is reached through
revo-bridge (3DViewer fork, `src/csbridge/`) via `BridgeLink`; this module adds the
MCP surface, the ownership claim, and the scan store.

Configuration (environment):
    MHS_REVO_BRIDGE        revo-bridge executable, or "fake" for the built-in fake bridge
    MHS_REVO_BRIDGE_ARGS   extra arguments for it (shell-style quoting)
    MHS_REVO_BRIDGE_PATH   directories to prepend to the bridge's PATH (os.pathsep
                           separated) - on Windows, Qt's bin directory
    MHS_SCAN_DIR           root directory for scans; unset disables capture
    MHS_DEVICE_ID          the {device_id} in resource URIs (default "revo1")
    MHS_CAMERA_SERIAL      which camera to connect to (default: the only one)
    MHS_AUTO_CONNECT       connect at startup and after a replug/bridge restart (default 1)
    MHS_CLAIM_TIMEOUT_S    idle expiry of an acquire_control() claim (default 300)
    MHS_INLINE_MAX_BYTES   largest file .../files/{name}/content returns (default 4 MB)
    MHS_LOG_LEVEL          stderr log level (default INFO)

Nothing here has been run against a real camera yet; the fake bridge proves this
module's logic, not the camera's behavior.
"""

from __future__ import annotations

import collections
import re
import logging
import os
import secrets
import shlex
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import asyncio

import anyio
from mcp.server.fastmcp import Context, FastMCP
from pydantic import AnyUrl

from .bridge_link import BridgeError, BridgeLink, BridgeLinkError, bridge_argv, bridge_env
from .describe import CAPTURE_OUTPUTS, build_capabilities
from .ownership import ControlRegistry
from .scans import ScanError, ScanStore

logger = logging.getLogger("mhs2revo")

DEVICE_ID = os.environ.get("MHS_DEVICE_ID", "revo1")

# Same rule as mhs2core's ports.DEVICE_ID_RE (ids appear in device://<id>/... URIs; see
# Controller/bench/README.md): lowercase letters, digits and '-', not at either end.
DEVICE_ID_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def validate_device_id(device_id: str) -> str:
    if not isinstance(device_id, str) or not DEVICE_ID_RE.match(device_id):
        raise ValueError(
            f"invalid device id {device_id!r}: use lowercase letters, digits and '-' "
            "(not at the start or end), e.g. '3d-camera'"
        )
    return device_id
STATE_URI = f"device://{DEVICE_ID}/state"

TURNTABLE_STATUS = (
    "none configured (PLAN.md item 5 is open) - pass turntable_angle_deg to capture() "
    "to record an angle you set by hand"
)

# read before each capture and stored with the view, so a scan records its settings
SNAPSHOT_PROPERTIES = (
    "trigger_mode", "depth.exposure", "depth.gain", "depth.range", "depth.hdr_mode", "depth.scale",
)

MAX_CAPTURE_TIMEOUT_MS = 60_000
CAPTURE_REPLY_MARGIN_S = 15.0

# what each revo-bridge error code means, for device://{id}/errors
ERROR_CATALOG = {
    "BAD_REQUEST": "malformed request (a bug in mhs2revo if it ever reaches an agent)",
    "UNKNOWN_COMMAND": "the bridge doesn't know the command (bridge/mhs2revo version mismatch?)",
    "BAD_VALUE": "an argument was rejected before reaching the camera (wrong type, out of range, bad name)",
    "NOT_CONNECTED": "no camera connected - call connect_camera",
    "NOT_STREAMING": "capture needs streams started - call start_stream",
    "NOT_SUPPORTED": "the camera reports it has no such stream",
    "ALREADY_CONNECTED": "connected to a different camera - disconnect_camera first",
    "ALREADY_STREAMING": "streams already running - stop_stream first to change modes",
    "CAMERA_NOT_FOUND": "no camera (with that serial) is attached",
    "AMBIGUOUS_CAMERA": "several cameras attached - pass a serial",
    "CAMERA_IN_USE": "another program (3DViewer, Revo Scan) holds the camera",
    "UNKNOWN_PROPERTY": "not in the bridge's property allow-list - see capabilities",
    "NOT_READABLE": "write-only property",
    "NOT_WRITABLE": "read-only property",
    "SDK_ERROR": "the camera SDK refused; sdk_error names the SDK's ERROR_CODE (e.g. NOT_SUPPORT, FRAME_TIMEOUT)",
}


@dataclass
class Config:
    bridge_argv: list[str]
    bridge_env: dict[str, str] | None
    scan_dir: str | None
    serial: str | None
    auto_connect: bool
    claim_timeout_s: float
    inline_max_bytes: int

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env
        exe = env.get("MHS_REVO_BRIDGE")
        if not exe:
            raise RuntimeError(
                "MHS_REVO_BRIDGE is not set - point it at the revo-bridge executable "
                "(3DViewer build/bin), or set it to 'fake' to run without a camera"
            )
        extra = shlex.split(env.get("MHS_REVO_BRIDGE_ARGS", ""))
        argv = [sys.executable, "-m", "mhs2revo.fake_bridge", *extra] if exe == "fake" else bridge_argv(exe, extra)
        path_dirs = [d for d in env.get("MHS_REVO_BRIDGE_PATH", "").split(os.pathsep) if d]
        return cls(
            bridge_argv=argv,
            bridge_env=bridge_env(path_dirs),
            scan_dir=env.get("MHS_SCAN_DIR") or None,
            serial=env.get("MHS_CAMERA_SERIAL") or None,
            auto_connect=env.get("MHS_AUTO_CONNECT", "1") not in ("0", "false", "no"),
            claim_timeout_s=float(env.get("MHS_CLAIM_TIMEOUT_S", "300")),
            inline_max_bytes=int(env.get("MHS_INLINE_MAX_BYTES", str(4 * 1024 * 1024))),
        )


@dataclass
class CameraState:
    """What this server knows about the camera, kept current from replies and
    bridge events rather than by polling - device://{id}/state serves it."""

    connected: dict | None = None      # the connect reply: serial, model, ...
    streams: dict | None = None        # the start_stream reply: depth, rgb, depth_scale
    wanted_serial: str | None = None   # reconnect to this after a replug/restart
    last_error: str | None = None
    events: collections.deque = field(default_factory=lambda: collections.deque(maxlen=20))


@dataclass
class AppContext:
    link: BridgeLink
    config: Config
    store: ScanStore | None
    camera: CameraState


_control = ControlRegistry()
_subscribers: dict[str, set] = {}
_app: AppContext | None = None  # for bridge callbacks, which have no request context
_background: set[asyncio.Task] = set()  # reconnect tasks; referenced so they aren't GC'd mid-run


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


# ------------------------------------------------------------------ bridge callbacks

def _record(app: AppContext, event: dict) -> None:
    app.camera.events.append({"time": time.strftime("%Y-%m-%dT%H:%M:%S"), **event})


async def _on_bridge_event(event: dict) -> None:
    """revo-bridge pushed an event (hot-plug, alarm). Runs in BridgeLink's reader
    task, so it must not await a bridge request itself - that would wait on the very
    task that delivers the reply. Reconnects are scheduled as separate tasks."""
    app = _app
    if app is None:
        return
    _record(app, event)
    kind, serial = event.get("event"), event.get("serial")
    cam = app.camera
    if kind == "camera_removed" and cam.connected and cam.connected.get("serial") == serial:
        logger.warning("camera %s removed", serial)
        cam.connected = None
        cam.streams = None
        cam.last_error = f"camera {serial} was unplugged"
    elif kind == "camera_added" and cam.connected is None:
        if serial == cam.wanted_serial or (app.config.auto_connect and cam.wanted_serial is None):
            _spawn(_auto_connect(app))
    elif kind == "alarm":
        logger.warning("camera alarm: %s", event.get("data", event.get("raw")))
    await _notify_state()


async def _on_bridge_restart() -> None:
    """The bridge process was restarted (it crashed or hung). The camera connection
    lived in the old process, so it is gone; streams are not restarted automatically."""
    app = _app
    if app is None:
        return
    _record(app, {"event": "bridge_restarted"})
    had_camera = app.camera.connected is not None
    app.camera.connected = None
    app.camera.streams = None
    app.camera.last_error = "revo-bridge restarted; the camera connection was lost"
    if had_camera or app.config.auto_connect:
        _spawn(_auto_connect(app))
    await _notify_state()


async def _auto_connect(app: AppContext) -> None:
    serial = app.camera.wanted_serial or app.config.serial
    try:
        await _connect(app, serial)
        logger.info("connected to camera %s", app.camera.connected.get("serial"))
    except (BridgeError, BridgeLinkError) as e:
        app.camera.last_error = f"automatic connect failed: {e}"
        logger.info("automatic connect failed: %s", e)
    await _notify_state()


async def _connect(app: AppContext, serial: str | None) -> dict:
    result = await app.link.request("connect", {"serial": serial} if serial else {})
    app.camera.connected = result
    app.camera.wanted_serial = result.get("serial")
    app.camera.last_error = None
    return result


# ------------------------------------------------------------------------ lifespan

@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[AppContext]:
    global _app
    validate_device_id(DEVICE_ID)
    config = Config.from_env()
    _control.timeout_s = config.claim_timeout_s
    store = ScanStore.open(config.scan_dir) if config.scan_dir else None
    if store is None:
        logger.warning("MHS_SCAN_DIR is not set - capture is disabled")

    link = BridgeLink(
        config.bridge_argv, env=config.bridge_env,
        on_event=_on_bridge_event, on_restart=_on_bridge_restart,
    )
    app = AppContext(link=link, config=config, store=store, camera=CameraState())
    _app = app
    await link.start()
    if link.ready.get("sdk_version") == "FAKE":
        logger.warning("using the FAKE bridge - no real camera is involved")
    if config.auto_connect:
        await _auto_connect(app)
    try:
        yield app
    finally:
        _app = None
        # the server is usually being cancelled when we get here; shield the close so
        # the bridge still gets its shutdown (stop streaming, release the camera)
        with anyio.CancelScope(shield=True):
            await link.close()


mcp = FastMCP("mhs2revo", lifespan=app_lifespan, log_level=os.environ.get("MHS_LOG_LEVEL", "INFO").upper())

# mcp 1.x hardcodes resources.subscribe=False in its advertised capabilities even when a
# subscribe handler exists; without this a spec-following client never subscribes.
# Same patch, same reason, as mhs2core/server.py.
_orig_get_capabilities = mcp._mcp_server.get_capabilities


def _get_capabilities_with_subscribe(notification_options, experimental_capabilities):
    caps = _orig_get_capabilities(notification_options, experimental_capabilities)
    if caps.resources is not None:
        caps.resources.subscribe = True
    return caps


mcp._mcp_server.get_capabilities = _get_capabilities_with_subscribe


@mcp._mcp_server.subscribe_resource()
async def _on_subscribe(uri: AnyUrl) -> None:
    if str(uri) != STATE_URI:
        raise ValueError(f"{uri} does not support subscription; only {STATE_URI} does")
    _subscribers.setdefault(STATE_URI, set()).add(mcp._mcp_server.request_context.session)


@mcp._mcp_server.unsubscribe_resource()
async def _on_unsubscribe(uri: AnyUrl) -> None:
    _subscribers.get(str(uri), set()).discard(mcp._mcp_server.request_context.session)


async def _notify_state() -> None:
    """Tell .../state subscribers it changed. Driven by what this server does and by
    bridge events - nothing polls the camera."""
    dead = []
    for session in list(_subscribers.get(STATE_URI, ())):
        try:
            await session.send_resource_updated(AnyUrl(STATE_URI))
        except Exception:
            dead.append(session)
    for session in dead:
        _subscribers.get(STATE_URI, set()).discard(session)


# ------------------------------------------------------------------------- helpers

def _app_ctx(ctx: Context) -> AppContext:
    return ctx.request_context.lifespan_context


def _session(ctx: Context) -> object:
    return ctx.request_context.session


def _check_device(device_id: str) -> None:
    if device_id != DEVICE_ID:
        raise ValueError(f"unknown device {device_id!r}; this server answers to {DEVICE_ID!r}")


def _require_store(app: AppContext) -> ScanStore:
    if app.store is None:
        raise RuntimeError("capture and scans are disabled - set MHS_SCAN_DIR to the directory scans go in")
    return app.store


def _require_connected(app: AppContext) -> dict:
    if app.camera.connected is None:
        raise RuntimeError("no camera connected - call connect_camera (see device://{id}/cameras)")
    return app.camera.connected


def _state(app: AppContext) -> dict:
    cam = app.camera
    return {
        "bridge": "running" if app.link.running else "restarting",
        "bridge_restarts": app.link.restarts,
        "simulated": (app.link.ready or {}).get("sdk_version") == "FAKE",
        "connected": cam.connected is not None,
        "camera": None if cam.connected is None else {
            k: cam.connected.get(k) for k in ("serial", "model", "connection")
        },
        "streaming": cam.streams is not None,
        "streams": cam.streams,
        "control_claimed": _control.held,
        "capture_enabled": app.store is not None,
        "last_error": cam.last_error,
        "recent_events": list(cam.events),
    }


# ----------------------------------------------------------------------- resources

@mcp.resource("device://{device_id}/info")
async def get_info(device_id: str, ctx: Context) -> dict:
    """Identity: bridge and SDK versions, and the connected camera (model, serial,
    firmware, connection, calibration) - or, when none is connected, the cameras
    that are attached."""
    _check_device(device_id)
    app = _app_ctx(ctx)
    info: dict[str, Any] = {"bridge": app.link.ready, "connected": app.camera.connected is not None}
    if app.camera.connected is not None:
        info["camera"] = await app.link.request("info")
    else:
        info["cameras"] = (await app.link.request("list"))["cameras"]
    return info


@mcp.resource("device://{device_id}/cameras")
async def get_cameras(device_id: str, ctx: Context) -> dict:
    """Cameras the SDK can see right now (USB or network), with each one's status:
    idle, connected_by_this_process, or connected_by_other_process (3DViewer / Revo
    Scan holding it)."""
    _check_device(device_id)
    return await _app_ctx(ctx).link.request("list")


@mcp.resource("device://{device_id}/capabilities")
async def get_capabilities(device_id: str, ctx: Context) -> dict:
    """What the camera can do: stream formats and resolutions, every adjustable
    property with its range/values and whether 3DViewer itself uses it (the ones it
    doesn't - LEDs, laser, fringe pattern - are untested on real hardware), capture
    outputs, and the turntable. `description` is a plain-language summary generated
    from those same facts. Without a connected camera, lists the properties only."""
    _check_device(device_id)
    app = _app_ctx(ctx)
    scan_dir = str(app.store.root) if app.store else None
    if app.camera.connected is None:
        props = (await app.link.request("properties"))["properties"]
        cameras = (await app.link.request("list"))["cameras"]
        return {
            "connected": False,
            "cameras": cameras,
            "properties": props,
            "capture": {"enabled": scan_dir is not None, "outputs": list(CAPTURE_OUTPUTS), "scan_dir": scan_dir},
            "turntable": TURNTABLE_STATUS,
            "description": (
                f"No camera connected; {len(cameras)} visible. Call connect_camera to read "
                "stream modes and property ranges."
            ),
        }
    info = await app.link.request("info")
    caps = await app.link.request("capabilities")
    return {"connected": True, **build_capabilities(info, caps, scan_dir=scan_dir, turntable=TURNTABLE_STATUS)}


@mcp.resource("device://{device_id}/settings")
async def get_settings(device_id: str, ctx: Context) -> dict:
    """Current value of every readable property. A property the camera refuses to
    report is listed under `errors` rather than left out silently."""
    _check_device(device_id)
    app = _app_ctx(ctx)
    _require_connected(app)
    values, errors = {}, {}
    for prop in (await app.link.request("properties"))["properties"]:
        if not prop.get("readable"):
            continue
        try:
            values[prop["name"]] = (await app.link.request("get", {"name": prop["name"]}))["value"]
        except BridgeError as e:
            errors[prop["name"]] = e.sdk_error or e.code
    return {"values": values, "errors": errors}


@mcp.resource("device://{device_id}/settings/{name}")
async def get_setting(device_id: str, name: str, ctx: Context) -> dict:
    """One property's current value, e.g. .../settings/cpu_temperature."""
    _check_device(device_id)
    app = _app_ctx(ctx)
    _require_connected(app)
    return await app.link.request("get", {"name": name})


@mcp.resource("device://{device_id}/state")
async def get_state(device_id: str, ctx: Context) -> dict:
    """Live state: bridge running/restarting, camera connected or not, active streams,
    whether control is claimed, the last error, and recent events (hot-plug, alarms,
    bridge restarts). Subscribable: updates are pushed when any of it changes."""
    _check_device(device_id)
    return _state(_app_ctx(ctx))


@mcp.resource("device://{device_id}/errors")
async def get_errors(device_id: str) -> dict:
    """What each error code a tool can report means."""
    _check_device(device_id)
    return ERROR_CATALOG


@mcp.resource("device://{device_id}/scans")
async def get_scans(device_id: str, ctx: Context) -> dict:
    """All scans under MHS_SCAN_DIR: id, label, creation time, number of views."""
    _check_device(device_id)
    return {"scans": _require_store(_app_ctx(ctx)).list()}


@mcp.resource("device://{device_id}/scans/{scan_id}")
async def get_scan(device_id: str, scan_id: str, ctx: Context) -> dict:
    """A scan's manifest: the camera, and per view the files, calibration, settings
    snapshot, point count and turntable angle (if one was given)."""
    _check_device(device_id)
    return _require_store(_app_ctx(ctx)).read(scan_id)


@mcp.resource("device://{device_id}/scans/{scan_id}/files/{name}")
async def get_scan_file(device_id: str, scan_id: str, name: str, ctx: Context) -> dict:
    """One file's facts: host path, size, sha256, and for a PLY its vertex count,
    properties and bounding box (mm). The bytes themselves are at .../content."""
    _check_device(device_id)
    return _require_store(_app_ctx(ctx)).describe_file(scan_id, name)


@mcp.resource("device://{device_id}/scans/{scan_id}/files/{name}/content", mime_type="application/octet-stream")
async def get_scan_file_content(device_id: str, scan_id: str, name: str, ctx: Context) -> bytes:
    """The file's bytes, for files up to MHS_INLINE_MAX_BYTES (default 4 MB). Larger
    ones (full-resolution point clouds) are refused: use the host path from
    .../files/{name} instead of pushing tens of MB through MCP."""
    _check_device(device_id)
    app = _app_ctx(ctx)
    path = _require_store(app).file_path(scan_id, name)
    size = path.stat().st_size
    if size > app.config.inline_max_bytes:
        raise ValueError(
            f"{name} is {size} bytes, over MHS_INLINE_MAX_BYTES ({app.config.inline_max_bytes}); "
            f"read it from the host path instead: {path}"
        )
    return path.read_bytes()


# --------------------------------------------------------------------------- tools

@mcp.tool()
async def acquire_control(ctx: Context) -> str:
    """Claim exclusive use of the camera's state-changing tools for this session:
    connect_camera, set_property, start_stream, capture, restart_camera, delete_scan.
    Idempotent for the holder; raises if another session holds it. Expires after
    MHS_CLAIM_TIMEOUT_S (default 300 s) without a gated call.

    Never gates stop_stream or disconnect_camera: any session can always stop."""
    return _control.acquire(_session(ctx), secrets.token_hex(8))


@mcp.tool()
async def release_control(ctx: Context) -> str:
    """Release this session's claim, if it holds one (harmless if not)."""
    return "released" if _control.release(_session(ctx)) else "not held by this session"


@mcp.tool()
async def connect_camera(ctx: Context, serial: str | None = None) -> dict:
    """Connect to a camera. `serial` is needed only when several are attached (see
    device://{id}/cameras). Fails with CAMERA_IN_USE while 3DViewer or Revo Scan holds
    it. The server reconnects to this camera by itself after a replug or a bridge
    restart; streams are not restarted automatically."""
    _control.require(_session(ctx))
    app = _app_ctx(ctx)
    result = await _connect(app, serial)
    await _notify_state()
    return result


@mcp.tool()
async def disconnect_camera(ctx: Context) -> dict:
    """Stop streaming and release the camera (e.g. so 3DViewer can use it). Never
    gated. The server won't reconnect on its own until connect_camera is called."""
    app = _app_ctx(ctx)
    result = await app.link.request("disconnect")
    app.camera.connected = None
    app.camera.streams = None
    app.camera.wanted_serial = None
    await _notify_state()
    return result


@mcp.tool()
async def set_property(name: str, value: Any, ctx: Context) -> dict:
    """Set one camera property; returns the value read back where readable. Names,
    types, ranges and allowed values are in device://{id}/capabilities (e.g.
    depth.exposure in us, depth.range {min, max} in mm, trigger_mode
    off|software|hardware). Numbers outside the camera's reported range are refused
    before reaching it.

    Properties marked used_by_3dviewer: false (led, led_ctrl, laser.on,
    laser.brightness, fringe_pattern, fast_scan_mode, multiframe_fusion) are declared by
    the SDK but untested: the camera may refuse them (SDK_ERROR NOT_SUPPORT) or behave
    unexpectedly."""
    _control.require(_session(ctx))
    app = _app_ctx(ctx)
    _require_connected(app)
    return await app.link.request("set", {"name": name, "value": value})


@mcp.tool()
async def start_stream(
    ctx: Context,
    depth_format: str | None = None,
    width: int | None = None,
    height: int | None = None,
    fps: float | None = None,
    rgb: bool = True,
    rgb_format: str | None = None,
    rgb_width: int | None = None,
    rgb_height: int | None = None,
) -> dict:
    """Start the depth stream (and color, unless rgb=false) - needed before capture.

    Defaults are 3DViewer's: depth Z16 at 640x400 and color RGB8 at 1280x800, or the
    first mode the camera lists. Anything given must match a mode in
    device://{id}/capabilities exactly. Use depth_format Z16Y8Y8 to also get the
    left/right infrared images."""
    _control.require(_session(ctx))
    app = _app_ctx(ctx)
    _require_connected(app)
    depth = {k: v for k, v in (("format", depth_format), ("width", width), ("height", height), ("fps", fps)) if v is not None}
    args: dict[str, Any] = {"depth": depth}
    if not rgb:
        args["rgb"] = False
    else:
        color = {k: v for k, v in (("format", rgb_format), ("width", rgb_width), ("height", rgb_height)) if v is not None}
        if color:
            args["rgb"] = color
    result = await app.link.request("start_stream", args)
    app.camera.streams = result
    await _notify_state()
    return result


@mcp.tool()
async def stop_stream(ctx: Context) -> dict:
    """Stop streaming. Never gated - any session can always stop."""
    app = _app_ctx(ctx)
    result = await app.link.request("stop_stream")
    app.camera.streams = None
    await _notify_state()
    return result


@mcp.tool()
async def restart_camera(ctx: Context) -> dict:
    """Reboot the camera. It drops off and re-enumerates; the server reconnects when
    it reappears (streams are not restarted)."""
    _control.require(_session(ctx))
    app = _app_ctx(ctx)
    _require_connected(app)
    result = await app.link.request("restart")
    app.camera.connected = None
    app.camera.streams = None
    await _notify_state()
    return result


@mcp.tool()
async def new_scan(ctx: Context, label: str | None = None) -> dict:
    """Create an empty scan (a directory under MHS_SCAN_DIR with a manifest) to
    capture views into. capture() makes one on its own if not given a scan_id."""
    return _require_store(_app_ctx(ctx)).create(label)


@mcp.tool()
async def capture(
    ctx: Context,
    scan_id: str | None = None,
    label: str | None = None,
    outputs: list[str] | None = None,
    texture: bool = False,
    turntable_angle_deg: float | None = None,
    note: str | None = None,
    timeout_ms: int = 5000,
) -> dict:
    """Capture one view into a scan and record it in the scan's manifest.

    Needs a connected camera with streams started. Without `scan_id` a new scan is
    created (named with `label`). `outputs` is any of depth (16-bit PNG, raw units x
    depth_scale = mm), ir (left/right PNGs; needs depth_format Z16Y8Y8), rgb, ply
    (point cloud in mm); default depth + ply (+ rgb when streaming color).
    `texture` colors the PLY - the SDK then drops points outside the color camera's
    view, so a textured cloud has fewer points. `turntable_angle_deg` and `note` are
    recorded as given (no turntable is driven yet).

    Frames buffered before this call are discarded first, so the capture reflects the
    scene now (e.g. after moving the object). In software trigger mode the camera is
    triggered; otherwise the next streamed frame is taken. Returns the scan id, view
    name, file names (read them via device://{id}/scans/{scan_id}/files/{name}), anything
    skipped with the reason, and the point count."""
    _control.require(_session(ctx))
    app = _app_ctx(ctx)
    store = _require_store(app)
    camera = _require_connected(app)
    if outputs is not None:
        unknown = [o for o in outputs if o not in CAPTURE_OUTPUTS]
        if unknown or not outputs:
            raise ValueError(f"outputs must be a non-empty subset of {list(CAPTURE_OUTPUTS)}; got {outputs}")
    if not 0 < timeout_ms <= MAX_CAPTURE_TIMEOUT_MS:
        raise ValueError(f"timeout_ms must be 1-{MAX_CAPTURE_TIMEOUT_MS}")

    created = scan_id is None
    if created:
        scan_id = store.create(label)["scan_id"]
    try:
        scan_dir = store.scan_dir(scan_id)
        view_name = store.next_view_name(scan_id)
        settings = await _snapshot_settings(app)

        args: dict[str, Any] = {"dir": str(scan_dir), "name": view_name, "texture": texture, "timeout_ms": timeout_ms}
        if outputs is not None:
            args["outputs"] = outputs
        result = await app.link.request("capture", args, timeout=timeout_ms / 1000 + CAPTURE_REPLY_MARGIN_S)
    except Exception:
        if created:
            store.delete(scan_id)  # don't leave an empty scan behind a failed first capture
        raise

    view = {
        "name": view_name,
        "files": result.get("files", []),
        "skipped": result.get("skipped", []),
        "points": result.get("points"),
        "trigger": result.get("trigger"),
        "depth_scale": result.get("depth_scale"),
        "depth_frame": result.get("depth_frame"),
        "rgb_frame": result.get("rgb_frame"),
        "depth_intrinsics": result.get("depth_intrinsics"),
        "rgb_intrinsics": result.get("rgb_intrinsics"),
        "extrinsics": result.get("extrinsics"),
        "textured": texture and not any(s.get("kind") == "ply_texture" for s in result.get("skipped", [])),
        "settings": settings,
        "streams": app.camera.streams,
        "turntable_angle_deg": turntable_angle_deg,
        "note": note,
        "warnings": result.get("warnings", []),
    }
    camera_record = {
        **{k: camera.get(k) for k in ("model", "serial", "firmware_version", "algorithm_version", "connection")},
        "bridge_version": (app.link.ready or {}).get("bridge_version"),
        "sdk_version": (app.link.ready or {}).get("sdk_version"),
    }
    manifest = store.add_view(scan_id, view, camera_record)
    recorded = manifest["views"][-1]
    return {
        "scan_id": scan_id,
        "view": view_name,
        "files": [f["path"] for f in recorded["files"]],
        "skipped": recorded["skipped"],
        "points": recorded["points"],
        "warnings": recorded["warnings"],
    }


async def _snapshot_settings(app: AppContext) -> dict:
    snapshot = {}
    for name in SNAPSHOT_PROPERTIES:
        try:
            snapshot[name] = (await app.link.request("get", {"name": name}))["value"]
        except BridgeError as e:
            snapshot[name] = {"error": e.sdk_error or e.code}
    return snapshot


@mcp.tool()
async def delete_scan(scan_id: str, ctx: Context, confirm: bool = False) -> dict:
    """Delete a scan and all its files. Without confirm=True this only reports what
    would be deleted - call again with confirm=True to delete."""
    _control.require(_session(ctx))
    store = _require_store(_app_ctx(ctx))
    manifest = store.read(scan_id)
    files = sorted(p.name for p in store.scan_dir(scan_id).iterdir() if p.is_file())
    if not confirm:
        return {
            "status": "confirmation_required",
            "scan_id": scan_id,
            "views": len(manifest.get("views", [])),
            "files": files,
            "message": "Nothing deleted. Call delete_scan again with confirm=True to delete these files.",
        }
    store.delete(scan_id)
    return {"status": "deleted", "scan_id": scan_id, "files": len(files)}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
