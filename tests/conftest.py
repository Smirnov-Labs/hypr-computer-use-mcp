"""Suite-wide guard: no test may reach a real Chrome or signal a real process.

Port 1 never answers and autolaunch is off, so code that misses its fakes fails
fast instead of probing port 9222. Spawning Chrome and signalling a process group
are tripwires; the lifecycle tests replace them with fakes."""
import threading

import pytest
from evdev import ecodes as e

from hypr_cua_mcp import browser, inputs


class KeyRecorder:
    """A fake input device: records key presses, tracks which keys are held, and
    sets `third` on the third press."""

    def __init__(self):
        self.downs, self.held, self.third = [], set(), threading.Event()

    def write(self, etype, code, value):
        if etype != e.EV_KEY:
            return
        if value:
            self.downs.append(code)
            self.held.add(code)
            if len(self.downs) == 3:
                self.third.set()
        else:
            self.held.discard(code)

    def syn(self):
        pass


@pytest.fixture
def keys(monkeypatch):
    rec = KeyRecorder()
    monkeypatch.setattr(inputs, "_device", lambda: rec)
    return rec


@pytest.fixture(autouse=True)
def _no_real_chrome(monkeypatch):
    monkeypatch.setenv("HYPR_CUA_CDP_PORT", "1")
    monkeypatch.setenv("HYPR_CUA_CDP_AUTOLAUNCH", "0")
    monkeypatch.setattr(
        browser, "_spawn", lambda argv: pytest.fail(f"real Chrome spawn blocked in tests: {argv}"))
    monkeypatch.setattr(
        browser, "_killpg", lambda pid, sig: pytest.fail(f"real signal blocked in tests: {pid} {sig}"))
