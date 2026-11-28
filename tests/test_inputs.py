"""Tests for inputs: evdev uinput event emission (device mocked; no real uinput/compositor)."""
import subprocess

import pytest
from evdev import ecodes as e

from hypr_cua_mcp import inputs


class FakeUI:
    def __init__(self):
        self.events = []  # (type, code, value)

    def write(self, etype, code, value):
        self.events.append((etype, code, value))

    def syn(self):
        pass


@pytest.fixture
def ui(monkeypatch):
    fake = FakeUI()
    monkeypatch.setattr(inputs, "_device", lambda: fake)
    monkeypatch.setattr(inputs, "_layout_extent", lambda: (7680, 2880))
    return fake


def test_button_rejects_unknown():
    with pytest.raises(ValueError):
        inputs._button("purple")


def test_scroll_rejects_unknown_direction(ui):
    with pytest.raises(ValueError):
        inputs.scroll(10, 10, direction="sideways")


def test_scale_maps_pixels_to_abs():
    assert inputs._scale(3840, 1440, (7680, 2880)) == (32768, 32768)  # layout centre -> round(0.5*65535)


def test_scale_clamps_out_of_range():
    assert inputs._scale(99999, -50, (7680, 2880)) == (inputs._ABS_MAX, 0)


def test_move_emits_scaled_abs(ui):
    inputs.move(3840, 1440)
    assert (e.EV_ABS, e.ABS_X, 32768) in ui.events
    assert (e.EV_ABS, e.ABS_Y, 32768) in ui.events


def test_click_emits_button_press_and_release(ui):
    inputs.click(0, 0, button="left")
    assert (e.EV_KEY, e.BTN_LEFT, 1) in ui.events
    assert (e.EV_KEY, e.BTN_LEFT, 0) in ui.events


def test_click_count_repeats_presses(ui):
    inputs.click(0, 0, button="right", count=2)
    downs = [ev for ev in ui.events if ev == (e.EV_KEY, e.BTN_RIGHT, 1)]
    assert len(downs) == 2


def test_scroll_down_uses_negative_wheel(ui):
    inputs.scroll(0, 0, direction="down", amount=3)
    wheels = [v for (t, c, v) in ui.events if t == e.EV_REL and c == e.REL_WHEEL]
    assert wheels == [-1, -1, -1]


def test_scroll_up_uses_positive_wheel(ui):
    inputs.scroll(0, 0, direction="up", amount=2)
    wheels = [v for (t, c, v) in ui.events if t == e.EV_REL and c == e.REL_WHEEL]
    assert wheels == [1, 1]


def test_type_text_letters_with_shift(ui):
    inputs.type_text("aB")
    assert (e.EV_KEY, e.KEY_A, 1) in ui.events
    assert (e.EV_KEY, e.KEY_B, 1) in ui.events
    assert (e.EV_KEY, e.KEY_LEFTSHIFT, 1) in ui.events  # for the capital B


def test_type_text_skips_unmapped_chars(ui):
    inputs.type_text("aéb")  # 'é' not on the US-ASCII map -> skipped; a/b still typed
    assert (e.EV_KEY, e.KEY_A, 1) in ui.events
    assert (e.EV_KEY, e.KEY_B, 1) in ui.events


class EvdevReader:
    """What the compositor gets from our device: the kernel's per-reader ring plus
    a reader that drains it on a schedule.

    The kernel gives each reader a ring of 128 events for this device (8 packets of
    12 events, rounded up to a power of two; drivers/input/evdev.c). When the reader
    falls a full ring behind, the kernel throws the unread backlog away and leaves
    SYN_DROPPED plus the newest event. Readers only see whole packets, and after
    SYN_DROPPED they skip to the next SYN_REPORT (the evdev protocol)."""

    RING = 128

    def __init__(self):
        self.ring = []
        self.overflows = 0
        self.text = ""
        self._shift = False
        self._skipping = False
        self._chars = {v: k for k, v in inputs._CHAR.items()}

    # the device side: what inputs.py writes
    def write(self, etype, code, value):
        self.ring.append((etype, code, value))
        if len(self.ring) == self.RING:
            self.ring = [(e.EV_SYN, e.SYN_DROPPED, 0), self.ring[-1]]
            self.overflows += 1

    def syn(self):
        self.write(e.EV_SYN, e.SYN_REPORT, 0)

    # the compositor side
    def read(self):
        ends = [i for i, ev in enumerate(self.ring) if ev == (e.EV_SYN, e.SYN_REPORT, 0)]
        if not ends:
            return
        packets, self.ring = self.ring[:ends[-1] + 1], self.ring[ends[-1] + 1:]
        for etype, code, value in packets:
            if (etype, code) == (e.EV_SYN, e.SYN_DROPPED):
                self._skipping = True
            elif (etype, code) == (e.EV_SYN, e.SYN_REPORT):
                self._skipping = False
            elif self._skipping or etype != e.EV_KEY:
                continue
            elif code == e.KEY_LEFTSHIFT:
                self._shift = bool(value)
            elif value == 1:
                self.text += self._chars.get((code, self._shift), "?")  # "?": shift got lost


class Clock:
    """Fake time for inputs.py; the reader drains its ring every `period` seconds."""

    def __init__(self, reader, period):
        self.reader, self.period = reader, period
        self.now, self.next_read = 0.0, period

    def sleep(self, seconds):
        self.now += seconds
        while self.next_read <= self.now:
            self.reader.read()
            self.next_read += self.period


def test_long_text_reaches_a_slow_reader_complete_and_in_order(monkeypatch):
    # A purge list of long URLs, heavy on shifted characters (8 events each).
    text = "\n".join(
        f"https://example.com/Assets/v2/Page_{i}.html?ref=Docs&id={i:04d}#Top" for i in range(12)
    )
    reader = EvdevReader()
    clock = Clock(reader, period=0.05)  # the compositor reads three 60 Hz frames late
    monkeypatch.setattr(inputs, "_device", lambda: reader)
    monkeypatch.setattr(inputs.time, "sleep", clock.sleep)

    inputs.type_text(text)
    reader.read()  # the compositor catches up afterwards

    assert reader.overflows == 0
    assert reader.text == text


class _Cancelled(Exception):
    pass


def test_a_cancel_during_the_gap_stops_the_next_character(ui, monkeypatch):
    cancelled = False

    def sleep(seconds):  # the cancel arrives while type_text waits between characters
        nonlocal cancelled
        cancelled = True

    def checkpoint():
        if cancelled:
            raise _Cancelled

    monkeypatch.setattr(inputs.time, "sleep", sleep)
    with pytest.raises(_Cancelled):
        inputs.type_text("a\n", checkpoint=checkpoint)
    assert (e.EV_KEY, e.KEY_A, 1) in ui.events
    assert (e.EV_KEY, e.KEY_ENTER, 1) not in ui.events  # a stray Enter would submit the half-typed text


def test_key_chord_order_ctrl_s(ui):
    inputs.key("ctrl+s")
    seq = [(c, v) for (t, c, v) in ui.events if t == e.EV_KEY]
    assert seq.index((e.KEY_LEFTCTRL, 1)) < seq.index((e.KEY_S, 1))
    assert seq.index((e.KEY_S, 0)) < seq.index((e.KEY_LEFTCTRL, 0))


def test_key_named(ui):
    inputs.key("Return")
    assert (e.EV_KEY, e.KEY_ENTER, 1) in ui.events


def test_key_unknown_modifier_raises(ui):
    with pytest.raises(ValueError):
        inputs.key("hyper+x")


def test_key_unknown_key_raises(ui):
    with pytest.raises(ValueError):
        inputs.key("ctrl+notakey")


def test_reset_idle_is_noop():
    assert inputs.reset_idle() is None


def test_mouse_location_parses_cursorpos(monkeypatch):
    class R:
        stdout = "1234, 567\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: R())
    assert inputs.mouse_location() == {"x": 1234, "y": 567}


def test_key_bare_capital_adds_shift(ui):
    inputs.key("A")  # bare capital -> shift + KEY_A
    assert (e.EV_KEY, e.KEY_LEFTSHIFT, 1) in ui.events
    assert (e.EV_KEY, e.KEY_A, 1) in ui.events


def test_key_bare_shifted_symbol_adds_shift(ui):
    inputs.key("!")  # -> shift + KEY_1
    assert (e.EV_KEY, e.KEY_LEFTSHIFT, 1) in ui.events
    assert (e.EV_KEY, e.KEY_1, 1) in ui.events


def test_layout_extent_uses_logical_size(monkeypatch):
    import json
    mons = [{"x": 0, "y": 0, "width": 3840, "height": 2160, "scale": 2.0}]

    class R:
        returncode = 0
        stdout = json.dumps(mons)
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: R())
    assert inputs._layout_extent() == (1920.0, 1080.0)  # physical / scale


def test_each_pointer_action_reads_the_current_layout(ui, monkeypatch):
    extents = iter([(1000, 1000), (2000, 1000)])
    monkeypatch.setattr(inputs, "_layout_extent", lambda: next(extents))
    inputs.move(500, 500)
    inputs.move(500, 500)  # a monitor was added in between
    xs = [v for (t, c, v) in ui.events if t == e.EV_ABS and c == e.ABS_X]
    assert xs == [32768, 16384]


def test_drag_reads_the_layout_once_before_the_button_goes_down(ui, monkeypatch):
    calls = []
    monkeypatch.setattr(inputs, "_layout_extent", lambda: calls.append(1) or (1000, 1000))
    inputs.drag(0, 0, 500, 500)
    assert calls == [1]
