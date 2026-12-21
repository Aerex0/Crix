"""Package management across distros (+ Flatpak/Snap).

Read operations run directly; install/remove/update return the *command* to
run so the tool layer can confirm it and stream it as a background job.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import asdict, dataclass

from incanta.system import _util
from incanta.system._util import CommandError

NATIVE = [("pacman", "pacman"), ("apt", "apt-get"), ("dnf", "dnf"), ("zypper", "zypper"),
          ("xbps", "xbps-install"), ("apk", "apk"), ("emerge", "emerge"), ("nix", "nix-env")]
AUR_HELPERS = ("paru", "yay")

# Never removed by voice: removing these bricks the system.
CORE_PACKAGES = {
    "base", "linux", "linux-lts", "linux-zen", "linux-cachyos", "linux-firmware", "systemd", "glibc", "pacman",
    "sudo", "bash", "coreutils", "filesystem", "util-linux", "grub", "systemd-boot", "mkinitcpio", "dracut",
    "libc6", "apt", "dpkg", "dnf", "rpm", "zypper", "xbps", "apk-tools", "portage", "openssl", "pam",
    "shadow", "networkmanager", "network-manager", "dbus", "polkit", "mesa", "wayland", "xorg-server",
    "hyprland", "gnome-shell", "plasma-desktop", "sddm", "gdm", "lightdm", "python", "python3", "perl",
    "gcc-libs", "libgcc", "zlib", "ncurses", "readline", "e2fsprogs", "btrfs-progs", "cryptsetup", "lvm2",
}


@dataclass
class Package:
    name: str
    version: str = ""
    source: str = ""
    description: str = ""
    installed: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def native() -> str | None:
    for name, binary in NATIVE:
        if _util.which(binary):
            return name
    return None


def aur_helper() -> str | None:
    if native() != "pacman" or not _util.cfg("packages.allow_aur", True):
        return None
    pref = _util.cfg("packages.aur_helper", None)
    for h in ([pref] if pref else []) + list(AUR_HELPERS):
        if h and _util.which(h):
            return h
    return None


def managers() -> dict[str, bool]:
    return {"native": native(), "aur": aur_helper(), "flatpak": bool(_util.which("flatpak")),
            "snap": bool(_util.which("snap"))}


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_ARCH_HDR = re.compile(r"^(\S+)/(\S+)\s+(\S+)(.*)$")


def parse_pacman_search(out: str) -> list[Package]:
    pkgs: list[Package] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        if not line.startswith((" ", "\t")):
            m = _ARCH_HDR.match(line)
            if m:
                pkgs.append(Package(m.group(2), m.group(3), m.group(1), "", "[installed" in m.group(4).lower()))
        elif pkgs:
            pkgs[-1].description = (pkgs[-1].description + " " + line.strip()).strip()
    return pkgs


def parse_flatpak_search(out: str) -> list[Package]:
    pkgs = []
    for line in out.splitlines():
        cols = line.split("\t")
        if len(cols) >= 3 and "." in cols[0]:
            pkgs.append(Package(cols[0], cols[3] if len(cols) > 3 else "", "flatpak", f"{cols[1]}: {cols[2]}"))
    return pkgs


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

def search(query: str, limit: int = 8, include_flatpak: bool = True) -> list[Package]:
    nat = native()
    pkgs: list[Package] = []
    if nat == "pacman":
        helper = aur_helper()
        cmd = [helper, "-Ss", "--", query] if helper else ["pacman", "-Ss", "--", query]
        pkgs = parse_pacman_search(_util.run(cmd, timeout=25).out)
    elif nat == "apt":
        out = _util.run(["apt-cache", "search", "--names-only", query], timeout=20).out
        for line in out.splitlines():
            name, _, desc = line.partition(" - ")
            pkgs.append(Package(name.strip(), "", "apt", desc.strip()))
    elif nat == "dnf":
        out = _util.run(["dnf", "search", "-q", query], timeout=40).out
        for line in out.splitlines():
            m = re.match(r"^\s*(\S+?)(?:\.\w+)?\s+:\s+(.*)$", line)
            if m:
                pkgs.append(Package(m.group(1), "", "dnf", m.group(2)))
    elif nat == "zypper":
        out = _util.run(["zypper", "-q", "se", query], timeout=30).out
        for line in out.splitlines():
            cols = [c.strip() for c in line.split("|")]
            if len(cols) >= 4 and cols[1] and cols[1] != "Name" and not set(cols[1]) <= set("-+"):
                pkgs.append(Package(cols[1], "", "zypper", cols[2] if len(cols) > 2 else "", cols[0] == "i"))
    elif nat == "xbps":
        out = _util.run(["xbps-query", "-Rs", query], timeout=20).out
        for line in out.splitlines():
            m = re.match(r"^\[(.)\]\s+(\S+)-([^-\s]+_\d+)\s+(.*)$", line)
            if m:
                pkgs.append(Package(m.group(2), m.group(3), "xbps", m.group(4), m.group(1) == "*"))
    elif nat == "apk":
        out = _util.run(["apk", "search", "-v", query], timeout=20).out
        for line in out.splitlines():
            name, _, desc = line.partition(" - ")
            m = re.match(r"^(.+)-(\d[^-]*-r\d+)$", name.strip())
            pkgs.append(Package(m.group(1) if m else name.strip(), m.group(2) if m else "", "apk", desc))
    if include_flatpak and _util.which("flatpak"):
        out = _util.run(["flatpak", "search", "--columns=application,name,description,version", query], timeout=20).out
        pkgs += parse_flatpak_search(out)[:limit]
    q = query.lower()
    pkgs.sort(key=lambda p: (p.name.lower() != q, not p.name.lower().startswith(q), q not in p.name.lower(),
                             p.source == "aur", p.source == "flatpak"))
    return pkgs[:limit]


def is_installed(name: str) -> bool:
    nat = native()
    checks = {
        "pacman": ["pacman", "-Q", name], "apt": ["dpkg-query", "-W", "-f=${Status}", name],
        "dnf": ["rpm", "-q", name], "zypper": ["rpm", "-q", name], "xbps": ["xbps-query", name],
        "apk": ["apk", "info", "-e", name], "emerge": ["qlist", "-I", name], "nix": ["nix-env", "-q", name],
    }
    if nat in checks:
        p = _util.run(checks[nat])
        if p.ok and (nat != "apt" or "install ok installed" in p.out):
            return True
    if "." in name and _util.which("flatpak"):
        if name in _util.run(["flatpak", "list", "--columns=application"]).out.split():
            return True
    return False


def info(name: str) -> str:
    nat = native()
    if nat == "pacman":
        p = _util.run(["pacman", "-Qi", name])
        if not p.ok:
            helper = aur_helper()
            p = _util.run([helper or "pacman", "-Si", name], timeout=20)
        out = p.out
    elif nat == "apt":
        out = _util.run(["apt-cache", "show", name]).out.split("\n\n")[0]
    elif nat in {"dnf", "zypper"}:
        out = _util.run([nat, "info", name], timeout=30).out
    elif nat == "xbps":
        out = _util.run(["xbps-query", "-R", name]).out
    elif nat == "apk":
        out = _util.run(["apk", "info", "-a", name]).out
    else:
        out = ""
    if not out.strip() and _util.which("flatpak"):
        out = _util.run(["flatpak", "remote-info", "flathub", name], timeout=20).out
    if not out.strip():
        raise CommandError(f"I couldn't find a package called {name}.")
    keep = re.compile(r"^(Name|Version|Description|Summary|Repository|Installed Size|Download Size|URL|Homepage|"
                      r"Install Reason|Depends On|Package|Size|Section|Ref)\s*:", re.I)
    lines = [ln for ln in out.splitlines() if keep.match(ln.strip())]
    return "\n".join(lines[:12]) or out[:800]


def source_of(name: str) -> str:
    """Where `name` would be installed from: repo | aur | flatpak | <native>."""
    nat = native()
    if "." in name and name.count(".") >= 2 and _util.which("flatpak"):
        return "flatpak"
    if nat == "pacman":
        if _util.run(["pacman", "-Si", name]).ok:
            return "repo"
        helper = aur_helper()
        if helper and _util.run([helper, "-Si", "--aur", name], timeout=20).ok:
            return "aur"
        raise CommandError(f"There's no package called {name} in the repos" + (" or the AUR." if helper else "."))
    if nat is None:
        raise CommandError("I don't recognise this system's package manager.")
    return nat


# ---------------------------------------------------------------------------
# Commands (returned as shell strings, executed by the tool layer)
# ---------------------------------------------------------------------------

def install_command(names: list[str], source: str) -> str:
    q = " ".join(shlex.quote(n) for n in names)
    if source == "flatpak":
        return f"flatpak install -y --noninteractive flathub {q}"
    if source == "aur":
        return f"{aur_helper()} -S --needed --noconfirm --sudoflags -A {q}"
    return {
        "repo": f"sudo pacman -S --needed --noconfirm {q}", "pacman": f"sudo pacman -S --needed --noconfirm {q}",
        "apt": f"sudo apt-get install -y {q}", "dnf": f"sudo dnf install -y {q}",
        "zypper": f"sudo zypper --non-interactive install {q}", "xbps": f"sudo xbps-install -y {q}",
        "apk": f"sudo apk add {q}", "emerge": f"sudo emerge --ask=n {q}",
        "nix": " ; ".join(f"nix profile install nixpkgs#{shlex.quote(n)}" for n in names),
    }[source]


def remove_command(names: list[str]) -> str:
    bad = [n for n in names if n.lower() in CORE_PACKAGES | set(_util.cfg("packages.protected", []) or [])]
    if bad:
        raise CommandError(f"I won't remove {', '.join(bad)}: it's a core system package.")
    q = " ".join(shlex.quote(n) for n in names)
    if all("." in n and n.count(".") >= 2 for n in names) and _util.which("flatpak"):
        return f"flatpak uninstall -y --noninteractive {q}"
    nat = native()
    return {
        "pacman": f"sudo pacman -Rs --noconfirm {q}", "apt": f"sudo apt-get remove -y {q}",
        "dnf": f"sudo dnf remove -y {q}", "zypper": f"sudo zypper --non-interactive remove {q}",
        "xbps": f"sudo xbps-remove -y {q}", "apk": f"sudo apk del {q}",
        "emerge": f"sudo emerge --ask=n --depclean {q}", "nix": f"nix profile remove {q}",
    }.get(nat or "", "")


def pending_updates() -> dict[str, list[str]]:
    """Package names with updates available, by source. May hit the network."""
    nat = native()
    out: dict[str, list[str]] = {}
    if nat == "pacman":
        if _util.which("checkupdates"):
            p = _util.run(["checkupdates"], timeout=60)
            out["repo"] = [ln.split()[0] for ln in p.out.splitlines() if ln.strip()]
        helper = aur_helper()
        if helper:
            p = _util.run([helper, "-Qua"], timeout=60)
            out["aur"] = [ln.split()[0] for ln in p.out.splitlines() if ln.strip() and not ln.startswith(":")]
    elif nat == "apt":
        p = _util.run(["apt", "list", "--upgradable"], timeout=30)
        out["apt"] = [ln.split("/")[0] for ln in p.out.splitlines() if "/" in ln]
    elif nat == "dnf":
        p = _util.run(["dnf", "check-update", "-q"], timeout=90)
        out["dnf"] = [ln.split()[0] for ln in p.out.splitlines() if ln.strip() and len(ln.split()) >= 3]
    elif nat == "zypper":
        p = _util.run(["zypper", "-q", "lu"], timeout=60)
        out["zypper"] = [c.split("|")[2].strip() for c in p.out.splitlines() if c.count("|") >= 4 and c.startswith("v")]
    if _util.which("flatpak"):
        p = _util.run(["flatpak", "remote-ls", "--updates", "--columns=application"], timeout=40)
        out["flatpak"] = [ln.strip() for ln in p.out.splitlines() if ln.strip()]
    return out


def update_command() -> str:
    nat = native()
    parts = []
    helper = aur_helper()
    if nat == "pacman":
        parts.append(f"{helper} -Syu --noconfirm --sudoflags -A" if helper else "sudo pacman -Syu --noconfirm")
    elif nat:
        parts.append({"apt": "sudo apt-get update && sudo apt-get -y upgrade", "dnf": "sudo dnf upgrade -y",
                      "zypper": "sudo zypper --non-interactive update", "xbps": "sudo xbps-install -Suy",
                      "apk": "sudo apk upgrade", "emerge": "sudo emerge --ask=n -uDN @world",
                      "nix": "nix profile upgrade '.*'"}[nat])
    if _util.which("flatpak"):
        parts.append("flatpak update -y --noninteractive")
    if not parts:
        raise CommandError("I don't recognise this system's package manager.")
    return " && ".join(f"({p})" if "&&" in p else p for p in parts)
