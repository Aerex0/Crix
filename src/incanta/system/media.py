"""Media players over MPRIS via playerctl."""

from __future__ import annotations

from dataclasses import dataclass

from incanta.system import _util
from incanta.system._util import CommandError

ACTIONS = {"play": "play", "pause": "pause", "toggle": "play-pause", "play-pause": "play-pause",
           "next": "next", "skip": "next", "previous": "previous", "prev": "previous", "back": "previous",
           "stop": "stop"}


@dataclass
class Player:
    name: str
    status: str  # Playing | Paused | Stopped


def _pc() -> str:
    return _util.need("playerctl")


def list_players() -> list[Player]:
    _pc()
    p = _util.run(["playerctl", "-l"])
    if not p.ok:
        return []
    players = []
    for name in (ln.strip() for ln in p.out.splitlines()):
        if not name:
            continue
        st = _util.run(["playerctl", "-p", name, "status"])
        players.append(Player(name, st.out.strip() if st.ok else "Stopped"))
    return players


def active_player(prefer: str | None = None) -> Player:
    players = list_players()
    if not players:
        raise CommandError("Nothing is playing and no media player is open.")
    if prefer:
        hit = _util.best_match(prefer, players, key=lambda p: p.name.split(".")[0], cutoff=60)
        if hit is None:
            raise CommandError(f"No player called '{prefer}'. Open players: {', '.join(p.name for p in players)}.")
        return hit
    preferred = [str(x).lower() for x in (_util.cfg("media.preferred_players", []) or [])]

    def rank(p: Player) -> tuple[int, int]:
        st = {"Playing": 0, "Paused": 1}.get(p.status, 2)
        base = p.name.split(".")[0].lower()
        pref = preferred.index(base) if base in preferred else len(preferred)
        return st, pref

    return sorted(players, key=rank)[0]


def control(action: str, player: str | None = None) -> str:
    cmd = ACTIONS.get(action.lower().strip())
    if cmd is None:
        raise CommandError(f"Unknown media action '{action}'. Use play, pause, toggle, next, previous or stop.")
    p = active_player(player)
    _util.check(["playerctl", "-p", p.name, cmd])
    return p.name


def now_playing(player: str | None = None) -> dict[str, str]:
    p = active_player(player)
    fmt = "{{status}}\t{{artist}}\t{{title}}\t{{album}}\t{{duration(position)}}\t{{duration(mpris:length)}}"
    out = _util.check(["playerctl", "-p", p.name, "metadata", "--format", fmt]).rstrip("\n")
    parts = (out.split("\t") + [""] * 6)[:6]
    return dict(zip(["status", "artist", "title", "album", "position", "length"], parts), player=p.name.split(".")[0])


def seek(seconds: float, relative: bool = True, player: str | None = None) -> str:
    p = active_player(player)
    if relative:
        arg = f"{abs(seconds):g}{'+' if seconds >= 0 else '-'}"
    else:
        arg = f"{max(seconds, 0):g}"
    _util.check(["playerctl", "-p", p.name, "position", arg])
    return p.name


def shuffle(on: bool | None = None, player: str | None = None) -> str:
    p = active_player(player)
    _util.check(["playerctl", "-p", p.name, "shuffle", "Toggle" if on is None else ("On" if on else "Off")])
    st = _util.run(["playerctl", "-p", p.name, "shuffle"])
    return st.out.strip() or "unknown"


def loop(mode: str = "Playlist", player: str | None = None) -> str:
    p = active_player(player)
    mode = {"none": "None", "off": "None", "track": "Track", "one": "Track", "playlist": "Playlist",
            "all": "Playlist"}.get(mode.lower(), "Playlist")
    _util.check(["playerctl", "-p", p.name, "loop", mode])
    return mode
