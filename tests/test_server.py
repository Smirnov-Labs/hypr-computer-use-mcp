"""Tests for server tool wiring: focus-verify safety, frame-id contract, errors."""
import json
import threading
import time

import anyio
import pytest
from evdev import ecodes as e
from mcp.client import Client

from hypr_cua_mcp import (
    browser, cdp, clipboard, coords, hyprcontrol, hyprtree, inputs, server, taskrunner, tmux,
)


def _frame(**kw):
    d = dict(region_x=100, region_y=100, region_w=200, region_h=200,
             scale_x=1.0, scale_y=1.0, shot_w=200, shot_h=200, label="w")
    d.update(kw)
    return coords.CaptureFrame(**d)


# --- keyboard input must never fire when focus can't be verified ---

def test_type_text_raises_and_does_not_type_when_focus_fails(monkeypatch):
    monkeypatch.setattr(hyprtree, "find_window", lambda cid: {"id": cid})
    monkeypatch.setattr(hyprcontrol, "focus_window", lambda cid: False)  # focus didn't land
    typed = []
    monkeypatch.setattr(inputs, "type_text", lambda t, checkpoint=None: typed.append(t))
    with pytest.raises(Exception):
        server.type_text("rm -rf /", con_id="0xabc")
    assert typed == []  # the whole point: no keystrokes went anywhere


def test_type_text_raises_for_missing_window(monkeypatch):
    monkeypatch.setattr(hyprtree, "find_window", lambda cid: None)
    with pytest.raises(Exception):
        server.type_text("x", con_id="0xgone")


# --- pointer tools require a valid, current capture frame ---

def test_click_without_screenshot_raises(monkeypatch):
    monkeypatch.setattr(coords, "frames", coords.FrameStore())  # no capture yet
    with pytest.raises(coords.NoActiveCapture):
        server.click(10, 10)


def test_click_rejects_stale_frame_id(monkeypatch):
    store = coords.FrameStore()
    store.set_last(_frame())
    monkeypatch.setattr(coords, "frames", store)
    monkeypatch.setattr(inputs, "click", lambda *a, **k: pytest.fail("must not click"))
    with pytest.raises(coords.StaleFrame):
        server.click(10, 10, frame_id="cap-bogus")


def test_click_maps_through_resolved_frame(monkeypatch):
    store = coords.FrameStore()
    fid = store.set_last(_frame())  # region origin (100,100), scale 1.0
    monkeypatch.setattr(coords, "frames", store)
    got = {}
    monkeypatch.setattr(inputs, "click",
                        lambda gx, gy, button="left": got.update(gx=gx, gy=gy))
    server.click(10, 10, frame_id=fid)
    assert (got["gx"], got["gy"]) == (110, 110)


# --- move_mouse(follow=...) : opt-in hover-focus ---

def test_move_mouse_follow_focuses_window_under_cursor(monkeypatch):
    store = coords.FrameStore()
    fid = store.set_last(_frame())  # origin (100,100), scale 1.0
    monkeypatch.setattr(coords, "frames", store)
    moved = {}
    monkeypatch.setattr(inputs, "move", lambda gx, gy: moved.update(gx=gx, gy=gy))
    monkeypatch.setattr(hyprtree, "window_at", lambda gx, gy: {"id": "0xwin", "wm_class": "X"})
    focused = {}
    monkeypatch.setattr(hyprcontrol, "focus_window",
                        lambda cid: focused.update(cid=cid) or True)
    out = server.move_mouse(10, 10, frame_id=fid, follow=True)
    assert (moved["gx"], moved["gy"]) == (110, 110)  # still warps
    assert focused == {"cid": "0xwin"}               # and focuses what's there
    assert "0xwin" in out


def test_move_mouse_default_does_not_focus(monkeypatch):
    store = coords.FrameStore()
    fid = store.set_last(_frame())
    monkeypatch.setattr(coords, "frames", store)
    monkeypatch.setattr(inputs, "move", lambda gx, gy: None)
    monkeypatch.setattr(hyprcontrol, "focus_window",
                        lambda cid: pytest.fail("must not focus when follow is off"))
    server.move_mouse(10, 10, frame_id=fid)  # follow defaults False


def test_move_mouse_follow_noop_on_empty_space(monkeypatch):
    store = coords.FrameStore()
    fid = store.set_last(_frame())
    monkeypatch.setattr(coords, "frames", store)
    monkeypatch.setattr(inputs, "move", lambda gx, gy: None)
    monkeypatch.setattr(hyprtree, "window_at", lambda gx, gy: None)
    monkeypatch.setattr(hyprcontrol, "focus_window",
                        lambda cid: pytest.fail("no window under cursor -> no focus"))
    out = server.move_mouse(10, 10, frame_id=fid, follow=True)
    assert "no window" in out


# --- validation failures raise (SDK turns them into is_error) ---

def test_screenshot_unknown_output_raises(monkeypatch):
    monkeypatch.setattr(hyprtree, "get_outputs",
                        lambda: [{"name": "DP-1", "primary": True,
                                  "rect": {"x": 0, "y": 0, "w": 100, "h": 100}}])
    with pytest.raises(ValueError):
        server.screenshot(output="NOPE")


# --- hyprcontrol wiring ---

def test_launch_resets_idle_and_delegates(monkeypatch):
    seen = {}
    monkeypatch.setattr(inputs, "reset_idle", lambda: seen.setdefault("idle", True))
    monkeypatch.setattr(hyprcontrol, "launch", lambda cmd: seen.setdefault("cmd", cmd) or "ok")
    server.launch("alacritty")
    assert seen == {"idle": True, "cmd": "alacritty"}


def test_move_window_to_workspace_delegates(monkeypatch):
    seen = {}
    monkeypatch.setattr(hyprcontrol, "move_window_to_workspace",
                        lambda cid, ws: seen.update(cid=cid, ws=ws) or "moved")
    server.move_window_to_workspace("0xabc", "5")
    assert seen == {"cid": "0xabc", "ws": "5"}


# --- clipboard wiring (delegate; write muzzles the value) ---

def test_read_clipboard_delegates(monkeypatch):
    seen = {}
    monkeypatch.setattr(clipboard, "read_clipboard",
                        lambda sel: seen.update(sel=sel) or "cfut_X")
    assert server.read_clipboard("primary") == "cfut_X"
    assert seen == {"sel": "primary"}


def test_write_clipboard_delegates_and_hides_value(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        clipboard, "write_clipboard",
        lambda text, sel, secret: seen.update(text=text, sel=sel, secret=secret)
        or "wrote 3 chars to CLIPBOARD [secret]",
    )
    out = server.write_clipboard("abc", selection="clipboard", secret=True)
    assert seen == {"text": "abc", "sel": "clipboard", "secret": True}
    assert "abc" not in out


# --- tmux copilot wiring (delegate to the tmux module) ---

def test_tmux_run_delegates(monkeypatch):
    seen = {}
    monkeypatch.setattr(tmux, "run",
                        lambda target, command: seen.update(t=target, c=command) or "ran")
    assert server.tmux_run("work", "echo hi") == "ran"
    assert seen == {"t": "work", "c": "echo hi"}


def test_tmux_read_passes_lines(monkeypatch):
    seen = {}
    monkeypatch.setattr(tmux, "read_pane",
                        lambda target, lines: seen.update(t=target, n=lines) or "out")
    assert server.tmux_read("work", lines=120) == "out"
    assert seen == {"t": "work", "n": 120}


def test_tmux_list_delegates(monkeypatch):
    monkeypatch.setattr(tmux, "list_panes", lambda: [{"session": "work"}])
    assert "work" in server.tmux_list()


# --- CDP browser wiring (delegate; type muzzles the value) ---

def test_cdp_targets_delegates_and_serializes(monkeypatch):
    monkeypatch.setattr(cdp, "list_targets",
                        lambda: {"browser": "private", "tabs": [{"id": "T1", "url": "http://a"}]})
    out = server.cdp_targets()
    assert '"browser":"private"' in out and "T1" in out


def test_cdp_eval_delegates_with_timeout_and_json_encodes(monkeypatch):
    seen = {}
    monkeypatch.setattr(cdp, "eval_js",
                        lambda t, e, timeout: seen.update(t=t, e=e, timeout=timeout) or {"n": 7})
    out = server.cdp_eval("T1", "({n:7})", timeout=5)
    assert seen == {"t": "T1", "e": "({n:7})", "timeout": 5}
    assert out == '{"n":7}'


def test_cdp_open_and_navigate_pass_wait_for_and_timeout(monkeypatch):
    seen = {}
    monkeypatch.setattr(cdp, "open_tab",
                        lambda url, wait_for, timeout: seen.update(open=(url, wait_for, timeout))
                        or {"id": "N1", "timed_out": False})
    monkeypatch.setattr(cdp, "navigate",
                        lambda target, url, wait_for, timeout: seen.update(nav=(target, url, wait_for, timeout))
                        or {"id": target, "timed_out": True})
    assert "N1" in server.cdp_open("https://x", wait_for="#a", timeout=5)
    assert '"timed_out":true' in server.cdp_navigate("T1", "https://y")
    assert seen == {"open": ("https://x", "#a", 5), "nav": ("T1", "https://y", None, 30)}


def test_cdp_type_delegates_and_hides_text(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        cdp, "type_text",
        lambda t, s, x: seen.update(t=t, s=s, x=x) or "typed 6 chars into #f in T1",
    )
    out = server.cdp_type("T1", "#f", "s3kr3t")
    assert seen == {"t": "T1", "s": "#f", "x": "s3kr3t"}
    assert "s3kr3t" not in out  # value stays out of the tool's return


# --- task-runner wiring (delegate to the taskrunner module) ---

def test_task_start_delegates_and_serializes(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        taskrunner, "start",
        lambda name, command: seen.update(n=name, c=command)
        or {"name": name, "state": "running"},
    )
    out = server.task_start("build", "make all")
    assert seen == {"n": "build", "c": "make all"}
    assert "running" in out and "build" in out


def test_task_status_delegates_and_serializes(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        taskrunner, "status",
        lambda name, tail: seen.update(n=name, t=tail)
        or {"name": name, "state": "done", "exit_code": 0, "tail": "ok"},
    )
    out = server.task_status("build", tail=5)
    assert seen == {"n": "build", "t": 5}
    assert '"state":"done"' in out and '"exit_code":0' in out


def test_task_list_delegates(monkeypatch):
    monkeypatch.setattr(taskrunner, "list",
                        lambda: [{"name": "build", "state": "running"}])
    out = server.task_list()
    assert "build" in out and "running" in out


def test_task_send_delegates_with_enter_default(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        taskrunner, "send",
        lambda name, text, enter: seen.update(n=name, x=text, e=enter) or "ran",
    )
    assert server.task_send("build", "yes") == "ran"
    assert seen == {"n": "build", "x": "yes", "e": True}


def test_task_stop_delegates(monkeypatch):
    seen = {}
    monkeypatch.setattr(taskrunner, "stop",
                        lambda name: seen.update(n=name) or "stopped task build")
    assert server.task_stop("build") == "stopped task build"
    assert seen == {"n": "build"}


# --- the version clients see in the initialize handshake ---

def test_server_advertises_the_package_version():
    from importlib.metadata import version

    import hypr_cua_mcp

    assert server.mcp.version == version("hypr-cua-mcp")
    assert hypr_cua_mcp.__version__ == version("hypr-cua-mcp")


# --- text tools return plain text, not {"result": ...} structured content ---

def test_text_tools_advertise_no_output_schema():
    import asyncio

    tools = asyncio.run(server.mcp.list_tools())
    assert [t.name for t in tools if t.model_dump(by_alias=True).get("outputSchema")] == []


def test_text_tool_result_is_compact_plain_text(monkeypatch):
    import asyncio

    monkeypatch.setattr(tmux, "list_panes", lambda: [{"session": "w", "size": "80x24"}])
    res = asyncio.run(server.mcp.call_tool("tmux_list", {}))
    assert res.structured_content is None
    assert res.content[0].text == '[{"session":"w","size":"80x24"}]'


def test_cdp_read_passes_selector_and_max_chars(monkeypatch):
    seen = {}
    monkeypatch.setattr(cdp, "read_text",
                        lambda target, selector, max_chars: seen.update(a=(target, selector, max_chars))
                        or {"text": "x", "truncated": False})
    assert '"text":"x"' in server.cdp_read("T1", selector="main", max_chars=100)
    assert seen == {"a": ("T1", "main", 100)}


def test_cdp_screenshot_returns_an_image_and_a_caption_without_frame_id(monkeypatch):
    monkeypatch.setattr(cdp, "screenshot",
                        lambda t: (b"\x89PNGfake", {"title": "T", "url": "http://p/",
                                                    "width": 4, "height": 3}))
    img, caption = server.cdp_screenshot("T1")
    assert img.data == b"\x89PNGfake"
    assert "4x3px" in caption and "No frame_id" in caption


def test_lone_surrogates_are_escaped_so_the_transport_can_send_them(monkeypatch):
    import asyncio

    monkeypatch.setattr(cdp, "read_text",
                        lambda target, selector, max_chars: {"text": "cut \ud83d"})
    res = asyncio.run(server.mcp.call_tool("cdp_read", {"target": "T1"}))
    res.model_dump_json()  # raised PydanticSerializationError before the escape
    assert json.loads(res.content[0].text) == {"text": "cut \ud83d"}
    assert server._json({"t": "é"}) == '{"t":"é"}'


def test_main_installs_exit_handlers_before_serving(monkeypatch):
    order = []
    monkeypatch.setattr(server.sys, "argv", ["hypr-cua-mcp"])
    monkeypatch.setattr(browser, "install_exit_handlers", lambda: order.append("handlers"))
    monkeypatch.setattr(server.mcp, "run", lambda: order.append("run"))
    server.main()
    assert order == ["handlers", "run"]


def test_main_dispatches_serve_mode(monkeypatch):
    from hypr_cua_mcp import serve

    monkeypatch.setattr(server.sys, "argv", ["hypr-cua-mcp", "--serve"])
    monkeypatch.setattr(serve, "main", lambda: 0)
    monkeypatch.setattr(server.mcp, "run", lambda: pytest.fail("serve mode must not run stdio"))
    with pytest.raises(SystemExit) as e:
        server.main()
    assert e.value.code == 0


# --- one desktop lock across sessions ---

def test_desktop_tools_run_one_at_a_time(monkeypatch):
    store = coords.FrameStore()
    fid = store.set_last(_frame())
    monkeypatch.setattr(coords, "frames", store)
    events, started, release = [], threading.Event(), threading.Event()

    def slow_focus(cid):
        events.append("focus")
        started.set()
        release.wait(2)
        return True

    monkeypatch.setattr(hyprtree, "find_window", lambda cid: {"id": cid})
    monkeypatch.setattr(hyprcontrol, "focus_window", slow_focus)
    monkeypatch.setattr(inputs, "type_text", lambda t, checkpoint=None: events.append("type"))
    monkeypatch.setattr(inputs, "click", lambda gx, gy, button="left": events.append("click"))
    typer = threading.Thread(target=server.type_text, args=("hi",), kwargs={"con_id": "0xa"})
    typer.start()
    assert started.wait(2)
    clicker = threading.Thread(target=server.click, args=(1, 1), kwargs={"frame_id": fid})
    clicker.start()
    time.sleep(0.05)
    assert clicker.is_alive() and events == ["focus"]  # the click waits for the focus-and-type call
    release.set()
    typer.join(2)
    clicker.join(2)
    assert not typer.is_alive() and not clicker.is_alive()
    assert events == ["focus", "type", "click"]


class _KeyDowns:
    """A fake device that records key presses and flags the third one."""

    def __init__(self):
        self.downs, self.third = [], threading.Event()

    def write(self, etype, code, value):
        if etype == e.EV_KEY and value == 1:
            self.downs.append(code)
            if len(self.downs) == 3:
                self.third.set()

    def syn(self):
        pass


def test_a_cancelled_type_text_stops_typing(monkeypatch):
    ui = _KeyDowns()
    monkeypatch.setattr(inputs, "_device", lambda: ui)

    async def main():
        async with Client(server.mcp) as client:
            with anyio.CancelScope() as scope:  # the client gives up mid-call
                async with anyio.create_task_group() as tg:
                    tg.start_soon(client.call_tool, "type_text", {"text": "x" * 200})
                    await anyio.to_thread.run_sync(ui.third.wait, 2)
                    scope.cancel()

    anyio.run(main)
    assert 3 <= len(ui.downs) < 10  # it stopped, and _desktop_action released the lock


def test_type_text_cancelled_while_waiting_for_the_desktop_types_nothing(monkeypatch):
    ui = _KeyDowns()
    monkeypatch.setattr(inputs, "_device", lambda: ui)

    async def main():
        async with Client(server.mcp) as client:
            with anyio.CancelScope() as scope:
                async with anyio.create_task_group() as tg:
                    server._DESKTOP.acquire()  # another session's action is running
                    try:
                        tg.start_soon(client.call_tool, "type_text", {"text": "hello"})
                        await anyio.sleep(0.05)
                        scope.cancel()
                    finally:
                        server._DESKTOP.release()

    anyio.run(main)
    assert ui.downs == []


def test_wrapped_desktop_tools_keep_their_schema():
    import asyncio

    tools = {t.name: t.model_dump(by_alias=True) for t in asyncio.run(server.mcp.list_tools())}
    assert {"x", "y", "button", "frame_id"} <= set(tools["click"]["inputSchema"]["properties"])
