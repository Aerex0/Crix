from types import SimpleNamespace

from incanta.brain.appscope import AppScope, find_scope, skips_fast_path


def win(app_id, title="", focused=False):
    return SimpleNamespace(app_id=app_id, title=title, focused=focused)


WINDOWS = [win("foot", "term", True), win("thunar", "Documents - Thunar"), win("firefox", "Mozilla Firefox")]


def test_named_app_is_found():
    s = find_scope("in Thunar, open documents, then open projects", WINDOWS)
    assert s == AppScope("thunar", "Documents - Thunar", "named")


def test_generic_file_manager_word():
    assert find_scope("in the file manager go up", WINDOWS).app_id == "thunar"


def test_name_resolved_through_desktop_entries():
    s = find_scope("on the browser go back", WINDOWS)
    assert s.app_id == "firefox"
    assert find_scope("in files open music", WINDOWS, lambda w: "thunar").app_id == "thunar"


def test_unopened_app_and_terminal_give_nothing():
    assert find_scope("in gimp open documents", WINDOWS) is None
    assert find_scope("in foot open documents", WINDOWS) is None


def test_launch_request_is_not_scoped():
    assert find_scope("launch thunar", WINDOWS) is None


def test_focused_app_in_app_action():
    wins = [win("foot"), win("thunar", "Home", True)]
    assert find_scope("go up", wins).why == "focused"
    assert find_scope("open projects", wins).app_id == "thunar"


def test_focused_terminal_or_chatty_request_not_scoped():
    assert find_scope("open projects", WINDOWS) is None
    assert find_scope("what time is it", [win("thunar", "", True)]) is None


def test_named_scope_skips_the_router():
    scope = find_scope("in thunar open documents", WINDOWS)
    assert skips_fast_path(scope, "in thunar open documents", lambda _: False)


def test_focused_file_manager_skips_unless_item_is_an_app():
    scope = AppScope("thunar", "", "focused")
    assert skips_fast_path(scope, "open documents", lambda _: False)
    assert not skips_fast_path(scope, "open firefox", lambda n: n == "firefox")
    assert not skips_fast_path(AppScope("code", "", "focused"), "open foo", lambda _: False)
    assert not skips_fast_path(None, "open documents", lambda _: False)
