"""Hyprland/Wayland computer-use MCP server.

Tools let a model SEE the desktop (per-output / per-window screenshots via grim),
UNDERSTAND it (the hyprctl tree), and DRIVE it (click / type / key / scroll via a
uinput device).

Two safety contracts enforced here:
- Pointer tools take the `frame_id` of the screenshot they were reasoned against,
  and the server rejects a stale/absent one instead of silently mapping against
  "whatever screenshot happened last" (races) or raw global pixels (no screenshot).
- Keyboard tools with a `con_id` (window address) VERIFY focus actually landed
  before sending any keystroke — a stale address fails loudly rather than typing
  into the wrong window.

Scope: read + focus + input + Hyprland control (workspaces / float / launch, in
hyprcontrol.py; the `run_dispatch` escape hatch blocks `exit`). Window ids are
Hyprland addresses ("0x...") from list_windows.
"""
from __future__ import annotations

import functools
import json
import os
import sys
import threading

from anyio import from_thread
from mcp.server.mcpserver import MCPServer, Image

from . import __version__, browser, capture, cdp, clipboard, coords, hyprcontrol, hyprtree, inputs, taskrunner, tmux

mcp = MCPServer("hypr-cua", version=__version__)


def _json(obj) -> str:
    """Compact JSON for tool results: no indentation, non-ASCII text kept as is.

    Page text can hold a lone UTF-16 surrogate, which the MCP transport cannot
    encode, so those are escaped as \\uXXXX (still valid JSON)."""
    text = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


_DESKTOP = threading.RLock()


def _desktop_action(fn):
    """Run a tool that acts on the desktop under one process-wide lock, so two
    sessions' focus-then-type or clicks can't interleave. A call cancelled while it
    waited for the lock does nothing. Read-only tools skip it."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _DESKTOP:
            _raise_if_cancelled()
            return fn(*args, **kwargs)
    return wrapper


def _raise_if_cancelled() -> None:
    """Raise once the client cancels the MCP request running this tool, or leaves.

    The SDK runs a sync tool in an AnyIO worker thread and lets the thread finish
    even after the request is cancelled. Paced typing holds the desktop lock for
    seconds, so _desktop_action calls this once it has the lock, and type_text calls
    it between characters. Outside a worker thread (selftest, direct calls) it does
    nothing."""
    try:
        from_thread.check_cancelled()
    except RuntimeError:  # not in an AnyIO worker thread
        pass


def _shot_response(shot: capture.Shot):
    """Store the mapping under a fresh id and return [image, caption]."""
    frame_id = coords.frames.set_last(shot.frame)
    meta = shot.frame.as_dict()
    meta["frame_id"] = frame_id
    caption = (
        f"Screenshot of {meta['captured']} — "
        f"{meta['screenshot_size']['w']}x{meta['screenshot_size']['h']}px. "
        f"frame_id={frame_id!r}. Give click/move/scroll/drag coordinates in THIS "
        "image's pixel space (top-left = 0,0) and pass this frame_id so the server "
        "maps against the screenshot you actually saw.\n" + _json(meta)
    )
    return [Image(data=shot.png, format="png"), caption]


# --- perception -------------------------------------------------------------

@mcp.tool(structured_output=False)
def list_windows() -> str:
    """List all Hyprland windows: id (address), class, title, workspace, output,
    global geometry, floating/focus/visibility. Use the `id` for focus/screenshot."""
    return _json(hyprtree.list_windows())


@mcp.tool(structured_output=False)
def get_outputs() -> str:
    """List active outputs (monitors) with their global geometry, scale, workspace."""
    return _json(hyprtree.get_outputs())


@mcp.tool(structured_output=False)
def screenshot(output: str | None = None):
    """Screenshot one output (monitor); defaults to the focused output.

    Pass an output name from get_outputs (e.g. "DP-1") to target another monitor.
    Returns the image plus a frame_id — pass that frame_id to click/move/etc.
    """
    outs = hyprtree.get_outputs()
    if output:
        target = next((o for o in outs if o["name"] == output), None)
        if target is None:
            raise ValueError(
                f"no such output {output!r}; available: {[o['name'] for o in outs]}"
            )
    else:
        target = hyprtree.primary_output(outs)
    if target is None:
        raise RuntimeError("no active outputs found")
    r = target["rect"]
    shot = capture.capture_region(r["x"], r["y"], r["w"], r["h"], f"output {target['name']}")
    return _shot_response(shot)


@mcp.tool(structured_output=False)
def screenshot_window(con_id: str):
    """Full-resolution screenshot cropped to a single window (by address).

    NOTE: this crops the layout grab by the window's *geometry*. The window must be
    on its monitor's active workspace (else the region shows whatever IS there);
    a floating window sitting on top can also occlude it. A warning is added to the
    caption when the window isn't focused.
    """
    w = hyprtree.find_window(con_id)
    if w is None:
        raise ValueError(f"no window with address {con_id}; call list_windows first")
    if not w["visible"]:
        raise ValueError(
            f"window {con_id} ({w['wm_class']}) is not on its monitor's active "
            f"workspace ({w['workspace']!r}); focus_window it first, or screenshot its output"
        )
    r = w["rect"]
    label = f"window {con_id} ({w['wm_class'] or '?'}: {w['title'] or ''})".strip()
    if not w["focused"]:
        label += " [not focused — a floating window on top may occlude these pixels]"
    shot = capture.capture_region(r["x"], r["y"], r["w"], r["h"], label)
    return _shot_response(shot)


# --- pointer (coordinates are in the named screenshot's pixel space) ---------

@mcp.tool(structured_output=False)
@_desktop_action
def click(x: float, y: float, button: str = "left", frame_id: str | None = None) -> str:
    """Click at (x,y) in the pixels of screenshot `frame_id` (default: the last
    screenshot). button: left|middle|right. Errors if no screenshot exists yet or
    the frame_id is stale."""
    frame = coords.frames.resolve(frame_id)
    gx, gy = frame.to_global(x, y)
    inputs.reset_idle()
    inputs.click(gx, gy, button)
    return f"{button} click at shot({x},{y}) -> screen({gx},{gy}) [frame {frame_id or 'last'}: {frame.label}]"


@mcp.tool(structured_output=False)
@_desktop_action
def double_click(x: float, y: float, button: str = "left", frame_id: str | None = None) -> str:
    """Double-click at (x,y) in screenshot `frame_id`'s pixel space."""
    frame = coords.frames.resolve(frame_id)
    gx, gy = frame.to_global(x, y)
    inputs.reset_idle()
    inputs.click(gx, gy, button, count=2)
    return f"double {button} click at screen({gx},{gy})"


@mcp.tool(structured_output=False)
@_desktop_action
def move_mouse(x: float, y: float, frame_id: str | None = None, follow: bool = False) -> str:
    """Move the pointer to (x,y) in screenshot `frame_id`'s pixel space.

    follow=True mimics a physical mouse's hover-focus: after moving, give keyboard
    focus to the window under the cursor. The synthetic pointer alone does NOT
    trigger Hyprland's own follow_mouse on a warp, so focus is set explicitly.
    No-op focus if the cursor lands on empty space or a bar. (A plain click already
    focuses what it hits — use follow to focus by hovering, without clicking.)
    """
    frame = coords.frames.resolve(frame_id)
    gx, gy = frame.to_global(x, y)
    inputs.reset_idle()
    inputs.move(gx, gy)
    msg = f"moved to screen({gx},{gy})"
    if follow:
        w = hyprtree.window_at(gx, gy)
        if w is None:
            msg += " · follow: no window there"
        elif hyprcontrol.focus_window(w["id"]):
            msg += f" · follow: focused {w['id']} ({w['wm_class']})"
        else:
            msg += f" · follow: {w['id']} focus did not land"
    return msg


@mcp.tool(structured_output=False)
@_desktop_action
def drag(x1: float, y1: float, x2: float, y2: float, button: str = "left",
         frame_id: str | None = None) -> str:
    """Drag from (x1,y1) to (x2,y2), coords in screenshot `frame_id`'s pixel space."""
    frame = coords.frames.resolve(frame_id)
    gx1, gy1 = frame.to_global(x1, y1)
    gx2, gy2 = frame.to_global(x2, y2)
    inputs.reset_idle()
    inputs.drag(gx1, gy1, gx2, gy2, button)
    return f"dragged screen({gx1},{gy1})->({gx2},{gy2})"


@mcp.tool(structured_output=False)
@_desktop_action
def scroll(x: float, y: float, direction: str = "down", amount: int = 3,
           frame_id: str | None = None) -> str:
    """Scroll at (x,y) (screenshot `frame_id` pixel space). direction: up|down."""
    frame = coords.frames.resolve(frame_id)
    gx, gy = frame.to_global(x, y)
    inputs.reset_idle()
    inputs.scroll(gx, gy, direction, amount)
    return f"scrolled {direction} x{amount} at screen({gx},{gy})"


# --- keyboard + focus -------------------------------------------------------

def _focus_or_raise(con_id: str) -> None:
    """Focus con_id (address), or raise — so keystrokes never go to an unverified window."""
    if hyprtree.find_window(con_id) is None:
        raise ValueError(f"no window with address {con_id}; call list_windows first")
    if not hyprcontrol.focus_window(con_id):
        raise RuntimeError(
            f"could not focus window {con_id} (gone, or focus did not land); "
            "refusing to send input to the wrong window"
        )


@mcp.tool(structured_output=False)
@_desktop_action
def focus_window(con_id: str) -> str:
    """Give keyboard focus to a window (by address). Raises if focus can't land."""
    _focus_or_raise(con_id)
    return f"focused {con_id}"


@mcp.tool(structured_output=False)
@_desktop_action
def type_text(text: str, con_id: str | None = None) -> str:
    """Type text into the focused window. If con_id (address) is given, focus it
    first and fail (no keystrokes sent) if that focus can't be verified.

    NOTE: US-ASCII only (uinput has no unicode-compose path); unmapped characters
    are skipped, and embedded newlines are Enter keypresses. Types about 125
    characters a second; for long text, write_clipboard and paste instead.
    """
    if con_id is not None:
        _focus_or_raise(con_id)
    inputs.reset_idle()
    inputs.type_text(text, checkpoint=_raise_if_cancelled)
    return f"typed {len(text)} chars" + (f" into {con_id}" if con_id is not None else "")


@mcp.tool(structured_output=False)
@_desktop_action
def key(keys: str, con_id: str | None = None) -> str:
    """Press a key/chord (e.g. 'ctrl+s', 'Return', 'alt+Tab'). If con_id (address)
    is given, focus it first and fail if that focus can't be verified."""
    if con_id is not None:
        _focus_or_raise(con_id)
    inputs.reset_idle()
    inputs.key(keys)
    return f"pressed {keys}"


@mcp.tool(structured_output=False)
def get_mouse() -> str:
    """Current global pointer location."""
    return _json(inputs.mouse_location())


# --- clipboard (exact text in/out; no OCR) ----------------------------------

@mcp.tool(structured_output=False)
def read_clipboard(selection: str = "clipboard") -> str:
    """Read the text of a Wayland selection: 'clipboard' (Ctrl-C / Ctrl-Shift-V)
    or 'primary' (select / middle-click). Returns '' if empty."""
    return clipboard.read_clipboard(selection)


@mcp.tool(structured_output=False)
def write_clipboard(text: str, selection: str = "clipboard", secret: bool = False) -> str:
    """Set a Wayland selection ('clipboard' or 'primary') to text, then paste with
    key('ctrl+v' or 'ctrl+shift+v') or a middle-click. Returns only a length
    summary — never the value. secret=True marks the value for redaction in this
    server's action log (not built yet) and keeps it out of the return; the text
    still transits this tool call, so it appears in the MCP client's transcript."""
    return clipboard.write_clipboard(text, selection, secret)


# --- tmux copilot: drive terminals invisibly (no window / no focus) ---------

@mcp.tool(structured_output=False)
def tmux_list() -> str:
    """List the copilot's tmux panes — session, pane, running command, size, state.

    They live on a dedicated 'hypr-cua' tmux socket, isolated from your real
    (default-socket) sessions. Detached = no window, no focus, zero screen
    footprint — the way to run terminal work on a non-visible workspace."""
    return _json(tmux.list_panes())


@mcp.tool(structured_output=False)
def tmux_new(name: str, command: str | None = None) -> str:
    """Create a detached copilot session `name` running a shell (or `command`).
    No window, no focus. Drive it with tmux_run/tmux_keys, read it with tmux_read."""
    return f"created session {tmux.new_pane(name, command)}"


@mcp.tool(structured_output=False)
def tmux_run(target: str, command: str) -> str:
    """Type a shell command line into session `target` and press Enter. Read the
    output afterward with tmux_read (the shell persists between calls)."""
    return tmux.run(target, command)


@mcp.tool(structured_output=False)
def tmux_keys(target: str, keys: str) -> str:
    """Send interpreted tmux keys to `target` (e.g. 'C-c' to interrupt, 'Up',
    'Escape', 'q') — for TUIs / control sequences, not literal command text."""
    return tmux.send_keys(target, keys)


@mcp.tool(structured_output=False)
def tmux_read(target: str, lines: int = 50) -> str:
    """Capture session `target`'s terminal text (last `lines` incl. scrollback)."""
    return tmux.read_pane(target, lines)


@mcp.tool(structured_output=False)
def tmux_kill(target: str) -> str:
    """Kill copilot session `target` (only touches the isolated 'hypr-cua' socket)."""
    return tmux.kill(target)


# --- CDP browser (drive Chrome tabs over the DevTools protocol; no focus) ---

@mcp.tool(structured_output=False)
def cdp_targets() -> str:
    """List the copilot browser's tabs as JSON {browser, tabs: [{id, title, url}]}.
    `browser` is "automation" (the Chrome on port 9222) or "private" (a headless
    Chrome hypr-cua started because nothing answered on 9222; it stops after 10
    idle minutes, and its tabs and cookies go with it). Use a tab's `id` with the
    other cdp_* tools."""
    return _json(cdp.list_targets())


@mcp.tool(structured_output=False)
def cdp_open(url: str = "about:blank", wait_for: str | None = None, timeout: float = 30) -> str:
    """Open a new tab at `url` and wait for it to load, plus for CSS selector
    `wait_for` if given. Returns JSON {id, url, title, ready_state, waited_ms,
    timed_out}. A page still loading at `timeout` (1 to 300 s) returns
    timed_out=true instead of failing."""
    return _json(cdp.open_tab(url, wait_for=wait_for, timeout=timeout))


@mcp.tool(structured_output=False)
def cdp_navigate(target: str, url: str, wait_for: str | None = None, timeout: float = 30) -> str:
    """Navigate a tab (by id from cdp_targets) and wait like cdp_open. Returns the
    same JSON."""
    return _json(cdp.navigate(target, url, wait_for=wait_for, timeout=timeout))


@mcp.tool(structured_output=False)
def cdp_eval(target: str, expression: str, timeout: float = 30) -> str:
    """Evaluate a JavaScript expression in a tab and return its value as JSON.
    Promises are awaited. `timeout` (1 to 300 s) bounds the whole call. A thrown JS
    exception is an error."""
    return _json(cdp.eval_js(target, expression, timeout=timeout))


@mcp.tool(structured_output=False)
def cdp_read(target: str, selector: str | None = None, max_chars: int = 20000) -> str:
    """Read the visible text (innerText) of a tab, or of the first element matching
    CSS `selector`, as JSON {title, url, text, chars_total, truncated}. The text is
    cut to max_chars inside the page."""
    return _json(cdp.read_text(target, selector=selector, max_chars=max_chars))


@mcp.tool(structured_output=False)
def cdp_screenshot(target: str):
    """Screenshot a tab's viewport in the copilot browser (no window focus needed).
    The image has no frame_id: act on the page with cdp_click or cdp_eval, not with
    the desktop pointer tools."""
    png, meta = cdp.screenshot(target)
    caption = (
        f"Screenshot of tab {target} ({meta['title']!r}, {meta['url']}), "
        f"{meta['width']}x{meta['height']}px. No frame_id: the desktop pointer tools "
        "can't act on this image; use cdp_click or cdp_eval."
    )
    return [Image(data=png, format="png"), caption]


@mcp.tool(structured_output=False)
def cdp_click(target: str, selector: str) -> str:
    """Click the first element matching a CSS selector in a tab (by id). Errors if
    nothing matches the selector."""
    return cdp.click(target, selector)


@mcp.tool(structured_output=False)
def cdp_type(target: str, selector: str, text: str) -> str:
    """Type text into the element matching a CSS selector in a tab (by id): sets its
    value and dispatches input/change events. Returns a length summary — not the text."""
    return cdp.type_text(target, selector, text)


@mcp.tool(structured_output=False)
def cdp_close(target: str) -> str:
    """Close a tab (by id) in the copilot browser."""
    return cdp.close_tab(target)


# --- task-runner: launch a job and watch it work (hidden tmux session) ------

@mcp.tool(structured_output=False)
def task_start(name: str, command: str) -> str:
    """Launch `command` as a background TASK in a hidden copilot tmux session — no
    window, no focus, zero screen footprint. The command is wrapped so completion
    is detectable (a `__TASK_DONE__:<exit_code>` sentinel), so you can poll it with
    task_status. Returns the task's initial {name, state} as JSON. Names must be
    unique and free of ':', '.', '/', and whitespace."""
    return _json(taskrunner.start(name, command))


@mcp.tool(structured_output=False)
def task_status(name: str, tail: int = 20) -> str:
    """Check a task: JSON {name, state, exit_code?, tail}. state is 'running' (still
    going), 'done' (finished — `exit_code` 0 = success, non-zero = failure), or
    'missing' (no such task). `tail` = that many last lines of its output."""
    return _json(taskrunner.status(name, tail))


@mcp.tool(structured_output=False)
def task_list() -> str:
    """List all tasks with their state (running | done+exit_code) as JSON — the
    copilot tmux sessions started via task_start (plain tmux sessions excluded)."""
    return _json(taskrunner.list())


@mcp.tool(structured_output=False)
def task_send(name: str, text: str, enter: bool = True) -> str:
    """Send input to a running task — e.g. answer a prompt it's blocked on. Default
    types `text` + Enter; enter=False sends interpreted keys ('C-c', 'Up', 'Escape')
    for control sequences. (Detecting that a task is waiting on input is best-effort:
    read task_status's tail and answer accordingly.)"""
    return taskrunner.send(name, text, enter)


@mcp.tool(structured_output=False)
def task_stop(name: str) -> str:
    """Stop a task by killing its hidden tmux session (only touches the isolated
    'hypr-cua' copilot socket)."""
    return taskrunner.stop(name)


# --- Hyprland control (workspace / float / launch / layout) -----------------

@mcp.tool(structured_output=False)
@_desktop_action
def launch(command: str) -> str:
    """Launch an app via Hyprland's exec dispatcher. Opens on the current
    workspace — pair with goto_workspace or move_window_to_workspace to place it."""
    inputs.reset_idle()
    return hyprcontrol.launch(command)


@mcp.tool(structured_output=False)
@_desktop_action
def goto_workspace(workspace: str) -> str:
    """Switch the focused monitor to a workspace (created if absent). Numeric names
    match by number; other names are matched literally."""
    return hyprcontrol.goto_workspace(workspace)


@mcp.tool(structured_output=False)
@_desktop_action
def move_window_to_workspace(con_id: str, workspace: str) -> str:
    """Move a window (by address) to a workspace without following it."""
    return hyprcontrol.move_window_to_workspace(con_id, workspace)


@mcp.tool(structured_output=False)
@_desktop_action
def set_floating(con_id: str, enable: bool = True) -> str:
    """Enable/disable floating for a window (by address)."""
    return hyprcontrol.set_floating(con_id, enable)


@mcp.tool(structured_output=False)
@_desktop_action
def layout_message(message: str) -> str:
    """Send a message to the active layout engine (dwindle/master), e.g.
    'togglesplit', 'swapsplit', 'orientationnext'. (Hyprland has no per-window
    splith/tabbed/stacking like i3.)"""
    return hyprcontrol.layout_message(message)


@mcp.tool(structured_output=False)
@_desktop_action
def run_dispatch(dsp_expr: str) -> str:
    """Escape hatch: run a raw Hyprland dispatcher as the Lua expression passed to
    hl.dispatch(...), e.g. 'hl.dsp.window.fullscreen({})' or 'hl.dsp.window.move({ direction = "l" })'.
    `exit` is blocked."""
    return hyprcontrol.run_dispatch(dsp_expr)


# --- entry point ------------------------------------------------------------

def selftest() -> int:
    """Read-only smoke test: hypr tree + outputs + one capture + mouse query. No clicks."""
    print(f"WAYLAND_DISPLAY={os.environ.get('WAYLAND_DISPLAY')!r}")
    outs = hyprtree.get_outputs()
    print(f"outputs: {[o['name'] for o in outs]}")
    wins = hyprtree.list_windows()
    print(f"windows: {len(wins)} (focused: {[w['title'] for w in wins if w['focused']]})")
    prim = hyprtree.primary_output(outs)
    if prim:
        r = prim["rect"]
        shot = capture.capture_region(r["x"], r["y"], r["w"], r["h"], f"output {prim['name']}")
        f = shot.frame
        print(
            f"capture {prim['name']}: {f.shot_w}x{f.shot_h} "
            f"scale_x={f.scale_x:.4f} scale_y={f.scale_y:.4f} png={len(shot.png)}B"
        )
    print(f"mouse: {inputs.mouse_location()}")
    print("selftest OK")
    return 0


def main() -> None:
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    if "--serve" in sys.argv:
        from . import serve
        raise SystemExit(serve.main())
    browser.install_exit_handlers()  # stop a private Chrome on SIGINT/SIGTERM/exit
    mcp.run()  # stdio transport


if __name__ == "__main__":
    main()
