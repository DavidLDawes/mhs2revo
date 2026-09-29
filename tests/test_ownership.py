"""ControlRegistry (copied from mhs2core; same behavior)."""

import pytest

from mhs2revo.ownership import ControlClaimed, ControlRegistry


def test_unclaimed_allows_anyone():
    reg = ControlRegistry()
    reg.require(object())
    assert not reg.held


def test_claim_excludes_others_and_is_idempotent():
    reg = ControlRegistry()
    a, b = object(), object()
    token = reg.acquire(a, "t1")
    assert reg.acquire(a, "t2") == token
    reg.require(a)
    with pytest.raises(ControlClaimed):
        reg.require(b)
    with pytest.raises(ControlClaimed):
        reg.acquire(b, "t3")


def test_release_only_by_holder():
    reg = ControlRegistry()
    a, b = object(), object()
    reg.acquire(a, "t")
    assert not reg.release(b)
    assert reg.release(a)
    reg.require(b)


def test_stale_claim_expires(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("mhs2revo.ownership.time.monotonic", lambda: now[0])
    reg = ControlRegistry(timeout_s=10)
    a, b = object(), object()
    reg.acquire(a, "t")
    now[0] += 11
    reg.require(b)
    assert not reg.held
