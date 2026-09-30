"""The MCP server end to end: an in-memory MCP client session -> server.py ->
BridgeLink -> the fake bridge subprocess. Exercises the real tools/resources, the
scan store and the ownership gate; says nothing about a real camera."""

import asyncio
import base64
import json
from contextlib import asynccontextmanager

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from mhs2revo import bridge_link, server
from mhs2revo.ownership import ControlRegistry

DEV = "device://revo1"


@pytest.fixture(autouse=True)
def fast_restart(monkeypatch):
    monkeypatch.setattr(bridge_link, "RESTART_BACKOFF", (0.05, 0.1))


@asynccontextmanager
async def connected(tmp_path, monkeypatch, **env):
    monkeypatch.setenv("MHS_REVO_BRIDGE", "fake")
    monkeypatch.setenv("MHS_SCAN_DIR", str(tmp_path / "scans"))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(server, "_control", ControlRegistry())
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as session:
        yield session


async def read(session, uri):
    result = await session.read_resource(uri)
    return json.loads(result.contents[0].text)


async def call(session, tool, **args):
    result = await session.call_tool(tool, args)
    text = result.content[0].text if result.content else ""
    if result.isError:
        raise RuntimeError(text)
    return json.loads(text) if text.startswith(("{", "[")) else text


async def wait_state(session, predicate, timeout=10.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        state = await read(session, f"{DEV}/state")
        if predicate(state):
            return state
        if loop.time() > deadline:
            raise AssertionError(f"state never matched: {state}")
        await asyncio.sleep(0.05)


async def test_startup_auto_connects_and_says_simulated(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as s:
        tools = {t.name for t in (await s.list_tools()).tools}
        assert {"acquire_control", "connect_camera", "disconnect_camera", "set_property", "start_stream",
                "stop_stream", "capture", "new_scan", "delete_scan", "restart_camera"} <= tools

        state = await read(s, f"{DEV}/state")
        assert state["connected"] and state["simulated"] and state["bridge"] == "running"
        assert state["camera"]["serial"].startswith("FAKEPOP2")

        caps = await read(s, f"{DEV}/capabilities")
        assert caps["connected"]
        assert "SIMULATED" in caps["description"]
        assert "laser.on" in caps["untested_properties"]
        assert caps["streams"]["depth"]["summary"][0]["format"] == "Z16"

        info = await read(s, f"{DEV}/info")
        assert info["camera"]["depth_intrinsics"]["width"] == 64
        proc = server._app.link._proc

    # ending the session shut the bridge down gracefully (the fake exits 0 on
    # "shutdown"), rather than the close being cancelled and the process killed
    assert proc.returncode == 0


async def test_settings_report_values_and_refusals(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as s:
        settings = await read(s, f"{DEV}/settings")
        assert settings["values"]["depth.exposure"] == 7000.0
        assert settings["errors"]["laser.on"] == "NOT_SUPPORT"
        assert "led_ctrl" not in settings["values"]  # write-only

        one = await read(s, f"{DEV}/settings/cpu_temperature")
        assert one["value"] == 42

        r = await call(s, "set_property", name="depth.exposure", value=12000)
        assert r["value"] == 12000.0
        with pytest.raises(RuntimeError, match="BAD_VALUE"):
            await call(s, "set_property", name="depth.exposure", value=10)
        with pytest.raises(RuntimeError, match="NOT_SUPPORT"):
            await call(s, "set_property", name="laser.on", value=1)


async def test_capture_into_a_scan(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as s:
        with pytest.raises(RuntimeError, match="NOT_STREAMING"):
            await call(s, "capture")
        assert (await read(s, f"{DEV}/scans"))["scans"] == []  # the failed capture left no scan

        stream = await call(s, "start_stream", depth_format="Z16Y8Y8")
        assert stream["depth"]["format"] == "Z16Y8Y8"
        assert (await read(s, f"{DEV}/state"))["streaming"]

        first = await call(s, "capture", label="cube", outputs=["depth", "ir", "rgb", "ply"], turntable_angle_deg=0)
        scan_id = first["scan_id"]
        assert first["view"] == "view_000"
        assert sorted(first["files"]) == [
            "view_000.ply", "view_000_depth.png", "view_000_ir_left.png", "view_000_ir_right.png", "view_000_rgb.png",
        ]
        assert first["points"] == 64 * 40 - 1

        second = await call(s, "capture", scan_id=scan_id, turntable_angle_deg=90, note="rotated by hand")
        assert second["view"] == "view_001"
        assert sorted(second["files"]) == ["view_001.ply", "view_001_depth.png", "view_001_rgb.png"]

        manifest = await read(s, f"{DEV}/scans/{scan_id}")
        assert manifest["camera"]["serial"].startswith("FAKEPOP2")
        assert manifest["camera"]["sdk_version"] == "FAKE"
        v0, v1 = manifest["views"]
        assert v0["turntable_angle_deg"] == 0 and v1["turntable_angle_deg"] == 90
        assert v1["note"] == "rotated by hand"
        assert v0["settings"]["trigger_mode"] == "off"
        assert v0["depth_intrinsics"]["fx"] > 0
        assert all("/" not in f["path"] and "\\" not in f["path"] for f in v0["files"])

        ply = await read(s, f"{DEV}/scans/{scan_id}/files/view_000.ply")
        assert ply["ply"]["vertices"] == 64 * 40 - 1
        assert ply["ply"]["bbox_min"][2] == pytest.approx(450.0)  # the near square, in mm
        assert ply["ply"]["bbox_max"][2] == pytest.approx(500.0)  # the plane

        blob = await s.read_resource(f"{DEV}/scans/{scan_id}/files/view_000_depth.png/content")
        assert base64.b64decode(blob.contents[0].blob).startswith(b"\x89PNG")

        listing = (await read(s, f"{DEV}/scans"))["scans"]
        assert listing == [{"scan_id": scan_id, "label": "cube", "created": manifest["created"], "views": 2}]


async def test_software_trigger_and_bad_outputs(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as s:
        await call(s, "start_stream", rgb=False)
        await call(s, "set_property", name="trigger_mode", value="software")
        with pytest.raises(RuntimeError, match="outputs must be"):
            await call(s, "capture", outputs=["hologram"])
        r = await call(s, "capture", outputs=["depth", "ir", "rgb"])
        kinds = sorted(x["kind"] for x in r["skipped"])
        assert kinds == ["ir", "rgb"]  # Z16 has no IR, and color is off
        scan = await read(s, f"{DEV}/scans/{r['scan_id']}")
        assert scan["views"][0]["trigger"] == "software"


async def test_file_access_is_confined(tmp_path, monkeypatch):
    (tmp_path / "secret.txt").write_text("secret")
    async with connected(tmp_path, monkeypatch) as s:
        await call(s, "start_stream", rgb=False)
        scan_id = (await call(s, "capture"))["scan_id"]
        for uri in (
            f"{DEV}/scans/{scan_id}/files/..%2F..%2Fsecret.txt",
            f"{DEV}/scans/{scan_id}/files/manifest.json.missing",
            f"{DEV}/scans/..%2F/files/secret.txt",
        ):
            with pytest.raises(Exception):
                await read(s, uri)


async def test_inline_size_limit(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch, MHS_INLINE_MAX_BYTES="100") as s:
        await call(s, "start_stream", rgb=False)
        scan_id = (await call(s, "capture"))["scan_id"]
        with pytest.raises(Exception, match="MHS_INLINE_MAX_BYTES"):
            await s.read_resource(f"{DEV}/scans/{scan_id}/files/view_000.ply/content")
        # the metadata (with the host path) is still available
        assert (await read(s, f"{DEV}/scans/{scan_id}/files/view_000.ply"))["bytes"] > 100


async def test_gated_tools_refuse_while_another_session_holds_control(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as s:
        await call(s, "start_stream", rgb=False)
        server._control.acquire(object(), "someone-else")  # another session's claim
        for tool, args in (
            ("set_property", {"name": "depth.gain", "value": 2}),
            ("capture", {}),
            ("start_stream", {}),
            ("connect_camera", {}),
            ("restart_camera", {}),
            ("delete_scan", {"scan_id": "x"}),
        ):
            with pytest.raises(RuntimeError, match="claimed by another session"):
                await call(s, tool, **args)
        # stopping is never gated
        assert (await call(s, "stop_stream"))["was_streaming"]
        assert (await call(s, "disconnect_camera"))["was_connected"]
        with pytest.raises(RuntimeError, match="claimed"):
            await call(s, "acquire_control")


async def test_delete_scan_needs_confirmation(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as s:
        await call(s, "start_stream", rgb=False)
        scan_id = (await call(s, "capture"))["scan_id"]
        preview = await call(s, "delete_scan", scan_id=scan_id)
        assert preview["status"] == "confirmation_required"
        assert "view_000.ply" in preview["files"]
        assert len((await read(s, f"{DEV}/scans"))["scans"]) == 1
        assert (await call(s, "delete_scan", scan_id=scan_id, confirm=True))["status"] == "deleted"
        assert (await read(s, f"{DEV}/scans"))["scans"] == []


async def test_unplug_and_replug_reconnects(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as s:
        await call(s, "start_stream")
        link = server._app.link
        await link.request("_fake_unplug")
        state = await wait_state(s, lambda st: not st["connected"])
        assert not state["streaming"]
        assert "unplugged" in state["last_error"]
        assert state["recent_events"][-1]["event"] == "camera_removed"

        await link.request("_fake_plug")
        state = await wait_state(s, lambda st: st["connected"])
        assert not state["streaming"]  # streams are not restarted automatically


async def test_bridge_crash_restarts_and_reconnects(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as s:
        await call(s, "start_stream")
        server._app.link._proc.kill()
        state = await wait_state(s, lambda st: st["bridge_restarts"] == 1 and st["connected"])
        assert not state["streaming"]
        assert any(e["event"] == "bridge_restarted" for e in state["recent_events"])
        await call(s, "start_stream", rgb=False)  # usable again


async def test_disconnect_then_no_auto_reconnect(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as s:
        await call(s, "disconnect_camera")
        caps = await read(s, f"{DEV}/capabilities")
        assert not caps["connected"]
        assert len(caps["cameras"]) == 1
        with pytest.raises(Exception, match="no camera connected"):
            await read(s, f"{DEV}/settings")
        assert (await call(s, "connect_camera"))["serial"].startswith("FAKEPOP2")


async def test_capture_disabled_without_scan_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("MHS_SCAN_DIR", raising=False)
    monkeypatch.setenv("MHS_REVO_BRIDGE", "fake")
    monkeypatch.setattr(server, "_control", ControlRegistry())
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as s:
        assert not (await read(s, f"{DEV}/state"))["capture_enabled"]
        await call(s, "start_stream", rgb=False)
        with pytest.raises(RuntimeError, match="MHS_SCAN_DIR"):
            await call(s, "capture")


async def test_errors_catalog_and_wrong_device(tmp_path, monkeypatch):
    async with connected(tmp_path, monkeypatch) as s:
        assert "CAMERA_IN_USE" in await read(s, f"{DEV}/errors")
        with pytest.raises(Exception, match="unknown device"):
            await read(s, "device://other/state")


@pytest.mark.parametrize("good", ["3d-camera", "revo1", "cnc-2"])
def test_valid_device_ids(good):
    assert server.validate_device_id(good) == good


@pytest.mark.parametrize("bad", ["3D-Camera", "3d camera", "-cam", "cam-", "cam_1", ""])
def test_invalid_device_ids_are_refused(bad):
    with pytest.raises(ValueError, match="invalid device id"):
        server.validate_device_id(bad)


async def test_server_refuses_to_start_with_a_bad_device_id(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DEVICE_ID", "3D Camera")

    def messages(exc):
        yield str(exc)
        for sub in getattr(exc, "exceptions", ()):
            yield from messages(sub)

    with pytest.raises(BaseException) as e:
        async with connected(tmp_path, monkeypatch):
            pass
    # the in-memory session wraps the lifespan's error in an ExceptionGroup
    assert any("invalid device id" in m for m in messages(e.value))
