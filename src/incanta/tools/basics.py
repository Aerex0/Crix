"""Basic tools: time, date, math, waiting and progress announcements."""

from __future__ import annotations

import ast
import asyncio
import math
import operator
from datetime import datetime

from incanta.core.tools import Risk, ToolContext, tool


def _now() -> datetime:
    return datetime.now().astimezone()


@tool(risk=Risk.SAFE, category="basics")
def get_time() -> str:
    """Get the current local time."""
    now = _now()
    return f"It's {now.strftime('%-I:%M %p').lstrip('0')}."


@tool(risk=Risk.SAFE, category="basics")
def get_date() -> str:
    """Get today's date, weekday, week number and time zone."""
    now = _now()
    week = now.isocalendar().week
    return f"Today is {now.strftime('%A, %B %-d, %Y')}, week {week}, time zone {now.tzname()}."


_BINOPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_UNOPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCS = {
    name: getattr(math, name)
    for name in ("sqrt", "sin", "cos", "tan", "asin", "acos", "atan", "log", "log10", "log2", "exp",
                 "floor", "ceil", "factorial", "radians", "degrees", "hypot")
} | {"abs": abs, "round": round, "min": min, "max": max}
_CONSTS = {"pi": math.pi, "e": math.e, "tau": math.tau}


def safe_eval(expr: str) -> float | int:
    """Evaluate arithmetic without exec: numbers, + - * / // % **, math functions."""
    expr = expr.replace("^", "**").replace("×", "*").replace("÷", "/").replace(",", "")
    tree = ast.parse(expr, mode="eval")

    def ev(node: ast.AST) -> float | int:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 1000:
                raise ValueError("exponent too large")
            return _BINOPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNOPS:
            return _UNOPS[type(node.op)](ev(node.operand))
        if isinstance(node, ast.Name) and node.id in _CONSTS:
            return _CONSTS[node.id]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and not node.keywords:
            args = [ev(a) for a in node.args]
            if node.func.id == "factorial" and args and args[0] > 500:
                raise ValueError("factorial too large")
            return _FUNCS[node.func.id](*args)
        raise ValueError(f"unsupported expression: {ast.dump(node)[:60]}")

    return ev(tree)


def _fmt(value: float | int) -> str:
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            return str(int(value))
        return f"{value:.10g}"
    return str(value)


@tool(risk=Risk.SAFE, category="basics")
def calculate(expression: str) -> str:
    """Evaluate a math expression exactly. Use this instead of mental math.

    Args:
        expression: Python-style arithmetic, e.g. "17*23", "sqrt(2)/3", "15% of 80" as "0.15*80".
    """
    try:
        return f"{expression} = {_fmt(safe_eval(expression))}"
    except ZeroDivisionError:
        return "Division by zero."
    except (ValueError, SyntaxError, TypeError, OverflowError) as e:
        return f"Could not calculate {expression!r}: {e}"


@tool(risk=Risk.SAFE, category="basics")
async def wait(seconds: float) -> str:
    """Pause before the next step, e.g. to let an app finish loading.

    Args:
        seconds: 0.1 to 30.
    """
    seconds = max(0.1, min(float(seconds), 30.0))
    await asyncio.sleep(seconds)
    return f"Waited {seconds:g} seconds."


@tool(risk=Risk.SAFE, category="basics")
async def announce(ctx: ToolContext, text: str) -> str:
    """Say a short progress update out loud right now, during a long task.

    Args:
        text: One short sentence, e.g. "Downloading the installer now."
    """
    await ctx.say(text)
    return "Announced."
