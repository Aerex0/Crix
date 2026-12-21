"""Keyboard and mouse tools (thin layer over ``incanta.input``)."""

from __future__ import annotations

import asyncio
from typing import Literal

from incanta.core.tools import Risk, tool
from incanta.input import get_input
from incanta.input import paste_text as _paste
from incanta.input.keys import lookup, split_combo, split_sequence


def _t(fn, *a, **k):
    return asyncio.to_thread(fn, *a, **k)


@tool(risk=Risk.LOW, category="input")
async def type_text(text: str, submit: bool = False) -> str:
    """Type text into the focused window as if on the keyboard (any language; non-ASCII is pasted).

    Args:
        text: The exact text to type.
        submit: Press Enter afterwards.
    """
    inp = get_input()
    await _t(inp.type_text, text)
    if submit:
        await _t(inp.key, "Return")
    return f"Typed {len(text)} characters{' and pressed Enter' if submit else ''}."


@tool(risk=Risk.LOW, category="input")
async def press_keys(keys: str, repeat: int = 1) -> str:
    """Press a key or shortcut, e.g. "ctrl+c", "super+1", "alt+tab", "Return", "volumeup", "f5".

    Several combos separated by spaces are pressed in order: "ctrl+a Delete".

    Args:
        keys: Combo(s) joined with "+", separated by spaces.
        repeat: Press the whole sequence this many times (max 50).
    """
    combos = split_sequence(keys)
    if not combos:
        raise ValueError("No keys given.")
    for c in combos:  # validate everything before pressing anything
        for part in split_combo(c):
            lookup(part)
    inp = get_input()
    for _ in range(max(1, min(int(repeat), 50))):
        for c in combos:
            await _t(inp.key, c)
    return f"Pressed {keys}{f' x{repeat}' if repeat > 1 else ''}."


@tool(risk=Risk.LOW, category="input")
async def paste_text(text: str) -> str:
    """Paste text into the focused window via the clipboard (fast for long text; restores the old clipboard).

    Args:
        text: Text to paste.
    """
    await _t(_paste, text)
    return f"Pasted {len(text)} characters."


@tool(risk=Risk.LOW, category="input")
async def click_at(x: int, y: int, button: Literal["left", "right", "middle"] = "left", count: int = 1) -> str:
    """Click at raw screen coordinates. LAST RESORT: prefer click_element / click_mark, which find the target for you.

    Args:
        x: Logical pixels from the left of the whole desktop layout.
        y: Logical pixels from the top.
        button: left, right or middle.
        count: 2 for a double-click.
    """
    await _t(get_input().click, int(x), int(y), button, max(1, min(int(count), 3)))
    kind = {1: "Clicked", 2: "Double-clicked", 3: "Triple-clicked"}[max(1, min(int(count), 3))]
    return f"{kind} {button if button != 'left' else ''} at {x},{y}.".replace("  ", " ")


@tool(risk=Risk.LOW, category="input")
async def move_mouse(x: int, y: int) -> str:
    """Move the mouse pointer to screen coordinates (e.g. to hover). Prefer element-based tools when possible.

    Args:
        x: Logical pixels from the left.
        y: Logical pixels from the top.
    """
    await _t(get_input().move, int(x), int(y))
    return f"Moved the pointer to {x},{y}."


@tool(risk=Risk.LOW, category="input")
async def scroll(direction: Literal["up", "down", "left", "right"] = "down", amount: int = 5,
                 x: int | None = None, y: int | None = None) -> str:
    """Scroll the window under the pointer.

    Args:
        direction: up, down, left or right.
        amount: Wheel notches (about 3 lines each), 1-50.
        x: Optionally move the pointer here first.
        y: Optionally move the pointer here first.
    """
    inp = get_input()
    if x is not None and y is not None:
        await _t(inp.move, int(x), int(y))
    await _t(inp.scroll, direction, max(1, min(int(amount), 50)))
    return f"Scrolled {direction}."


@tool(risk=Risk.LOW, category="input")
async def drag(x1: int, y1: int, x2: int, y2: int) -> str:
    """Drag with the left button from one point to another (raw coordinates; last resort).

    Args:
        x1: Start x.
        y1: Start y.
        x2: End x.
        y2: End y.
    """
    await _t(get_input().drag, int(x1), int(y1), int(x2), int(y2))
    return f"Dragged from {x1},{y1} to {x2},{y2}."


