import pytest

from incanta.brain.router import INTERRUPT, match, normalise, words_to_int
from incanta.core.tools import ToolRegistry


@pytest.mark.parametrize(
    "text,num",
    [("50", 50), ("fifty", 50), ("fifty-five", 55), ("fifty five", 55), ("a hundred", 100),
     ("one hundred and ten", 110), ("third", 3), ("zero", 0), ("banana", None)],
)
def test_words_to_int(text, num):
    assert words_to_int(text) == num


@pytest.mark.parametrize(
    "text,tool,args",
    [
        ("volume to fifty", "set_volume", {"percent": 50}),
        ("Set the volume to 30%", "set_volume", {"percent": 30}),
        ("hey incanta, volume 70 percent please", "set_volume", {"percent": 70}),
        ("volume up", "change_volume", {"delta": 10}),
        ("turn the volume down by twenty", "change_volume", {"delta": -20}),
        ("louder", "change_volume", {"delta": 10}),
        ("mute", "mute", {"muted": True}),
        ("unmute the sound", "mute", {"muted": False}),
        ("pause", "media_control", {"action": "pause"}),
        ("pause the music", "media_control", {"action": "pause"}),
        ("play", "media_control", {"action": "play"}),
        ("resume", "media_control", {"action": "play"}),
        ("next song", "media_control", {"action": "next"}),
        ("skip this track", "media_control", {"action": "next"}),
        ("previous track", "media_control", {"action": "previous"}),
        ("go to workspace three", "switch_workspace", {"workspace": "3"}),
        ("workspace 2", "switch_workspace", {"workspace": "2"}),
        ("What time is it?", "get_time", {}),
        ("what's the time", "get_time", {}),
        ("open firefox", "open_app", {"name": "firefox"}),
        ("launch the terminal", "open_app", {"name": "terminal"}),
        ("take a screenshot", "take_screenshot", {}),
    ],
)
def test_positive(registry, text, tool, args):
    hit = match(text, registry)
    assert hit is not None, text
    assert hit.tool == tool
    assert hit.args == args


@pytest.mark.parametrize(
    "text",
    [
        "what time is it in Tokyo",
        "play despacito on spotify",
        "open the file I downloaded yesterday",
        "open a new tab",
        "open firefox and search for flights",
        "open my downloads folder",
        "set volume to 500",
        "volume to banana",
        "turn it up",
        "can you tell me why the volume is so low on my headphones",
        "next week remind me to call mom",
        "pause for a second and think about it",
        "lock the door",  # lock_screen is not registered in this registry anyway
        "",
    ],
)
def test_negative(registry, text):
    assert match(text, registry) is None


def test_only_registered_tools():
    empty = ToolRegistry()
    assert match("volume to fifty", empty) is None
    assert match("open firefox", empty) is None


@pytest.mark.parametrize("text", ["stop", "Cancel!", "never mind", "stop it"])
def test_interrupt(text):
    hit = match(text, ToolRegistry())
    assert hit is not None and hit.interrupt and hit.tool == INTERRUPT


def test_unmute_without_bool_param_falls_through():
    reg = ToolRegistry()
    from incanta.core.tools import tool

    @tool(registry=reg)
    def mute() -> str:
        """Toggle mute."""
        return "toggled"

    assert match("mute", reg).args == {}
    assert match("unmute", reg) is None


def test_normalise():
    assert normalise("Hey Incanta, could you please Pause the music?") == "pause the music"
