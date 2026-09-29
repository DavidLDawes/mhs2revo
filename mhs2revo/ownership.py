"""Session-scoped exclusive control of the camera's state-changing tools.

Copied from mhs2core's `ownership.py` (same design, same reasons - see that module
and mhs2core/MHS-PROPOSAL.md §4 uncertainty 1), not imported: there is no shared
package yet, and two copies are the point at which to decide whether there should be.

Gates the tools that change what the camera is doing or what it will do next
(`connect_camera`, `set_property`, `start_stream`, `capture`, `restart_camera`,
`delete_scan`). Never gates reads, and never gates the stop paths
(`stop_stream`, `disconnect_camera`): stopping must never depend on having claimed
the device first.

A claim with no gated call from its session for `timeout_s` expires, since MCP's
stdio transport gives no clean "session closed" signal to release it.
"""

from __future__ import annotations

import time


class ControlClaimed(PermissionError):
    """A gated call came from a session that doesn't hold the claim."""


class ControlRegistry:
    def __init__(self, timeout_s: float = 300.0):
        self.timeout_s = timeout_s
        self._owner = None
        self._token: str | None = None
        self._last_seen = 0.0

    def _expire_if_stale(self, now: float) -> None:
        if self._owner is not None and (now - self._last_seen) > self.timeout_s:
            self._owner = None
            self._token = None

    @property
    def held(self) -> bool:
        self._expire_if_stale(time.monotonic())
        return self._owner is not None

    def acquire(self, session: object, token: str) -> str:
        """Claim control for `session`. Idempotent for the holder (returns the
        existing token); raises ControlClaimed if another session holds it."""
        now = time.monotonic()
        self._expire_if_stale(now)
        if self._owner is not None and self._owner is not session:
            raise ControlClaimed("the camera is already claimed by another session")
        if self._owner is None:
            self._token = token
        self._owner = session
        self._last_seen = now
        return self._token

    def release(self, session: object) -> bool:
        """Release `session`'s claim. False, harmlessly, if it doesn't hold one."""
        if self._owner is session:
            self._owner = None
            self._token = None
            return True
        return False

    def require(self, session: object) -> None:
        """Raise ControlClaimed unless nobody holds the claim or `session` does.
        Refreshes the claim's activity time on success."""
        now = time.monotonic()
        self._expire_if_stale(now)
        if self._owner is None:
            return
        if self._owner is not session:
            raise ControlClaimed(
                "the camera is claimed by another session - call acquire_control() "
                "first, or wait for the claim to be released"
            )
        self._last_seen = now
