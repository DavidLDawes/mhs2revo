"""BridgeLink against the fake bridge as a real subprocess: framing, errors, events,
crash and hang recovery. No SDK or camera involved."""

import asyncio
import os
import sys

import pytest

from mhs2revo import bridge_link
from mhs2revo.bridge_link import BridgeError, BridgeLink, BridgeLinkError

FAKE = [sys.executable, "-m", "mhs2revo.fake_bridge"]


@pytest.fixture(autouse=True)
def fast_restart(monkeypatch):
    monkeypatch.setattr(bridge_link, "RESTART_BACKOFF", (0.05, 0.1))


def fake_env(**extra):
    return {**os.environ, **{k: str(v) for k, v in extra.items()}}


async def wait_for(predicate, timeout=10.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


async def test_ready_and_request():
    link = BridgeLink(FAKE)
    ready = await link.start()
    try:
        assert ready["protocol"] == 1 and ready["sdk_version"] == "FAKE"
        assert link.running
        assert (await link.request("hello"))["sdk_version"] == "FAKE"
        cams = (await link.request("list"))["cameras"]
        assert len(cams) == 1
    finally:
        await link.close()
    assert not link.running
    with pytest.raises(BridgeLinkError):
        await link.request("hello")


async def test_error_replies_become_bridge_errors():
    link = BridgeLink(FAKE)
    await link.start()
    try:
        with pytest.raises(BridgeError) as e:
            await link.request("fly")
        assert e.value.code == "UNKNOWN_COMMAND"

        with pytest.raises(BridgeError) as e:
            await link.request("get", {"name": "depth.gain"})
        assert e.value.code == "NOT_CONNECTED"

        await link.request("connect")
        with pytest.raises(BridgeError) as e:
            await link.request("set", {"name": "laser.on", "value": 1})
        assert e.value.code == "SDK_ERROR" and e.value.sdk_error == "NOT_SUPPORT"
        assert "NOT_SUPPORT" in str(e.value)
    finally:
        await link.close()


async def test_concurrent_requests_are_serialized_and_matched():
    link = BridgeLink(FAKE)
    await link.start()
    try:
        await link.request("connect")
        names = ["depth.gain", "depth.exposure", "trigger_mode", "depth.scale"] * 5
        results = await asyncio.gather(*(link.request("get", {"name": n}) for n in names))
        assert [r["name"] for r in results] == names
    finally:
        await link.close()


async def test_events_are_delivered():
    events = []

    async def on_event(e):
        events.append(e)

    link = BridgeLink(FAKE, on_event=on_event)
    await link.start()
    try:
        serial = (await link.request("connect"))["serial"]
        await link.request("_fake_unplug")
        await wait_for(lambda: events)
        assert events[0] == {"event": "camera_removed", "serial": serial}
        await link.request("_fake_plug")
        await wait_for(lambda: len(events) == 2)
        assert events[1]["event"] == "camera_added"
    finally:
        await link.close()


async def test_crash_fails_the_request_and_restarts():
    restarted = asyncio.Event()

    async def on_restart():
        restarted.set()

    link = BridgeLink(FAKE, env=fake_env(FAKE_BRIDGE_EXIT_AFTER=2), on_restart=on_restart)
    await link.start()
    try:
        await link.request("hello")
        await link.request("hello")  # the fake exits after answering this one
        await asyncio.wait_for(restarted.wait(), 10)
        assert link.restarts == 1
        assert (await link.request("hello"))["protocol"] == 1
    finally:
        await link.close()


async def test_hung_request_times_out_and_restarts():
    restarted = asyncio.Event()

    async def on_restart():
        restarted.set()

    link = BridgeLink(FAKE, env=fake_env(FAKE_BRIDGE_HANG_ON="info"), on_restart=on_restart)
    await link.start()
    try:
        await link.request("connect")
        with pytest.raises(BridgeLinkError, match="did not answer"):
            await link.request("info", timeout=0.5)
        await asyncio.wait_for(restarted.wait(), 10)
        # the new process is a fresh bridge: the camera connection did not survive
        with pytest.raises(BridgeError) as e:
            await link.request("get", {"name": "depth.gain"})
        assert e.value.code == "NOT_CONNECTED"
    finally:
        await link.close()


async def test_protocol_mismatch_is_refused():
    script = 'import sys; print(\'{"event":"ready","protocol":99}\', flush=True); sys.stdin.read()'
    link = BridgeLink([sys.executable, "-c", script])
    with pytest.raises(BridgeLinkError, match="protocol 99"):
        await link.start()


async def test_no_ready_event():
    link = BridgeLink([sys.executable, "-c", "import sys; sys.exit(1)"])
    with pytest.raises(BridgeLinkError, match="before it was ready"):
        await link.start()


async def test_missing_executable():
    link = BridgeLink(["definitely-not-a-revo-bridge-executable"])
    with pytest.raises(BridgeLinkError, match="could not start"):
        await link.start()


def test_bridge_env_prepends_path():
    env = bridge_link.bridge_env(["C:/Qt/bin", ""])
    assert env["PATH"].startswith("C:/Qt/bin" + os.pathsep)
    assert bridge_link.bridge_env([]) is None
