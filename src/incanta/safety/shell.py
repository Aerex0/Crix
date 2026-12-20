"""Guarded shell: classify a command's risk, confirm, run, and track jobs.

``classify(command)`` parses the command like a shell would (quotes, ``;``,
``&&``, ``||``, pipes, ``$( )``, backticks, redirections, heredocs) and looks
*through* wrappers (``sudo``, ``env``, ``nohup``, ``timeout``, ``xargs``,
``bash -c``, ``eval``, ``find -exec`` ...) recursively, so ``bash -c "rm -rf ~"``
is rated exactly like ``rm -rf ~``. Unknown commands are MEDIUM, never SAFE.

``run(command, ctx)`` classifies, asks for permission at that risk, rewrites
plain ``rm`` of user files into "move to trash" (undoable), runs ``sudo`` via
``sudo -A`` (graphical askpass) or ``pkexec`` so no password is ever typed in
chat, captures output (head + tail), and turns commands that outlive the
timeout into background jobs that announce when they finish.
"""

from __future__ import annotations

import asyncio
import glob as _glob
import logging
import os
import re
import shlex
import signal
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from incanta.core.tools import PermissionDenied, Risk

log = logging.getLogger("incanta.safety.shell")

SAFE, LOW, MEDIUM, HIGH = Risk.SAFE, Risk.LOW, Risk.MEDIUM, Risk.HIGH


@dataclass
class Assessment:
    risk: Risk = SAFE
    reasons: list[str] = field(default_factory=list)
    needs_sudo: bool = False
    destructive_paths: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)

    def add(self, risk: Risk, reason: str | None = None) -> None:
        if risk > self.risk:
            self.risk = Risk(risk)
        if reason and reason not in self.reasons:
            self.reasons.append(reason)

    def merge(self, other: "Assessment") -> None:
        self.add(other.risk)
        for r in other.reasons:
            self.add(SAFE, r)
        self.needs_sudo |= other.needs_sudo
        for p in other.destructive_paths:
            if p not in self.destructive_paths:
                self.destructive_paths.append(p)
        self.commands += [c for c in other.commands if c not in self.commands]

    @property
    def summary(self) -> str:
        return f"{self.risk.name}: " + ("; ".join(self.reasons) or "read-only")


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------

SAFE_CMDS = set("""
ls ll la l dir vdir exa eza lsd tree cat bat batcat tac nl less more most head tail
grep egrep fgrep rg ag ack wc uniq cut paste column tr fold fmt comm diff cmp colordiff
jq yq xxd hexdump od strings file stat realpath readlink basename dirname pwd echo printf
true false test [ [[ which whereis type whoami id groups users who w last lastlog uname arch
nproc lscpu lsblk lsusb lspci lsmod lshw lsof lsns findmnt df du free uptime vmstat iostat
mpstat sar top htop btop atop glances ps pgrep pstree pidof date cal ncal printenv locale
man info tldr help apropos whatis sensors nvidia-smi upower acpi inxi neofetch fastfetch
screenfetch ping dig nslookup host whois traceroute tracepath mtr ss netstat locate plocate
mlocate md5sum sha1sum sha224sum sha256sum sha384sum sha512sum b2sum cksum base64 sleep tty seq
expr bc factor numfmt getent clear reset tput cd pushd popd dirs exit logout alias read wait
jobs fg bg hash getconf lsattr blkid dmidecode vainfo glxinfo vulkaninfo checkupdates pactree
expac ldd nm objdump readelf zcat xzcat bzcat zstdcat zless lsinitcpio xdg-user-dir xdg-mime
powerprofilesctl-get loginctl-list iwconfig yes cowsay figlet lolcat fortune sha1sum nvtop
""".split())

# Always HIGH: data destruction, disks, boot, kernel, accounts.
HIGH_CMDS = {
    "shred": "securely erases files", "wipefs": "erases filesystem signatures",
    "dd": "raw copy that can overwrite disks", "fdisk": "edits disk partitions",
    "sfdisk": "edits disk partitions", "cfdisk": "edits disk partitions",
    "gdisk": "edits disk partitions", "sgdisk": "edits disk partitions",
    "cgdisk": "edits disk partitions", "parted": "edits disk partitions",
    "gparted": "edits disk partitions", "mkswap": "formats a swap area",
    "blkdiscard": "discards every block on a device", "hdparm": "low-level disk settings",
    "cryptsetup": "manages disk encryption", "mdadm": "manages RAID arrays",
    "pvremove": "removes LVM volumes", "vgremove": "removes LVM volumes",
    "lvremove": "removes LVM volumes", "lvreduce": "shrinks an LVM volume",
    "resize2fs": "resizes a filesystem", "fsck": "repairs a filesystem",
    "e2fsck": "repairs a filesystem", "debugfs": "edits a filesystem directly",
    "flashrom": "rewrites firmware", "truncate": "truncates files (data loss)",
    "unlink": "deletes a file", "srm": "securely deletes files", "wipe": "wipes files",
    "grub-install": "modifies the bootloader", "grub-mkconfig": "rewrites boot config",
    "update-grub": "rewrites boot config", "mkinitcpio": "rebuilds the initramfs",
    "dracut": "rebuilds the initramfs", "insmod": "loads a kernel module",
    "rmmod": "unloads a kernel module", "useradd": "changes user accounts",
    "userdel": "deletes a user account", "usermod": "changes user accounts",
    "groupadd": "changes groups", "groupdel": "deletes a group", "gpasswd": "changes groups",
    "passwd": "changes a password", "chpasswd": "changes passwords", "visudo": "edits sudo rules",
    "shutdown": "shuts down the computer", "poweroff": "powers off the computer",
    "reboot": "reboots the computer", "halt": "halts the computer", "kexec": "boots a new kernel",
    "killall5": "kills every process", "xkill": "force-kills a window's program",
    "trash-empty": "permanently empties the trash", "trash-rm": "permanently deletes from the trash",
    "zpool": "manages ZFS pools", "swapoff": "disables swap", "init": "changes the runlevel",
    "telinit": "changes the runlevel", "mkfs": "formats a filesystem",
}
MEDIUM_CMDS = {
    "cp": "copies files", "install": "installs files", "rename": "renames files",
    "rmdir": "removes empty directories", "ln": "creates links", "split": "writes files",
    "chattr": "changes file attributes", "umount": "unmounts a filesystem",
    "swapon": "enables swap", "at": "schedules a command", "batch": "schedules a command",
    "scp": "copies files over the network", "sftp": "transfers files", "make": "runs a build",
    "cmake": "runs a build", "ninja": "runs a build", "gcc": "compiles code", "cc": "compiles code",
    "clang": "compiles code", "go": "runs Go tooling", "rustc": "compiles code",
    "ifconfig": "network configuration", "iwctl": "changes wireless settings",
    "wg-quick": "changes a VPN", "nmap": "scans the network", "xset": "changes X settings",
    "chsh": "changes your login shell", "history": "edits shell history", "nc": "opens network sockets",
    "ncat": "opens network sockets", "socat": "opens network sockets", "screen": "starts a session",
    "tmux": "starts a session", "vim": "opens an editor", "nvim": "opens an editor",
    "nano": "opens an editor", "emacs": "opens an editor", "code": "opens an editor",
}
LOW_CMDS = {
    "xdg-open": "opens a file or URL", "notify-send": "shows a notification",
    "mkdir": "creates a directory", "touch": "creates or touches a file",
    "brightnessctl": "changes brightness", "light": "changes brightness",
    "pamixer": "changes volume", "amixer": "changes volume", "wl-copy": "sets the clipboard",
    "xclip": "uses the clipboard", "xsel": "uses the clipboard", "wl-paste": "reads the clipboard",
    "spd-say": "speaks text", "paplay": "plays a sound", "aplay": "plays a sound", "mpv": "plays media",
    "vlc": "plays media", "firefox": "opens the browser", "chromium": "opens the browser",
    "brave": "opens the browser", "google-chrome-stable": "opens the browser",
}

SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "ash", "tcsh", "csh", "busybox", "elvish", "nu", "xonsh"}
INTERP_RE = re.compile(r"^(python[\d.]*|pypy[\d.]*|perl[\d.]*|ruby[\d.]*|node|nodejs|deno|bun|php[\d.]*|lua[\d.]*|luajit|tclsh|Rscript|julia|osascript|pwsh|powershell|guile|racket|sbcl|ghc|runghc)$")
NET_FETCH = {"curl", "wget", "fetch", "aria2c", "http", "https", "xh", "nc", "ncat", "socat", "lynx", "w3m"}
DANGER_CODE = re.compile(
    r"rmtree|os\.(remove|unlink|rmdir|removedirs|system|exec|popen|kill|chmod|chown)|"
    r"subprocess|popen|\bunlink|rm_rf|rm\s+-|\brm\b\s+\S|mkfs|/dev/(sd|nvme|mmcblk|vd|hd)|"
    r"File\.delete|FileUtils\.rm|fs\.(rm|unlink|rmdir)|rimraf|child_process|"
    r"\bsystem\s*\(|\bexec\s*\(|\beval\s*\(|shutil\.move|truncate|"
    r"open\([^)]*,\s*['\"][wa]|Path\([^)]*\)\.(unlink|rmdir|write)|send2trash|shutdown|reboot",
    re.I,
)
IMPORTANT_PROCS = re.compile(
    r"^(systemd.*|init|x?org|xwayland|hyprland|kwin.*|gnome-shell|plasmashell|sway|mutter|"
    r"pipewire.*|wireplumber|pulseaudio|dbus.*|sddm|gdm.*|lightdm|ly|sshd|networkmanager|"
    r"wpa_supplicant|iwd|polkit.*|login|agetty|bash|zsh|fish|sh|python.*|incanta|uv|"
    r"niri|river|labwc|weston|cosmic.*|xfwm4|openbox|i3|bspwm|qtile|awesome|quickshell|qs)$",
    re.I,
)
CRITICAL_UNITS = re.compile(
    r"^(display-manager|sddm|gdm|lightdm|ly|systemd-.*|dbus.*|polkit|networkmanager|"
    r"network|iwd|wpa_supplicant|sshd|ssh|getty@.*|user@.*|pipewire.*|wireplumber)(\.service|\.socket)?$",
    re.I,
)
SYSTEM_DIRS = ("/etc", "/boot", "/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/opt",
               "/var", "/sys", "/proc", "/dev", "/root", "/srv", "/efi", "/run", "/snap", "/nix")
SAFE_DEVS = re.compile(r"^/dev/(null|zero|stdout|stderr|stdin|tty\w*|fd/\d+|pts/\d+|full|random|urandom)$")
SUB = "\x00S"  # placeholder for command substitutions (never produced by real input)


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def _home() -> str:
    return str(Path.home())


def _expand(p: str, cwd: str | None = None) -> str:
    home = _home()
    if p == "~" or p.startswith("~/"):
        p = home + p[1:]
    p = p.replace("${HOME}", home).replace("$HOME", home)
    if cwd and not p.startswith("/") and SUB not in p:
        p = os.path.join(cwd, p)
    return os.path.normpath(p) if p.startswith("/") else p


def is_system_path(p: str) -> bool:
    p = os.path.normpath(p) if p.startswith("/") else p
    return any(p == d or p.startswith(d + "/") for d in SYSTEM_DIRS)


def is_critical_path(p: str) -> bool:
    """Deleting/chmodding this would wreck the system or the user's home."""
    if not p.startswith("/"):
        return p in {".", "..", "*", ".*", "./*", "../*"}
    home = _home()
    stripped = p.rstrip("/*") or "/"
    if stripped in {"/", "/home", home, os.path.dirname(home)}:
        return True
    if any(stripped == d for d in SYSTEM_DIRS):
        return True
    return is_system_path(p) and p.count("/") <= 2


def _is_device(p: str) -> bool:
    return p.startswith("/dev/") and not SAFE_DEVS.match(p)


# ---------------------------------------------------------------------------
# Lexing
# ---------------------------------------------------------------------------

_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][\w]*)\1")


def _strip_heredocs(cmd: str) -> tuple[str, list[str]]:
    bodies: list[str] = []
    if "<<" not in cmd:
        return cmd, bodies
    lines = cmd.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        delims = [m.group(2) for m in _HEREDOC.finditer(line) if "<<<" not in line[m.start():m.start() + 3]]
        i += 1
        for d in delims:
            body: list[str] = []
            while i < len(lines) and lines[i].strip() != d:
                body.append(lines[i])
                i += 1
            i += 1
            bodies.append("\n".join(body))
    return "\n".join(out), bodies


def _extract_subs(cmd: str) -> tuple[str, list[str]]:
    """Replace $(...), `...`, <(...), >(...) with placeholders; return inner commands."""
    subs: list[str] = []
    out: list[str] = []
    i, n = 0, len(cmd)
    in_single = in_double = False
    while i < n:
        c = cmd[i]
        if c == "\\" and not in_single and i + 1 < n:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if c == "'" and not in_double:
            in_single = not in_single
            out.append(c)
            i += 1
            continue
        if c == '"' and not in_single:
            in_double = not in_double
            out.append(c)
            i += 1
            continue
        if not in_single and cmd.startswith("$((", i):
            depth, j = 0, i + 1
            while j < n:
                if cmd[j] == "(":
                    depth += 1
                elif cmd[j] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            out.append("0")
            i = j + 1
            continue
        opener = cmd[i:i + 2]
        if not in_single and (opener == "$(" or (opener in ("<(", ">(") and not in_double)):
            depth, j = 1, i + 2
            q: str | None = None
            while j < n and depth:
                ch = cmd[j]
                if q:
                    if ch == q:
                        q = None
                elif ch in "'\"":
                    q = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                j += 1
            subs.append(cmd[i + 2:j - 1])
            out.append(SUB + str(len(subs) - 1) + SUB)
            i = j
            continue
        if c == "`" and not in_single:
            j = cmd.find("`", i + 1)
            j = n if j < 0 else j
            subs.append(cmd[i + 1:j])
            out.append(SUB + str(len(subs) - 1) + SUB)
            i = j + 1
            continue
        out.append(c)
        i += 1
    return "".join(out), subs


def _tokens(cmd: str) -> list[str]:
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()<>")
    lex.whitespace_split = True
    lex.commenters = ""  # a '#' word at command position is skipped in _cmd (newlines are ';')
    return list(lex)


def _is_op(t: str) -> bool:
    return bool(t) and all(ch in ";&|()" for ch in t)


def _is_redir(t: str) -> bool:
    return bool(t) and all(ch in "<>&|" for ch in t) and ("<" in t or ">" in t)


# ---------------------------------------------------------------------------
# Analyzer
# ---------------------------------------------------------------------------

class _Analyzer:
    def __init__(self, cwd: str | None, depth: int) -> None:
        self.a = Assessment()
        self.cwd = cwd
        self.depth = depth

    # -- entry ---------------------------------------------------------
    def analyze(self, command: str) -> Assessment:
        a = self.a
        if self.depth > 8:
            a.add(HIGH, "command is nested too deeply to verify")
            return a
        if re.search(r"(\w+|:)\s*\(\)\s*\{[^}]*\1\s*\|\s*\1[^}]*&", command):
            a.add(HIGH, "fork bomb")
        command, bodies = _strip_heredocs(command)
        self.heredocs = bodies
        command, subs = _extract_subs(command)
        for inner in subs:
            sub_a = classify(inner, cwd=self.cwd, _depth=self.depth + 1)
            if sub_a.risk >= LOW:
                sub_a.reasons = [f"inside $(…): {r}" for r in sub_a.reasons]
            a.merge(sub_a)
        self.subs = subs
        try:
            toks = _tokens(command.replace("\n", " ; "))
        except ValueError:
            a.add(MEDIUM, "could not parse the command (unbalanced quotes)")
            toks = command.replace("\n", " ; ").split()
        self._run_segments(toks)
        return a

    def _run_segments(self, toks: list[str]) -> None:
        words: list[str] = []
        redirs: list[tuple[str, str]] = []
        piped = False
        pipe_tags: set[str] = set()
        i = 0
        while i <= len(toks):
            t = toks[i] if i < len(toks) else ";"
            if _is_op(t):
                tags = self._segment(words, redirs, piped, pipe_tags)
                if t == "|" or t == "|&":
                    pipe_tags |= tags
                    piped = True
                else:
                    pipe_tags = set()
                    piped = False
                words, redirs = [], []
            elif _is_redir(t):
                target = toks[i + 1] if i + 1 < len(toks) else ""
                if words and words[-1].isdigit() and len(words[-1]) == 1:
                    words.pop()
                redirs.append((t, target))
                i += 1
            else:
                words.append(t)
            i += 1

    def _segment(self, words: list[str], redirs: list[tuple[str, str]], piped: bool,
                 pipe_tags: set[str]) -> set[str]:
        for op, target in redirs:
            if ">" in op and not (op.endswith("&") and (target.isdigit() or target == "-")):
                self._write_target(target, "redirects output to")
        if not words:
            return set()
        tags = self._cmd(words, heredoc=any(op.startswith("<<") and op != "<<<" for op, _ in redirs))
        if piped and "stdin_exec" in tags:
            if pipe_tags & {"net"}:
                self.a.add(HIGH, "pipes downloaded content straight into an interpreter")
            else:
                self.a.add(HIGH, "executes piped text as code")
        return tags

    def _write_target(self, target: str, verb: str) -> None:
        p = _expand(target, self.cwd)
        if SAFE_DEVS.match(p):
            return
        if SUB in p:
            self.a.add(HIGH, f"{verb} a computed path")
        elif _is_device(p):
            self.a.add(HIGH, f"{verb} the device {p}")
            self._dpath(p)
        elif is_system_path(p):
            self.a.add(HIGH, f"{verb} system file {p}")
            self._dpath(p)
        else:
            self.a.add(MEDIUM, f"{verb} {target}")

    def _dpath(self, p: str) -> None:
        if p not in self.a.destructive_paths:
            self.a.destructive_paths.append(p)

    def _sub(self, s: str) -> Assessment:
        return classify(s, cwd=self.cwd, _depth=self.depth + 1)

    def _code_string(self, code: str, what: str) -> None:
        if SUB in code:
            idx = [int(m) for m in re.findall(SUB + r"(\d+)" + SUB, code)]
            inner = " ".join(self.subs[k] for k in idx if k < len(self.subs))
            netty = any(w in inner for w in NET_FETCH)
            self.a.add(HIGH, f"{what} runs code generated at runtime" + (" from the network" if netty else ""))
            code = re.sub(SUB + r"\d+" + SUB, "X", code)
        self.a.merge(self._sub(code))

    # -- simple command ------------------------------------------------
    def _cmd(self, argv: list[str], heredoc: bool = False, unknown_args: bool = False) -> set[str]:
        a = self.a
        argv = list(argv)
        while argv and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", argv[0]):
            var = argv.pop(0).split("=", 1)[0]
            if var in {"LD_PRELOAD", "LD_LIBRARY_PATH", "PATH", "PROMPT_COMMAND", "BASH_ENV", "ENV", "IFS"}:
                a.add(MEDIUM, f"overrides {var}")
        if not argv:
            return set()
        name = argv[0]
        if name.startswith("#"):
            return set()  # comment (runs to the next separator / newline)
        if SUB in name or "$" in name or (name not in {"{", "}", "[", "[[", "!"} and re.search(r"[{}*?\[]", name)):
            a.add(HIGH, "the command name is computed at runtime")
            return set()
        base = os.path.basename(name.lstrip("\\")) or name
        args = argv[1:]
        if base not in a.commands:
            a.commands.append(base)

        # keywords / grouping
        if base in {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "time", "coproc", "exec"}:
            if base == "exec":
                while args and args[0].startswith("-"):
                    args = args[2:] if args[0] == "-a" else args[1:]
            return self._cmd(args, heredoc) if args else set()
        if base in {"for", "case", "select", "function", "fi", "done", "esac", "in", "local", "declare",
                    "typeset", "export", "readonly", "set", "unset", "shopt", "trap", "return", "break",
                    "continue", "let", "umask", "ulimit", ":", "source_safe"}:
            if base == "trap" and args:
                self._code_string(args[0], "trap")
            return set()

        hname = {".": "source"}.get(base, base)
        handler = getattr(self, "_h_" + hname.replace("-", "_"), None) if re.fullmatch(r"[\w-]+", hname) else None
        if handler is not None:
            return handler(base, args, heredoc=heredoc, unknown_args=unknown_args) or set()
        if base.startswith("mkfs") or base.startswith("mke2fs"):
            a.add(HIGH, "formats a filesystem")
            self._dpaths_from(args)
            return set()
        if base in SHELLS:
            return self._shell(base, args, heredoc)
        if INTERP_RE.match(base):
            return self._interp(base, args, heredoc)
        if base in NET_FETCH:
            return self._net(base, args)
        if base in HIGH_CMDS:
            a.add(HIGH, f"{base}: {HIGH_CMDS[base]}")
            self._dpaths_from(args)
            return set()
        if base in MEDIUM_CMDS:
            a.add(MEDIUM, f"{base}: {MEDIUM_CMDS[base]}")
            return set()
        if base in LOW_CMDS:
            risk = LOW
            if base in {"mkdir", "touch"}:
                for t in self._operands(args):
                    p = _expand(t, self.cwd)
                    if is_system_path(p):
                        risk = HIGH
                        self._dpath(p)
            a.add(risk, f"{base}: {LOW_CMDS[base]}")
            return set()
        if base in SAFE_CMDS:
            return set()
        if "/" in name:
            a.add(MEDIUM, f"runs the program {name}")
        else:
            a.add(MEDIUM, f"unknown command `{base}`")
        return set()

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _operands(args: list[str]) -> list[str]:
        out, end = [], False
        for x in args:
            if not end and x == "--":
                end = True
            elif end or not x.startswith("-") or x == "-":
                out.append(x)
        return out

    def _dpaths_from(self, args: list[str]) -> None:
        for x in args:
            if x.startswith("of="):
                x = x[3:]
            if x.startswith("/") or x.startswith("~"):
                self._dpath(_expand(x, self.cwd))

    @staticmethod
    def _flags(args: list[str]) -> set[str]:
        """Short flags exploded ('-rf' -> r, f) plus long flags as-is."""
        out: set[str] = set()
        for x in args:
            if x == "--":
                break
            if x.startswith("--"):
                out.add(x.split("=", 1)[0])
            elif x.startswith("-") and len(x) > 1:
                out.update(x[1:])
        return out

    # -- wrappers --------------------------------------------------------
    def _unwrap(self, args: list[str], with_arg: set[str], heredoc: bool, positional: int = 0,
                stop_at_assign: bool = False) -> set[str]:
        i = 0
        while i < len(args):
            x = args[i]
            if x == "--":
                i += 1
                break
            if stop_at_assign and re.match(r"^[A-Za-z_]\w*=", x):
                i += 1
                continue
            if x.startswith("-") and len(x) > 1:
                key = x.split("=", 1)[0]
                i += 2 if (key in with_arg and "=" not in x) else 1
                continue
            break
        rest = args[i:]
        rest = rest[positional:] if len(rest) > positional else []
        return self._cmd(rest, heredoc) if rest else set()

    def _h_sudo(self, base: str, args: list[str], heredoc: bool = False, **_: Any) -> set[str]:
        a = self.a
        a.needs_sudo = True
        a.add(HIGH, f"runs as root ({base})")
        with_arg = {"-u", "-g", "-h", "-p", "-C", "-T", "-U", "-r", "-t", "-D", "--user", "--group",
                    "--host", "--prompt", "--close-from", "--other-user", "--role", "--type", "--chdir"}
        if base == "doas":
            with_arg = {"-u", "-C"}
        elif base == "pkexec":
            with_arg = {"--user"}
        elif base == "run0":
            with_arg = {"-u", "--user", "-g", "--group", "-D", "--chdir", "--setenv", "--unit", "--property"}
        i = 0
        shell = False
        while i < len(args) and args[i].startswith("-"):
            if args[i] == "--":
                i += 1
                break
            if args[i] in {"-i", "-s", "--login", "--shell"}:
                shell = True
            i += 2 if args[i].split("=", 1)[0] in with_arg and "=" not in args[i] else 1
        rest = args[i:]
        if not rest:
            if shell or base in {"run0", "pkexec"}:
                a.add(HIGH, "opens a root shell")
            return set()
        return self._cmd(rest, heredoc)

    _h_doas = _h_pkexec = _h_run0 = _h_sudo

    def _h_su(self, base: str, args: list[str], **_: Any) -> set[str]:
        self.a.needs_sudo = True
        self.a.add(HIGH, "runs as root (su)")
        for i, x in enumerate(args):
            if x in {"-c", "--command"} and i + 1 < len(args):
                self._code_string(args[i + 1], "su -c")
                return set()
        self.a.add(HIGH, "opens a root shell")
        return set()

    def _h_env(self, base: str, args: list[str], heredoc: bool = False, **_: Any) -> set[str]:
        i = 0
        while i < len(args):
            x = args[i]
            if x in {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}:
                if x in {"-S", "--split-string"} and i + 1 < len(args):
                    self._code_string(args[i + 1], "env -S")
                    return set()
                i += 2
            elif x.startswith("-") and x != "-":
                i += 1
            elif re.match(r"^[A-Za-z_]\w*=", x):
                var = x.split("=", 1)[0]
                if var in {"LD_PRELOAD", "PATH", "BASH_ENV"}:
                    self.a.add(MEDIUM, f"overrides {var}")
                i += 1
            else:
                break
        return self._cmd(args[i:], heredoc) if args[i:] else set()

    def _h_nohup(self, base: str, args: list[str], heredoc: bool = False, **_: Any) -> set[str]:
        return self._unwrap(args, set(), heredoc)

    _h_setsid = _h_builtin = _h_unbuffer = _h_nohup

    def _h_command(self, base: str, args: list[str], heredoc: bool = False, **_: Any) -> set[str]:
        if args and args[0] in {"-v", "-V"}:
            return set()
        return self._unwrap(args, set(), heredoc)

    def _h_nice(self, base: str, args: list[str], heredoc: bool = False, **_: Any) -> set[str]:
        return self._unwrap(args, {"-n", "--adjustment"}, heredoc)

    def _h_ionice(self, base: str, args: list[str], heredoc: bool = False, **_: Any) -> set[str]:
        return self._unwrap(args, {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata"}, heredoc)

    def _h_stdbuf(self, base: str, args: list[str], heredoc: bool = False, **_: Any) -> set[str]:
        return self._unwrap(args, {"-i", "-o", "-e"}, heredoc)

    def _h_timeout(self, base: str, args: list[str], heredoc: bool = False, **_: Any) -> set[str]:
        return self._unwrap(args, {"-s", "--signal", "-k", "--kill-after"}, heredoc, positional=1)

    def _h_taskset(self, base: str, args: list[str], heredoc: bool = False, **_: Any) -> set[str]:
        return self._unwrap(args, set(), heredoc, positional=1)

    def _h_chrt(self, base: str, args: list[str], heredoc: bool = False, **_: Any) -> set[str]:
        return self._unwrap(args, set(), heredoc, positional=1)

    def _h_flock(self, base: str, args: list[str], heredoc: bool = False, **_: Any) -> set[str]:
        for i, x in enumerate(args):
            if x in {"-c", "--command"} and i + 1 < len(args):
                self._code_string(args[i + 1], "flock -c")
                return set()
        return self._unwrap(args, {"-w", "--timeout", "-E"}, heredoc, positional=1)

    def _h_watch(self, base: str, args: list[str], **_: Any) -> set[str]:
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in {"-n", "--interval"} else 1
        if args[i:]:
            self._code_string(" ".join(args[i:]), "watch")
        return set()

    def _h_xargs(self, base: str, args: list[str], heredoc: bool = False, **_: Any) -> set[str]:
        with_arg = {"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a", "-i", "-e"}
        i = 0
        while i < len(args) and args[i].startswith("-") and args[i] != "--":
            x = args[i]
            i += 2 if (x in with_arg and len(x) == 2) else 1
        if i < len(args) and args[i] == "--":
            i += 1
        rest = args[i:] or ["echo"]
        return self._cmd(rest, heredoc, unknown_args=True)

    def _h_eval(self, base: str, args: list[str], **_: Any) -> set[str]:
        if args:
            self._code_string(" ".join(args), "eval")
        return set()

    def _h_source(self, base: str, args: list[str], **_: Any) -> set[str]:
        if args and SUB in args[0]:
            self._code_string(args[0], "source")
        else:
            self.a.add(MEDIUM, "runs a script in the current shell")
        return set()


    def _shell(self, base: str, args: list[str], heredoc: bool) -> set[str]:
        a = self.a
        if args and args[0] in {"--version", "--help", "-version"}:
            return set()
        i = 0
        while i < len(args):
            x = args[i]
            if x == "--":
                i += 1
                break
            if x.startswith("-") and not x.startswith("--") and "c" in x[1:]:
                if i + 1 < len(args):
                    self._code_string(args[i + 1], f"{base} -c")
                else:
                    a.add(MEDIUM, f"{base} -c with no command")
                return set()
            if x in {"--command", "-C"} and base == "fish" and i + 1 < len(args):
                self._code_string(args[i + 1], f"{base} -c")
                return set()
            if x in {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}:
                i += 2
                continue
            if x.startswith("-") or x.startswith("+"):
                i += 1
                continue
            break
        rest = args[i:]
        if base == "busybox" and rest:
            return self._cmd(rest, heredoc)
        if rest:
            if SUB in rest[0]:
                self._code_string(rest[0], base)
            else:
                a.add(MEDIUM, f"runs the shell script {rest[0]}")
            return set()
        if heredoc:
            for body in self.heredocs:
                a.merge(self._sub(body))
            a.add(MEDIUM, f"runs a {base} script from a heredoc")
            return set()
        a.add(MEDIUM, f"starts a {base} shell")
        return {"stdin_exec"}

    def _interp(self, base: str, args: list[str], heredoc: bool) -> set[str]:
        a = self.a
        if args and args[0] in {"--version", "-V", "-v", "--help", "-h"} and len(args) == 1:
            return set()
        lang = re.sub(r"[\d.]+$", "", base)
        code_flags = {"-c", "-e", "-E", "--eval", "-r", "--execute", "-p", "--print"}
        for i, x in enumerate(args):
            if x in code_flags or (x.startswith("-") and not x.startswith("--") and x[-1] in "ce" and len(x) <= 4
                                   and lang in {"perl", "ruby", "python"}):
                code = args[i + 1] if i + 1 < len(args) else ""
                if SUB in code:
                    self._code_string(code, base)
                elif DANGER_CODE.search(code):
                    a.add(HIGH, f"inline {lang} code that deletes files or runs commands")
                else:
                    a.add(MEDIUM, f"runs inline {lang} code")
                return set()
            if x == "-m" and i + 1 < len(args):
                mod = args[i + 1]
                if mod in {"json.tool", "this", "platform", "site", "calendar", "pydoc"}:
                    return set()
                if mod == "pip":
                    return self._h_pip("pip", args[i + 2:])
                a.add(MEDIUM, f"runs the {lang} module {mod}")
                return set()
            if not x.startswith("-"):
                if SUB in x:
                    self._code_string(x, base)
                else:
                    a.add(MEDIUM, f"runs the {lang} script {x}")
                return set()
        if heredoc:
            body = "\n".join(self.heredocs)
            a.add(HIGH if DANGER_CODE.search(body) else MEDIUM, f"runs {lang} code from a heredoc")
            return set()
        a.add(MEDIUM, f"starts {lang}")
        return {"stdin_exec"}

    # -- deletion / file ops -------------------------------------------
    def _h_rm(self, base: str, args: list[str], unknown_args: bool = False, **_: Any) -> set[str]:
        a = self.a
        flags = self._flags(args)
        recursive = bool(flags & {"r", "R", "--recursive"})
        a.add(HIGH, "deletes files" + (" recursively" if recursive else "") + " (rm)")
        if "--no-preserve-root" in flags:
            a.add(HIGH, "disables rm's protection for /")
        targets = self._operands(args)
        if unknown_args:
            a.add(HIGH, "deletes files named by its input")
            self._dpath("<files from input>")
        for t in targets:
            p = _expand(t, self.cwd)
            self._dpath(p)
            if SUB in p:
                a.add(HIGH, "deletes a computed path")
            elif is_critical_path(p) or (p.startswith("/") and recursive and p.count("/") <= 1):
                a.add(HIGH, f"deletes a critical directory ({p})")
            elif not p.startswith("/") and ("*" in p) and self.cwd is None:
                a.add(HIGH, "wildcard deletion in the current directory")
            elif is_system_path(p):
                a.add(HIGH, f"deletes system files ({p})")
        return set()

    def _h_cd(self, base: str, args: list[str], **_: Any) -> set[str]:
        ops = self._operands(args)
        target = ops[0] if ops else "~"
        p = _expand(target, self.cwd)
        self.cwd = p if p.startswith("/") else None
        return set()

    _h_pushd = _h_cd

    def _h_find(self, base: str, args: list[str], **_: Any) -> set[str]:
        a = self.a
        for i, x in enumerate(args):
            if x == "-delete":
                a.add(HIGH, "find -delete removes every match")
                roots = [r for r in args[:i] if not r.startswith("-")][:1] or ["."]
                for r in roots:
                    p = _expand(r, self.cwd)
                    self._dpath(p)
                    if is_critical_path(p) or p == "/":
                        a.add(HIGH, f"deletes across a critical directory ({p})")
            elif x in {"-exec", "-execdir", "-ok", "-okdir"}:
                sub: list[str] = []
                for y in args[i + 1:]:
                    if y in {";", "+"}:
                        break
                    sub.append(y)
                if sub:
                    self._cmd(sub, unknown_args=True)
            elif x in {"-fprint", "-fprint0", "-fprintf", "-fls"}:
                a.add(MEDIUM, "find writes to a file")
        return set()

    def _h_fd(self, base: str, args: list[str], **_: Any) -> set[str]:
        for i, x in enumerate(args):
            if x in {"-x", "--exec", "-X", "--exec-batch"}:
                if args[i + 1:]:
                    self._cmd([y for y in args[i + 1:] if y != ";"], unknown_args=True)
                break
        return set()

    _h_fdfind = _h_fd

    def _h_mv(self, base: str, args: list[str], **_: Any) -> set[str]:
        a = self.a
        ops = self._operands(args)
        dest = None
        for i, x in enumerate(args):
            if x in {"-t", "--target-directory"} and i + 1 < len(args):
                dest = args[i + 1]
            elif x.startswith("--target-directory="):
                dest = x.split("=", 1)[1]
        if dest is None and len(ops) >= 2:
            dest = ops[-1]
            ops = ops[:-1]
        a.add(MEDIUM, f"{base}: {'moves' if base == 'mv' else 'copies'} files")
        if base == "mv":
            for s in ops:
                p = _expand(s, self.cwd)
                if is_critical_path(p) or is_system_path(p):
                    a.add(HIGH, f"moves a system or critical path ({p})")
                    self._dpath(p)
        if dest:
            d = _expand(dest, self.cwd)
            if d == "/dev/null":
                a.add(HIGH, "moves files into /dev/null (destroys them)")
                self._dpath(d)
            elif _is_device(d):
                a.add(HIGH, f"writes to the device {d}")
                self._dpath(d)
            elif is_system_path(d):
                a.add(HIGH, f"writes into system path {d}")
                self._dpath(d)
            elif "-f" in args or "--force" in args or base in {"cp"}:
                if os.path.exists(d) and not os.path.isdir(d):
                    a.add(MEDIUM, f"overwrites {dest}")
        return set()

    def _h_cp(self, base: str, args: list[str], **kw: Any) -> set[str]:
        return self._h_mv(base, args, **kw)

    def _h_rsync(self, base: str, args: list[str], **_: Any) -> set[str]:
        a = self.a
        a.add(MEDIUM, "rsync copies files")
        if any(x.startswith("--delete") for x in args):
            a.add(HIGH, "rsync --delete removes files at the destination")
        if "--remove-source-files" in args:
            a.add(MEDIUM, "removes the source files")
        ops = self._operands(args)
        if ops:
            d = _expand(ops[-1], self.cwd)
            if is_system_path(d) and ":" not in ops[-1]:
                a.add(HIGH, f"writes into system path {d}")
        return set()

    def _h_ln(self, base: str, args: list[str], **_: Any) -> set[str]:
        ops = self._operands(args)
        self.a.add(MEDIUM, "creates links")
        if ops and is_system_path(_expand(ops[-1], self.cwd)):
            self.a.add(HIGH, "creates a link inside a system path")
        return set()

    def _h_tee(self, base: str, args: list[str], **_: Any) -> set[str]:
        ops = self._operands(args)
        for t in ops:
            self._write_target(t, "writes to")
        return set()

    def _h_chmod(self, base: str, args: list[str], **_: Any) -> set[str]:
        a = self.a
        flags = self._flags(args)
        recursive = bool(flags & {"R", "--recursive"})
        ops = self._operands(args)
        if base in {"chmod", "chown", "chgrp"} and ops and not any(x.startswith("--reference") for x in args):
            mode, targets = ops[0], ops[1:]
        else:
            mode, targets = "", ops
        if base == "setfacl":
            targets = [t for t in ops if t.startswith("/") or t.startswith("~") or "/" in t or "." in t]
        a.add(MEDIUM, f"{base} changes permissions or ownership")
        if base == "chmod" and (re.match(r"^[0-7]?[4-7][0-7]{3}$", mode) or "s" in mode.split("=")[-1] and "+" in mode):
            a.add(HIGH, "sets setuid/setgid bits")
        if base == "chmod" and recursive and mode in {"777", "0777", "a+rwx", "ugo+rwx", "000", "0000"}:
            a.add(HIGH, f"chmod -R {mode} is almost never safe")
        for t in targets:
            p = _expand(t, self.cwd)
            if is_system_path(p) or is_critical_path(p):
                a.add(HIGH, f"{base} on system or critical path {p}" + (" recursively" if recursive else ""))
                self._dpath(p)
            elif recursive and p == _home():
                a.add(HIGH, f"{base} -R on your whole home directory")
                self._dpath(p)
        return set()

    _h_chown = _h_chgrp = _h_setfacl = _h_chmod

    def _h_sed(self, base: str, args: list[str], **_: Any) -> set[str]:
        inplace = any(x.startswith("--in-place") or re.match(r"^-[a-zA-Z]*i", x) for x in args)
        script_has_exec = any(re.search(r"(^|;)\s*\d*\s*(e|w)\s", x) for x in args if not x.startswith("-"))
        if inplace:
            self.a.add(MEDIUM, "sed edits files in place")
            for t in self._operands(args)[1:]:
                p = _expand(t, self.cwd)
                if is_system_path(p):
                    self.a.add(HIGH, f"edits system file {p}")
                    self._dpath(p)
        if script_has_exec:
            self.a.add(MEDIUM, "sed script runs commands or writes files")
        return set()

    def _h_awk(self, base: str, args: list[str], **_: Any) -> set[str]:
        prog = next((x for x in args if not x.startswith("-")), "")
        if "-f" in args:
            self.a.add(MEDIUM, "runs an awk program file")
        elif "system(" in prog or re.search(r"\|\s*getline|print[^;]*>|\|\s*\"", prog):
            risk = HIGH if DANGER_CODE.search(prog) else MEDIUM
            self.a.add(risk, "awk program runs commands or writes files")
        return set()

    _h_gawk = _h_mawk = _h_nawk = _h_awk

    def _h_sort(self, base: str, args: list[str], **_: Any) -> set[str]:
        for i, x in enumerate(args):
            if x == "-o" and i + 1 < len(args):
                self._write_target(args[i + 1], "writes to")
            elif x.startswith("--output="):
                self._write_target(x.split("=", 1)[1], "writes to")
        return set()

    def _h_dd(self, base: str, args: list[str], **_: Any) -> set[str]:
        self.a.add(HIGH, "dd can overwrite disks and files")
        for x in args:
            if x.startswith("of="):
                p = _expand(x[3:], self.cwd)
                self._dpath(p)
                if _is_device(p):
                    self.a.add(HIGH, f"writes raw data to the device {p}")
        return set()

    def _h_tar(self, base: str, args: list[str], **_: Any) -> set[str]:
        a = self.a
        first = args[0] if args else ""
        letters = set(first.lstrip("-")) if first and not first.startswith("--") else set()
        letters |= self._flags(args)
        if letters & {"t", "--list"} and not letters & {"c", "x", "r", "u", "--create", "--extract"}:
            return set()
        if letters & {"x", "--extract", "--get"}:
            a.add(MEDIUM, "extracts files")
            for i, x in enumerate(args):
                if x in {"-C", "--directory"} and i + 1 < len(args) and is_system_path(_expand(args[i + 1], self.cwd)):
                    a.add(HIGH, f"extracts into system path {args[i + 1]}")
        elif letters & {"c", "r", "u", "--create", "--append", "--update"}:
            a.add(MEDIUM, "creates an archive")
        else:
            a.add(MEDIUM, "runs tar")
        if "--remove-files" in args:
            a.add(MEDIUM, "deletes the original files after archiving")
        return set()

    def _h_unzip(self, base: str, args: list[str], **_: Any) -> set[str]:
        if any(x in {"-l", "-t", "-Z", "-v"} for x in args):
            return set()
        self.a.add(MEDIUM, "extracts files")
        return set()

    def _h_7z(self, base: str, args: list[str], **_: Any) -> set[str]:
        if args and args[0] in {"l", "t", "i", "h"}:
            return set()
        self.a.add(MEDIUM, "creates or extracts an archive")
        return set()

    _h_7za = _h_7zz = _h_7z

    def _h_gzip(self, base: str, args: list[str], **_: Any) -> set[str]:
        flags = self._flags(args)
        if flags & {"c", "l", "t", "k", "--stdout", "--list", "--test", "--keep"}:
            return set()
        self.a.add(MEDIUM, f"{base} replaces the original file")
        return set()

    _h_gunzip = _h_bzip2 = _h_bunzip2 = _h_xz = _h_unxz = _h_zstd = _h_unzstd = _h_lz4 = _h_gzip

    def _h_zip(self, base: str, args: list[str], **_: Any) -> set[str]:
        self.a.add(MEDIUM, "creates an archive")
        if "-m" in args or "--move" in args:
            self.a.add(MEDIUM, "deletes the original files after archiving")
        return set()

    def _h_trash(self, base: str, args: list[str], **_: Any) -> set[str]:
        self.a.add(MEDIUM, "moves files to the trash")
        return set()

    _h_trash_put = _h_trash

    def _h_gio(self, base: str, args: list[str], **_: Any) -> set[str]:
        sub = args[0] if args else ""
        if sub in {"info", "list", "cat", "mime", "help", "version", "tree"}:
            return set()
        if sub == "open":
            self.a.add(LOW, "opens a file")
        elif sub == "trash":
            self.a.add(HIGH if "--empty" in args else MEDIUM, "empties the trash" if "--empty" in args else "moves files to the trash")
        elif sub in {"remove", "rm"}:
            self.a.add(HIGH, "deletes files (gio remove)")
        else:
            self.a.add(MEDIUM, f"gio {sub}")
        return set()

    # -- processes / power ---------------------------------------------
    def _h_kill(self, base: str, args: list[str], **_: Any) -> set[str]:
        if not args or args[0] in {"-l", "-L", "--list", "--table"}:
            return set()
        i = 0
        if args[0] in {"-s", "-n", "--signal"}:
            i = 2
        elif args[0].startswith("-") and args[0] != "--":
            i = 1
        if i < len(args) and args[i] == "--":
            i += 1
        targets = args[i:]
        if any(t in {"-1", "1", "0"} for t in targets):
            self.a.add(HIGH, "kills every process or init")
        else:
            self.a.add(MEDIUM, "terminates a process (unsaved work is lost)")
        return set()

    def _h_pkill(self, base: str, args: list[str], **_: Any) -> set[str]:
        a = self.a
        with_arg = {"-s", "--signal", "-u", "-U", "-g", "-G", "-P", "-t", "-F", "--euid", "--uid",
                    "-o", "-y", "--older-than", "--younger-than", "-n", "--ns", "--nslist"}
        pats: list[str] = []
        i = 0
        user_wide = False
        while i < len(args):
            x = args[i]
            if x in {"-u", "-U", "--user", "--euid", "--uid"}:
                user_wide = True
            if x in with_arg:
                i += 2
                continue
            if x.startswith("-"):
                i += 1
                continue
            pats.append(x)
            i += 1
        important = [p for p in pats if IMPORTANT_PROCS.match(p.strip("^$").split("/")[-1])]
        if important:
            a.add(HIGH, f"kills a critical process ({', '.join(important)})")
        elif user_wide and not pats:
            a.add(HIGH, "kills every process of a user")
        elif not pats or any(p in {".", ".*", ""} for p in pats):
            a.add(HIGH, "kills processes matching everything")
        else:
            a.add(MEDIUM, f"terminates {', '.join(pats)} (unsaved work is lost)")
        return set()

    _h_killall = _h_pkill

    def _h_systemctl(self, base: str, args: list[str], **_: Any) -> set[str]:
        a = self.a
        ops = [x for x in args if not x.startswith("-")]
        sub = ops[0] if ops else ""
        units = ops[1:]
        if not sub or sub in {"status", "show", "cat", "list-units", "list-unit-files", "list-timers",
                              "list-sockets", "list-dependencies", "list-jobs", "list-machines",
                              "is-active", "is-enabled", "is-failed", "is-system-running",
                              "get-default", "help", "show-environment", "list-automounts", "list-paths"}:
            return set()
        if sub in {"poweroff", "reboot", "halt", "kexec", "isolate", "rescue", "emergency", "default",
                   "soft-reboot", "exit", "switch-root"}:
            a.add(HIGH, f"systemctl {sub} ends your session or changes the system state")
            return set()
        if sub in {"suspend", "hibernate", "hybrid-sleep", "suspend-then-hibernate", "sleep"}:
            a.add(MEDIUM, f"systemctl {sub} puts the computer to sleep")
            return set()
        crit = [u for u in units if CRITICAL_UNITS.match(u)]
        if sub in {"stop", "kill", "mask", "disable", "isolate", "freeze"} and crit:
            a.add(HIGH, f"systemctl {sub} on a critical service ({', '.join(crit)})")
        else:
            a.add(MEDIUM, f"systemctl {sub} {' '.join(units)}".strip())
        return set()

    def _h_loginctl(self, base: str, args: list[str], **_: Any) -> set[str]:
        sub = next((x for x in args if not x.startswith("-")), "")
        if sub in {"poweroff", "reboot", "terminate-session", "terminate-user", "kill-session", "kill-user", "halt"}:
            self.a.add(HIGH, f"loginctl {sub}")
        elif sub in {"lock-session", "lock-sessions", "unlock-session", "unlock-sessions"}:
            self.a.add(LOW, "locks or unlocks the session")
        elif sub in {"suspend", "hibernate", "hybrid-sleep"}:
            self.a.add(MEDIUM, f"loginctl {sub}")
        elif sub and not sub.startswith(("list", "show", "session-status", "user-status", "seat-status")):
            self.a.add(MEDIUM, f"loginctl {sub}")
        return set()

    def _h_shutdown(self, base: str, args: list[str], **_: Any) -> set[str]:
        if "-c" in args:
            self.a.add(LOW, "cancels a scheduled shutdown")
        else:
            self.a.add(HIGH, "shuts down or reboots the computer")
        return set()

    def _h_init(self, base: str, args: list[str], **_: Any) -> set[str]:
        self.a.add(HIGH, "changes the runlevel (can shut down)")
        return set()

    _h_telinit = _h_init

    def _h_dmesg(self, base: str, args: list[str], **_: Any) -> set[str]:
        if self._flags(args) & {"c", "C", "--clear", "--read-clear"}:
            self.a.add(MEDIUM, "clears the kernel log")
        return set()

    def _h_journalctl(self, base: str, args: list[str], **_: Any) -> set[str]:
        if any(x.startswith(("--vacuum", "--rotate", "--flush", "--sync", "--relinquish", "--setup-keys")) for x in args):
            self.a.add(MEDIUM, "modifies the system journal")
        return set()

    def _h_crontab(self, base: str, args: list[str], **_: Any) -> set[str]:
        if "-r" in args:
            self.a.add(HIGH, "deletes your crontab")
        elif "-l" not in args:
            self.a.add(MEDIUM, "edits scheduled jobs")
        return set()

    def _h_modprobe(self, base: str, args: list[str], **_: Any) -> set[str]:
        if self._flags(args) & {"r", "--remove"}:
            self.a.add(HIGH, "unloads a kernel module")
        elif self._flags(args) & {"n", "--dry-run", "c", "--showconfig"}:
            return set()
        else:
            self.a.add(HIGH, "loads a kernel module")
        return set()

    def _h_sysctl(self, base: str, args: list[str], **_: Any) -> set[str]:
        if "-w" in args or "--write" in args or "-p" in args or any("=" in x and not x.startswith("-") for x in args):
            self.a.add(HIGH, "changes kernel parameters")
        return set()

    def _h_mount(self, base: str, args: list[str], **_: Any) -> set[str]:
        if not args or args in (["-l"], ["--show-labels"]):
            return set()
        self.a.add(MEDIUM, "mounts a filesystem")
        if any(x in {"--bind", "-o"} for x in args) and any(is_system_path(_expand(x)) for x in self._operands(args)[-1:]):
            self.a.add(HIGH, "mounts over a system path")
        return set()

    def _h_efibootmgr(self, base: str, args: list[str], **_: Any) -> set[str]:
        if any(x in {"-B", "-b", "-c", "-o", "-a", "-A", "-n", "-N", "-t", "--create", "--delete-bootnum",
                     "--bootorder", "--bootnum"} for x in args):
            self.a.add(HIGH, "changes UEFI boot entries")
        return set()

    def _h_bootctl(self, base: str, args: list[str], **_: Any) -> set[str]:
        sub = next((x for x in args if not x.startswith("-")), "status")
        if sub not in {"status", "list", "is-installed"}:
            self.a.add(HIGH, f"bootctl {sub} modifies the boot setup")
        return set()

    def _h_btrfs(self, base: str, args: list[str], **_: Any) -> set[str]:
        ops = [x for x in args if not x.startswith("-")]
        group, sub = (ops + ["", ""])[:2]
        if sub in {"delete", "remove", "resize", "balance"} or group in {"rescue"} or "--repair" in args:
            self.a.add(HIGH, f"btrfs {group} {sub}")
        elif sub in {"df", "show", "usage", "list", "status"} or group in {"version", "help"}:
            return set()
        else:
            self.a.add(MEDIUM, f"btrfs {group} {sub}".strip())
        return set()

    def _h_zfs(self, base: str, args: list[str], **_: Any) -> set[str]:
        sub = args[0] if args else ""
        if sub in {"destroy", "rollback", "rename"}:
            self.a.add(HIGH, f"zfs {sub}")
        elif sub not in {"list", "get", "help"}:
            self.a.add(MEDIUM, f"zfs {sub}")
        return set()

    def _h_losetup(self, base: str, args: list[str], **_: Any) -> set[str]:
        if args and args not in (["-a"], ["-l"], ["--list"]):
            self.a.add(MEDIUM, "configures loop devices")
        return set()

    # -- packages ---------------------------------------------------------
    def _h_pacman(self, base: str, args: list[str], **_: Any) -> set[str]:
        a = self.a
        letters: set[str] = set()
        longs = set()
        for x in args:
            if x.startswith("--"):
                longs.add(x)
            elif x.startswith("-"):
                letters |= set(x[1:])
        if not args and base in {"yay", "paru", "pikaur", "trizen", "aura"}:
            a.add(MEDIUM, "updates every package (including AUR)")
            return set()
        if base == "pamac":
            return self._subcmd_pkg(base, args, {"install", "build", "update", "upgrade", "reinstall", "checkupdates-no"},
                                    {"remove", "clean"}, {"search", "info", "list", "checkupdates", "clone-no"})
        if "R" in letters or "--remove" in longs:
            a.add(HIGH, f"{base} removes packages")
        elif "S" in letters or "--sync" in longs:
            if letters & {"y", "u"} or longs & {"--refresh", "--sysupgrade"}:
                a.add(MEDIUM, f"{base} updates the system")
            elif letters & {"c"} or "--clean" in longs:
                a.add(MEDIUM, f"{base} cleans the package cache")
            elif letters & {"s", "i", "l", "g", "p"} or longs & {"--search", "--info", "--list", "--groups", "--print"}:
                return set()
            else:
                a.add(MEDIUM, f"{base} installs packages")
        elif "U" in letters or "--upgrade" in longs:
            a.add(MEDIUM, f"{base} installs local packages")
        elif letters & {"Q", "F", "T", "G"} or longs & {"--query", "--files", "--deptest"}:
            if "G" in letters:
                a.add(MEDIUM, "downloads a PKGBUILD")
            return set()
        elif "D" in letters or "--database" in longs:
            a.add(MEDIUM, f"{base} edits the package database")
        elif "Y" in letters:
            a.add(MEDIUM if "c" in letters else SAFE, "removes unneeded packages" if "c" in letters else None)
        else:
            a.add(MEDIUM, f"{base} {' '.join(args)}")
        return set()

    _h_yay = _h_paru = _h_pikaur = _h_trizen = _h_aura = _h_pamac = _h_pacman

    def _subcmd_pkg(self, base: str, args: list[str], medium: set[str], high: set[str], safe: set[str]) -> set[str]:
        sub = next((x for x in args if not x.startswith("-")), "")
        if sub in high:
            self.a.add(HIGH, f"{base} {sub} removes packages")
        elif sub in safe or (not sub and any(x in {"--version", "-v", "--help", "-h"} for x in args)):
            return set()
        elif sub in medium:
            self.a.add(MEDIUM, f"{base} {sub}")
        else:
            self.a.add(MEDIUM, f"{base} {sub}".strip())
        return set()

    def _h_apt(self, base: str, args: list[str], **_: Any) -> set[str]:
        return self._subcmd_pkg(base, args, {"install", "reinstall", "update", "upgrade", "full-upgrade", "dist-upgrade"},
                                {"remove", "purge", "autoremove", "autopurge"},
                                {"search", "show", "list", "policy", "depends", "rdepends", "changelog", "madison", "showpkg"})

    _h_apt_get = _h_aptitude = _h_apt_cache = _h_apt

    def _h_dnf(self, base: str, args: list[str], **_: Any) -> set[str]:
        return self._subcmd_pkg(base, args, {"install", "reinstall", "upgrade", "update", "downgrade", "group"},
                                {"remove", "erase", "autoremove"},
                                {"search", "info", "list", "provides", "repolist", "check-update", "repoquery", "history"})

    _h_yum = _h_microdnf = _h_dnf5 = _h_dnf

    def _h_zypper(self, base: str, args: list[str], **_: Any) -> set[str]:
        return self._subcmd_pkg(base, args, {"in", "install", "up", "update", "dup", "dist-upgrade", "patch"},
                                {"rm", "remove"}, {"se", "search", "info", "if", "lr", "repos", "list-updates", "lu", "pa", "packages"})

    def _h_xbps_remove(self, base: str, args: list[str], **_: Any) -> set[str]:
        self.a.add(HIGH, "removes packages")
        return set()

    def _h_xbps_install(self, base: str, args: list[str], **_: Any) -> set[str]:
        self.a.add(MEDIUM, "installs or updates packages")
        return set()

    def _h_xbps_query(self, base: str, args: list[str], **_: Any) -> set[str]:
        return set()

    def _h_apk(self, base: str, args: list[str], **_: Any) -> set[str]:
        return self._subcmd_pkg(base, args, {"add", "upgrade", "update", "fix"}, {"del"},
                                {"search", "info", "list", "policy", "stats", "version"})

    def _h_emerge(self, base: str, args: list[str], **_: Any) -> set[str]:
        f = self._flags(args)
        if f & {"C", "c", "--unmerge", "--depclean", "--prune", "P"}:
            self.a.add(HIGH, "emerge removes packages")
        elif f & {"s", "S", "--search", "--searchdesc", "p", "--pretend", "--info", "h", "--help"}:
            return set()
        else:
            self.a.add(MEDIUM, "emerge installs or updates packages")
        return set()

    def _h_nix_env(self, base: str, args: list[str], **_: Any) -> set[str]:
        f = self._flags(args)
        if f & {"e", "--uninstall"}:
            self.a.add(HIGH, "removes packages")
        elif f & {"q", "--query"}:
            return set()
        else:
            self.a.add(MEDIUM, "installs or updates packages")
        return set()

    def _h_nix(self, base: str, args: list[str], **_: Any) -> set[str]:
        ops = [x for x in args if not x.startswith("-")]
        if ops[:1] == ["profile"] and ops[1:2] == ["remove"]:
            self.a.add(HIGH, "removes packages")
        elif ops[:1] and ops[0] in {"search", "eval", "show-config", "path-info", "why-depends", "log", "flake"} and "update" not in ops:
            return set()
        else:
            self.a.add(MEDIUM, f"nix {' '.join(ops[:2])}")
        return set()

    def _h_flatpak(self, base: str, args: list[str], **_: Any) -> set[str]:
        sub = next((x for x in args if not x.startswith("-")), "")
        if sub == "run":
            self.a.add(LOW, "starts a flatpak app")
            return set()
        return self._subcmd_pkg(base, args, {"install", "update", "upgrade", "remote-add", "override"},
                                {"uninstall", "remove", "remote-delete"},
                                {"list", "info", "search", "remote-ls", "remotes", "history", "ps", "remote-info", "documents"})

    def _h_snap(self, base: str, args: list[str], **_: Any) -> set[str]:
        return self._subcmd_pkg(base, args, {"install", "refresh", "revert", "enable", "disable"}, {"remove"},
                                {"list", "find", "info", "version", "changes", "services"})

    def _h_pip(self, base: str, args: list[str], **_: Any) -> set[str]:
        return self._subcmd_pkg(base, args, {"install", "download", "wheel"}, set(),
                                {"list", "show", "freeze", "search", "check", "help", "index", "inspect", "config"})

    def _h_pip3(self, base: str, args: list[str], **kw: Any) -> set[str]:
        return self._h_pip(base, args)

    def _h_npm(self, base: str, args: list[str], **_: Any) -> set[str]:
        return self._subcmd_pkg(base, args, set(), set(),
                                {"list", "ls", "view", "info", "search", "outdated", "help", "config", "why", "explain", "audit"})

    _h_pnpm = _h_yarn = _h_cargo = _h_gem = _h_pipx = _h_uv = _h_npm

    # -- network / devices ---------------------------------------------
    def _net(self, base: str, args: list[str]) -> set[str]:
        a = self.a
        if base == "curl":
            if any(x in {"-o", "-O", "--output", "--remote-name", "-T", "--upload-file", "--remote-name-all", "-J"}
                   or x.startswith(("--output=", "-o")) and x not in {"-o-"} for x in args):
                a.add(MEDIUM, "curl saves or uploads files")
            elif any(x in {"-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "-F", "--form", "--json"}
                     or x.startswith(("--data", "-d")) for x in args):
                a.add(MEDIUM, "curl sends data to a server")
            elif any(x in {"-X", "--request"} for x in args):
                i = next(i for i, x in enumerate(args) if x in {"-X", "--request"})
                if i + 1 < len(args) and args[i + 1].upper() not in {"GET", "HEAD", "OPTIONS"}:
                    a.add(MEDIUM, f"curl sends a {args[i + 1].upper()} request")
        elif base == "wget":
            joined = " ".join(args)
            if not re.search(r"(^|\s)(-O\s*-|-qO-|-qO\s+-|-O-|--output-document=-|--spider)(\s|$)", joined):
                a.add(MEDIUM, "wget downloads files")
        elif base in {"nc", "ncat", "socat"}:
            a.add(MEDIUM, f"{base} opens network sockets")
            if any(x in {"-e", "-c", "--exec", "--sh-exec"} for x in args) or "EXEC:" in " ".join(args).upper():
                a.add(HIGH, f"{base} exposes a shell over the network")
        elif base in {"aria2c"}:
            a.add(MEDIUM, "downloads files")
        return {"net"}

    def _h_ssh(self, base: str, args: list[str], **_: Any) -> set[str]:
        self.a.add(MEDIUM, "connects to a remote machine")
        with_arg = set("bcDEeFIiJLlmOoPpQRSWw")
        i = 0
        while i < len(args) and args[i].startswith("-"):
            x = args[i]
            i += 2 if len(x) == 2 and x[1] in with_arg else 1
        remote = args[i + 1:]
        if remote:
            sub = self._sub(" ".join(remote))
            sub.reasons = [f"on the remote host: {r}" for r in sub.reasons]
            self.a.merge(sub)
        return set()

    def _h_ip(self, base: str, args: list[str], **_: Any) -> set[str]:
        ops = [x for x in args if not x.startswith("-")]
        if any(x in {"set", "add", "del", "delete", "flush", "change", "replace", "append"} for x in ops):
            self.a.add(MEDIUM, "changes network configuration")
        return set()

    def _h_nmcli(self, base: str, args: list[str], **_: Any) -> set[str]:
        ops = [x for x in args if not x.startswith("-")]
        if any(x in {"connect", "up", "down", "disconnect", "delete", "modify", "add", "on", "off",
                     "reload", "import", "edit", "set", "hotspot", "clone"} for x in ops):
            self.a.add(MEDIUM, "changes network settings")
        return set()

    def _h_rfkill(self, base: str, args: list[str], **_: Any) -> set[str]:
        if any(x in {"block", "unblock", "toggle"} for x in args):
            self.a.add(MEDIUM, "turns radios on or off")
        return set()

    def _h_iptables(self, base: str, args: list[str], **_: Any) -> set[str]:
        if all(x in {"-L", "-S", "-n", "-v", "--list", "--list-rules", "-t", "nat", "filter", "mangle", "--line-numbers"}
               for x in args) or any(x in {"list", "status", "show", "--list-all", "--state"} for x in args):
            return set()
        self.a.add(MEDIUM, f"{base} changes firewall rules")
        return set()

    _h_ip6tables = _h_nft = _h_ufw = _h_firewall_cmd = _h_iptables

    def _h_tailscale(self, base: str, args: list[str], **_: Any) -> set[str]:
        sub = args[0] if args else ""
        if sub not in {"status", "ip", "netcheck", "version", "ping", "whois", "dns"}:
            self.a.add(MEDIUM, f"tailscale {sub}")
        return set()

    def _h_wg(self, base: str, args: list[str], **_: Any) -> set[str]:
        if args and args[0] not in {"show", "showconf", "genkey", "pubkey", "genpsk"}:
            self.a.add(MEDIUM, "changes a WireGuard interface")
        return set()

    def _settings_tool(self, base: str, args: list[str], safe_subs: set[str], risk: Risk, what: str) -> set[str]:
        sub = next((x for x in args if not x.startswith("-")), "")
        if sub and sub not in safe_subs:
            self.a.add(risk, f"{base} {sub}: {what}")
        return set()

    def _h_resolvectl(self, base: str, args: list[str], **_: Any) -> set[str]:
        return self._settings_tool(base, args, {"status", "query", "statistics", "dns", "domain"}, MEDIUM, "changes DNS")

    def _h_hostnamectl(self, base: str, args: list[str], **_: Any) -> set[str]:
        return self._settings_tool(base, args, {"status"}, MEDIUM, "changes the hostname")

    def _h_timedatectl(self, base: str, args: list[str], **_: Any) -> set[str]:
        return self._settings_tool(base, args, {"status", "show", "list-timezones", "timesync-status"}, MEDIUM, "changes the clock")

    def _h_hostname(self, base: str, args: list[str], **_: Any) -> set[str]:
        if [x for x in args if not x.startswith("-")]:
            self.a.add(MEDIUM, "changes the hostname")
        return set()

    def _h_date(self, base: str, args: list[str], **_: Any) -> set[str]:
        if any(x in {"-s", "--set"} or x.startswith("--set=") for x in args):
            self.a.add(MEDIUM, "sets the system clock")
        return set()

    def _h_bluetoothctl(self, base: str, args: list[str], **_: Any) -> set[str]:
        sub = next((x for x in args if not x.startswith("-")), "")
        if sub in {"remove", "pair", "trust", "untrust", "block", "unblock"}:
            self.a.add(MEDIUM, f"bluetoothctl {sub}")
        elif sub in {"power", "connect", "disconnect", "scan", "discoverable", "pairable"}:
            self.a.add(LOW, f"bluetoothctl {sub}")
        elif not sub:
            self.a.add(MEDIUM, "starts interactive bluetoothctl")
        return set()

    def _h_wpctl(self, base: str, args: list[str], **_: Any) -> set[str]:
        if args and args[0].startswith("set-"):
            self.a.add(LOW, "changes audio settings")
        return set()

    def _h_pactl(self, base: str, args: list[str], **_: Any) -> set[str]:
        ops = [x for x in args if not x.startswith("-")]
        if ops and not (ops[0] in {"list", "info", "stat", "subscribe"} or ops[0].startswith("get-")):
            self.a.add(LOW, "changes audio settings")
        return set()

    def _h_playerctl(self, base: str, args: list[str], **_: Any) -> set[str]:
        ops = [x for x in args if not x.startswith("-")]
        if ops and ops[0] not in {"status", "metadata", "position", "volume", "loop", "shuffle"} or len(ops) > 1:
            self.a.add(LOW, "controls media playback")
        return set()

    def _h_brightnessctl(self, base: str, args: list[str], **_: Any) -> set[str]:
        if any(x in {"set", "s"} for x in args):
            self.a.add(LOW, "changes brightness")
        return set()

    def _h_powerprofilesctl(self, base: str, args: list[str], **_: Any) -> set[str]:
        if args and args[0] in {"set", "launch"}:
            self.a.add(LOW, "changes the power profile")
        return set()

    def _h_gsettings(self, base: str, args: list[str], **_: Any) -> set[str]:
        sub = next((x for x in args if not x.startswith("-")), "")
        if sub in {"set", "reset", "reset-recursively"}:
            self.a.add(LOW, "changes a desktop setting")
        return set()

    def _h_dconf(self, base: str, args: list[str], **_: Any) -> set[str]:
        sub = args[0] if args else ""
        if sub in {"write", "reset", "load", "update"}:
            self.a.add(HIGH if "-f" in args and sub == "reset" else LOW, "changes desktop settings")
        return set()

    def _h_hyprctl(self, base: str, args: list[str], **_: Any) -> set[str]:
        ops = [x for x in args if not x.startswith("-")]
        sub = ops[0] if ops else ""
        if sub == "dispatch":
            d = ops[1] if len(ops) > 1 else ""
            if d == "exit":
                self.a.add(HIGH, "logs out of Hyprland")
            elif d in {"exec", "execr"}:
                self._code_string(" ".join(ops[2:]), "hyprctl exec")
            elif d in {"killactive", "forcekillactive", "kill"}:
                self.a.add(MEDIUM, "closes or kills a window")
            else:
                self.a.add(LOW, f"hyprctl dispatch {d}")
        elif sub in {"keyword", "reload", "kill", "setprop", "plugin", "output", "switchxkblayout", "seterror", "notify", "hyprpaper", "hyprsunset"}:
            self.a.add(LOW if sub in {"notify", "switchxkblayout", "hyprsunset", "hyprpaper"} else MEDIUM, f"hyprctl {sub}")
        return set()

    def _h_docker(self, base: str, args: list[str], **_: Any) -> set[str]:
        ops = [x for x in args if not x.startswith("-")]
        sub = " ".join(ops[:2])
        if (ops[:1] and ops[0] in {"rm", "rmi", "kill"}) or "prune" in ops or (len(ops) > 1 and ops[1] in {"rm", "remove", "prune"}):
            self.a.add(HIGH, f"{base} {sub} deletes containers, images or volumes")
        elif ops[:1] and ops[0] in {"ps", "images", "logs", "inspect", "version", "info", "stats", "top", "ls", "search", "history", "events", "port", "diff"} \
                or (len(ops) > 1 and ops[1] in {"ls", "list", "inspect"}):
            return set()
        else:
            self.a.add(MEDIUM, f"{base} {sub}".strip())
        return set()

    _h_podman = _h_docker

    def _h_kubectl(self, base: str, args: list[str], **_: Any) -> set[str]:
        sub = next((x for x in args if not x.startswith("-")), "")
        if sub in {"delete", "drain", "replace"}:
            self.a.add(HIGH, f"kubectl {sub}")
        elif sub not in {"get", "describe", "logs", "top", "version", "explain", "api-resources", "cluster-info", "config", "auth"}:
            self.a.add(MEDIUM, f"kubectl {sub}")
        return set()

    # -- git ---------------------------------------------------------------
    def _h_git(self, base: str, args: list[str], **_: Any) -> set[str]:
        a = self.a
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in {"-C", "-c", "--git-dir", "--work-tree", "--namespace"} else 1
        if i >= len(args):
            return set()
        sub, rest = args[i], args[i + 1:]
        flags = self._flags(rest)
        ops = [x for x in rest if not x.startswith("-")]
        if sub in {"status", "log", "diff", "show", "blame", "rev-parse", "describe", "ls-files", "ls-tree",
                   "grep", "shortlog", "cat-file", "whatchanged", "help", "version", "rev-list", "show-ref",
                   "for-each-ref", "name-rev", "count-objects", "check-ignore", "var", "ls-remote", "range-diff"}:
            return set()
        if sub == "fetch":
            a.add(LOW, "git fetch")
            return set()
        if sub == "push":
            if flags & {"f", "--force", "--force-with-lease", "--mirror", "--delete", "d", "--prune", "--force-if-includes"} \
                    or any(o.startswith("+") or o.startswith(":") for o in ops[1:]):
                a.add(HIGH, "git push rewrites or deletes remote history")
            else:
                a.add(MEDIUM, "git push publishes commits")
            return set()
        if sub == "reset":
            if "--hard" in flags or "--merge" in flags or "--keep" in flags:
                a.add(HIGH, "git reset --hard discards uncommitted work")
            else:
                a.add(MEDIUM, "git reset moves the branch")
            return set()
        if sub == "clean":
            if flags & {"n", "--dry-run"}:
                return set()
            a.add(HIGH if flags & {"f", "--force"} else MEDIUM, "git clean deletes untracked files")
            return set()
        if sub == "branch":
            if flags & {"D"} or ({"d", "--delete"} & flags and {"f", "--force"} & flags):
                a.add(HIGH, "force-deletes a branch")
            elif flags & {"d", "--delete", "m", "M", "c", "C", "--move", "--copy", "u", "--set-upstream-to"} or ops:
                a.add(MEDIUM, "changes branches")
            return set()
        if sub in {"checkout", "restore"}:
            discard = ("--" in rest and sub == "checkout") or (sub == "restore" and not flags & {"S", "--staged"}) \
                or (sub == "checkout" and "." in ops) or flags & {"f", "--force"}
            if discard and (sub == "restore" or "--" in rest or "." in ops or flags & {"f", "--force"}):
                a.add(HIGH, f"git {sub} discards uncommitted changes")
            else:
                a.add(MEDIUM, f"git {sub}")
            return set()
        if sub == "stash":
            s2 = ops[0] if ops else "push"
            if s2 in {"drop", "clear"}:
                a.add(HIGH, f"git stash {s2} deletes stashed work")
            elif s2 in {"list", "show"}:
                return set()
            else:
                a.add(MEDIUM, f"git stash {s2}")
            return set()
        if sub == "reflog":
            if ops[:1] and ops[0] in {"expire", "delete"}:
                a.add(HIGH, "deletes reflog history")
            return set()
        if sub == "tag":
            if flags & {"d", "--delete"}:
                a.add(MEDIUM, "deletes a tag")
            elif ops:
                a.add(MEDIUM, "creates a tag")
            return set()
        if sub == "remote":
            if ops and ops[0] not in {"show", "get-url"}:
                a.add(MEDIUM, f"git remote {ops[0]}")
            return set()
        if sub == "config":
            if not (flags & {"l", "--list", "--get", "--get-all", "--get-regexp", "--show-origin"}) and len(ops) >= 2:
                a.add(MEDIUM, "changes git config")
            return set()
        if sub in {"filter-branch", "filter-repo", "update-ref", "replace", "prune"} or (sub == "gc" and any(x.startswith("--prune") for x in rest)):
            a.add(HIGH, f"git {sub} rewrites or deletes history")
            return set()
        if sub == "worktree":
            if ops[:1] and ops[0] in {"remove", "prune"}:
                a.add(HIGH if flags & {"f", "--force"} else MEDIUM, "removes a worktree")
            elif ops[:1] and ops[0] != "list":
                a.add(MEDIUM, "changes worktrees")
            return set()
        if sub == "rm":
            a.add(MEDIUM, "git rm deletes tracked files")
            return set()
        a.add(MEDIUM, f"git {sub}")
        return set()


def classify(command: str, cwd: str | None = None, _depth: int = 0) -> Assessment:
    """Rate a shell command. Unknown programs are MEDIUM; anything with sudo is HIGH."""
    command = (command or "").strip()
    if not command:
        return Assessment()
    a = _Analyzer(cwd, _depth).analyze(command)
    if a.needs_sudo:
        a.add(HIGH)
    return a


# ---------------------------------------------------------------------------
# Execution environment
# ---------------------------------------------------------------------------

_LOGIN_PATH: str | None = None
ASKPASS_CANDIDATES = ("claude-askpass", "ksshaskpass", "ssh-askpass", "lxqt-openssh-askpass",
                      "x11-ssh-askpass", "gnome-ssh-askpass", "zenity-askpass")


def _cfg(key: str, default: Any) -> Any:
    from incanta.system._util import cfg

    return cfg(key, default)


def login_env() -> dict[str, str]:
    """The user's environment with a login-shell PATH plus common user bin dirs."""
    global _LOGIN_PATH
    from incanta.system._util import host_env

    env = host_env()
    if _LOGIN_PATH is None:
        _LOGIN_PATH = ""
        if _cfg("shell.login_env", True):
            import subprocess

            try:
                cp = subprocess.run(["bash", "-lc", 'printf %s "$PATH"'], capture_output=True, text=True,
                                    timeout=4, stdin=subprocess.DEVNULL)
                _LOGIN_PATH = cp.stdout.strip() if cp.returncode == 0 else ""
            except Exception:  # noqa: BLE001
                _LOGIN_PATH = ""
    home = str(Path.home())
    parts: list[str] = []
    for chunk in (_LOGIN_PATH, env.get("PATH", "")):
        parts += [p for p in chunk.split(":") if p]
    parts += [f"{home}/.local/bin", f"{home}/bin", f"{home}/.cargo/bin", f"{home}/go/bin",
              "/usr/local/bin", "/usr/bin", "/bin", "/usr/local/sbin", "/usr/sbin",
              "/var/lib/flatpak/exports/bin", f"{home}/.local/share/flatpak/exports/bin"]
    seen: list[str] = []
    for p in parts:
        if p not in seen:
            seen.append(p)
    env["PATH"] = ":".join(seen)
    env.setdefault("HOME", home)
    env["PAGER"] = "cat"
    env["GIT_PAGER"] = "cat"
    env["SYSTEMD_PAGER"] = ""
    env["DEBIAN_FRONTEND"] = "noninteractive"
    env.setdefault("TERM", "dumb")
    askpass = find_askpass(env)
    if askpass:
        env["SUDO_ASKPASS"] = askpass
    return env


def find_askpass(env: dict[str, str] | None = None) -> str | None:
    import shutil

    env = env if env is not None else dict(os.environ)
    cur = env.get("SUDO_ASKPASS")
    if cur and os.access(cur, os.X_OK):
        return cur
    path = env.get("PATH")
    for name in ASKPASS_CANDIDATES:
        found = shutil.which(name, path=path)
        if found:
            return found
    for p in ("/usr/lib/ssh/ssh-askpass", "/usr/libexec/openssh/ssh-askpass", "/usr/lib/openssh/gnome-ssh-askpass"):
        if os.access(p, os.X_OK):
            return p
    return None


_SUDO_RE = re.compile(r"(?<![\w./-])sudo(?=\s)(?!\s+(-\w*A|--askpass))")


def rewrite_privileged(command: str, env: dict[str, str]) -> str:
    """Make sudo non-interactive-safe: `sudo -A` (askpass popup) or pkexec."""
    if not re.search(r"(?<![\w./-])sudo\s", command):
        return command
    mode = _cfg("shell.sudo", "auto")
    if mode == "never":
        raise PermissionDenied("sudo is disabled (shell.sudo = never)")
    import shutil

    if mode in {"auto", "askpass"} and env.get("SUDO_ASKPASS"):
        return _SUDO_RE.sub("sudo -A", command)
    if mode in {"auto", "pkexec"} and shutil.which("pkexec", path=env.get("PATH")):
        return re.sub(r"(?<![\w./-])sudo(\s+-[A-Za-z]+)*(?=\s)", "pkexec", command)
    raise PermissionDenied("I can't ask for your password graphically: install an askpass helper or polkit "
                           "(I never take passwords in chat)")


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

HEAD_LINES = 60
TAIL_LINES = 400


@dataclass
class Job:
    id: int
    command: str
    label: str
    proc: Any
    started: float = field(default_factory=time.time)
    head: list[str] = field(default_factory=list)
    tail: deque = field(default_factory=lambda: deque(maxlen=TAIL_LINES))
    total_lines: int = 0
    finished: float | None = None
    rc: int | None = None
    announce: bool = False  # user moved on: announce completion on the bus
    stopped: bool = False
    done: asyncio.Event = field(default_factory=asyncio.Event)
    task: Any = None
    _partial: str = ""

    @property
    def running(self) -> bool:
        return self.finished is None

    def _add(self, text: str) -> None:
        text = self._partial + text
        lines = text.split("\n")
        self._partial = lines.pop()
        for ln in lines:
            self._line(ln)

    def _line(self, ln: str) -> None:
        ln = ln.rstrip("\r")
        if "\r" in ln:  # progress bars: keep the last frame
            ln = ln.rsplit("\r", 1)[-1]
        self.total_lines += 1
        if len(self.head) < HEAD_LINES:
            self.head.append(ln)
        else:
            self.tail.append(ln)

    def output(self, max_chars: int | None = None) -> str:
        return format_output(self.head, list(self.tail), self.total_lines, max_chars)

    def describe(self) -> dict[str, Any]:
        return {
            "id": self.id, "label": self.label, "command": self.command,
            "running": self.running, "rc": self.rc,
            "elapsed": round((self.finished or time.time()) - self.started, 1),
            "lines": self.total_lines,
        }


def format_output(head: list[str], tail: list[str], total: int, max_chars: int | None = None) -> str:
    max_chars = int(max_chars or _cfg("shell.max_output_chars", 4000))
    lines = head + tail
    omitted = total - len(lines)
    text = "\n".join(lines)
    if omitted <= 0 and len(text) <= max_chars:
        return text.strip("\n")
    half = max_chars // 2
    h = "\n".join(head)
    t = "\n".join(tail)
    if len(h) > half:
        h = h[:half].rsplit("\n", 1)[0] if "\n" in h[:half] else h[:half]
    if len(t) > half:
        t = t[-half:].split("\n", 1)[-1] if "\n" in t[-half:] else t[-half:]
    if not tail and len(text) > max_chars:
        t = text[-half:].split("\n", 1)[-1]
        h = text[:half].rsplit("\n", 1)[0]
    shown = h.count("\n") + t.count("\n") + 2
    skipped = max(total - shown, 0)
    note = f"… [{skipped} lines omitted] …" if skipped else "… [truncated] …"
    return f"{h.rstrip()}\n{note}\n{t.lstrip()}".strip("\n")


class JobRegistry:
    def __init__(self) -> None:
        self._jobs: dict[int, Job] = {}
        self._next = 1

    def all(self) -> list[Job]:
        return list(self._jobs.values())

    def get(self, job_id: int) -> Job | None:
        return self._jobs.get(int(job_id))

    async def start(self, command: str, *, cwd: str | None = None, label: str | None = None,
                    env: dict[str, str] | None = None) -> Job:
        running = [j for j in self._jobs.values() if j.running]
        if len(running) >= int(_cfg("shell.max_jobs", 8)):
            raise RuntimeError(f"{len(running)} background jobs are already running; stop one first")
        # forget old finished jobs
        finished = [j for j in self._jobs.values() if not j.running]
        for j in finished[:-20]:
            self._jobs.pop(j.id, None)
        env = env or login_env()
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", command, cwd=cwd, env=env,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, start_new_session=True,
        )
        job = Job(self._next, command, label or command[:60], proc)
        self._next += 1
        self._jobs[job.id] = job
        job.task = asyncio.create_task(self._pump(job))
        return job

    async def _pump(self, job: Job) -> None:
        try:
            while True:
                chunk = await job.proc.stdout.read(4096)
                if not chunk:
                    break
                job._add(chunk.decode("utf-8", "replace"))
            if job._partial:
                job._line(job._partial)
                job._partial = ""
            job.rc = await job.proc.wait()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("job %s reader failed", job.id)
            job.rc = job.rc if job.rc is not None else -1
        finally:
            job.finished = time.time()
            job.done.set()
            if job.announce and not job.stopped:
                _announce(job)

    async def stop(self, job_id: int, grace: float = 3.0) -> Job | None:
        job = self.get(job_id)
        if job is None or not job.running:
            return job
        job.stopped = True
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(job.proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                try:
                    job.proc.send_signal(sig)
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(job.done.wait(), grace)
                break
            except asyncio.TimeoutError:
                continue
        return job


JOBS = JobRegistry()


def _announce(job: Job) -> None:
    from incanta.core.events import BUS

    ok = job.rc == 0
    last = next((ln for ln in reversed(list(job.tail) or job.head) if ln.strip()), "")
    body = f"{job.label} {'finished' if ok else f'failed (exit {job.rc})'}"
    if not ok and last:
        body += f": {last[:160]}"
    BUS.emit("notify", title=f"Job {job.id} {'done' if ok else 'failed'}", body=body,
             urgency="normal" if ok else "critical")
    BUS.emit("job_finished", **job.describe())


# ---------------------------------------------------------------------------
# run()
# ---------------------------------------------------------------------------

@dataclass
class ShellResult:
    ok: bool
    output: str = ""
    rc: int | None = None
    job_id: int | None = None
    running: bool = False
    assessment: Assessment | None = None
    trashed: list[str] = field(default_factory=list)
    message: str = ""

    def __str__(self) -> str:
        if self.message:
            head = self.message
        elif self.running:
            head = f"Still running as background job {self.job_id}; I'll tell you when it finishes."
        elif self.ok:
            head = "Done." if self.output else "Done, no output."
        else:
            head = f"The command failed with exit code {self.rc}."
        return f"{head}\n{self.output}".strip() if self.output else head

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "rc": self.rc, "job_id": self.job_id, "running": self.running,
                "risk": self.assessment.risk.name if self.assessment else None,
                "trashed": self.trashed}


def _rm_trash_plan(command: str, cwd: str | None) -> list[str] | None:
    """If ``command`` is a plain ``rm`` of user files, return the paths to trash."""
    if not _cfg("shell.trash_rm", True):
        return None
    if any(ch in command for ch in ";&|`$<>\n(){}"):
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if argv[:1] == ["command"]:
        argv = argv[1:]
    if not argv or os.path.basename(argv[0].lstrip("\\")) != "rm":
        return None
    flags, ops, end = set(), [], False
    for x in argv[1:]:
        if not end and x == "--":
            end = True
        elif not end and x.startswith("--"):
            if x not in {"--recursive", "--force", "--verbose", "--dir"}:
                return None
            flags.add(x)
        elif not end and x.startswith("-") and x != "-":
            if not set(x[1:]) <= set("rRfivdI"):
                return None
            flags |= set(x[1:])
        else:
            ops.append(x)
    if not ops:
        return None
    recursive = bool(flags & {"r", "R", "--recursive"})
    base = cwd or os.getcwd()
    home = _home()
    paths: list[str] = []
    for op in ops:
        p = _expand(op, base)
        matches = sorted(_glob.glob(p)) if _glob.has_magic(p) else [p]
        if not matches:
            return None
        for m in matches:
            m = os.path.normpath(m)
            if not os.path.lexists(m):
                if flags & {"f", "--force"}:
                    continue
                return None
            if is_critical_path(m) or m in {home, "/tmp"}:
                return None
            if not (m.startswith(home + "/") or m.startswith("/tmp/")):
                return None
            if os.path.isdir(m) and not os.path.islink(m) and not recursive:
                return None
            paths.append(m)
    return paths or None


async def run(command: str, ctx: Any, timeout: float | None = None, cwd: str | None = None, *,
              background: bool | None = None, label: str | None = None) -> ShellResult:
    """Classify, confirm, then run ``command`` with bash. See module docstring."""
    command = (command or "").strip()
    if not command:
        return ShellResult(ok=False, message="No command given.")
    cwd = str(Path(cwd).expanduser()) if cwd else None
    a = classify(command, cwd=cwd)

    plan = _rm_trash_plan(command, cwd)
    if plan:
        names = ", ".join(os.path.basename(p) for p in plan[:5]) + (f" and {len(plan) - 5} more" if len(plan) > 5 else "")
        await ctx.require(MEDIUM, f"move {names} to the trash (instead of `{command}`)", tool="run_command")
        if ctx.dry_run:
            return ShellResult(ok=True, assessment=a, message=f"[dry-run] would move {names} to the trash.")
        from incanta.safety import trash as _trash

        items = await asyncio.to_thread(_trash.trash, plan, True)
        return ShellResult(ok=True, assessment=a, trashed=[i.original for i in items],
                           message=f"Moved {len(items)} item{'s' * (len(items) != 1)} to the trash "
                                   f"instead of deleting; say 'undo' to restore.")

    desc = f"run `{command}`"
    if a.reasons:
        desc += " — " + "; ".join(a.reasons[:4])
    if a.needs_sudo and not _cfg("shell.allow_sudo", True):
        raise PermissionDenied("sudo is disabled in config (shell.allow_sudo = false)")
    await ctx.require(a.risk, desc, tool="run_command")
    if ctx.dry_run:
        return ShellResult(ok=True, assessment=a, message=f"[dry-run] would run `{command}` ({a.summary}).")

    env = login_env()
    final = rewrite_privileged(command, env) if a.needs_sudo else command
    timeout = float(timeout if timeout is not None else _cfg("shell.timeout", 30))
    if background is None:
        background = bool(_cfg("shell.background_on_timeout", True))
    job = await JOBS.start(final, cwd=cwd, label=label or command[:60], env=env)
    try:
        await asyncio.wait_for(asyncio.shield(job.done.wait()), timeout if timeout > 0 else None)
    except asyncio.TimeoutError:
        if background:
            job.announce = True
            return ShellResult(ok=True, running=True, job_id=job.id, assessment=a, output=job.output(1500),
                               message=f"Still running after {timeout:g}s; it's background job {job.id}. "
                                       f"I'll tell you when it finishes.")
        await JOBS.stop(job.id)
        return ShellResult(ok=False, rc=job.rc, assessment=a, output=job.output(),
                           message=f"Timed out after {timeout:g}s and was stopped.")
    return ShellResult(ok=job.rc == 0, rc=job.rc, assessment=a, output=job.output())


async def execute(command: str, *, timeout: float = 30, cwd: str | None = None, label: str | None = None,
                  background: bool = True) -> ShellResult:
    """Run an already-confirmed command (used by backends after their own ctx.require)."""
    env = login_env()
    final = rewrite_privileged(command, env)
    job = await JOBS.start(final, cwd=cwd, label=label or command[:60], env=env)
    try:
        await asyncio.wait_for(asyncio.shield(job.done.wait()), timeout)
    except asyncio.TimeoutError:
        if background:
            job.announce = True
            return ShellResult(ok=True, running=True, job_id=job.id, output=job.output(1000),
                               message=f"{job.label} is still running as background job {job.id}; "
                                       f"I'll tell you when it finishes.")
        await JOBS.stop(job.id)
        return ShellResult(ok=False, rc=job.rc, output=job.output(), message=f"{job.label} timed out.")
    return ShellResult(ok=job.rc == 0, rc=job.rc, output=job.output())


__all__ = ["Assessment", "classify", "run", "execute", "JOBS", "Job", "ShellResult", "login_env",
           "is_system_path", "is_critical_path", "format_output", "rewrite_privileged"]
