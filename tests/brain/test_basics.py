import pytest

from incanta.tools.basics import calculate, get_date, get_time, safe_eval


def test_calculate():
    assert calculate("17*23") == "17*23 = 391"
    assert calculate("2^10").endswith("= 1024")
    assert calculate("sqrt(16) + pi").startswith("sqrt(16) + pi = 7.14159")
    assert "Division by zero" in calculate("1/0")


@pytest.mark.parametrize("expr", ["__import__('os').system('x')", "open('f')", "(1).__class__", "9**9**9", "a+1"])
def test_calculate_rejects_unsafe(expr):
    with pytest.raises((ValueError, SyntaxError)):
        safe_eval(expr)


def test_time_and_date():
    assert get_time().startswith("It's ")
    assert "Today is" in get_date()
