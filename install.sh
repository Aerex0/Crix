#!/usr/bin/env bash
# Incanta installer.
#
#   curl -fsSL https://raw.githubusercontent.com/Aerex0/Incanta/main/install.sh | bash
#   ./install.sh [--yes] [--dry-run] [--no-system] [--no-voice] [--repo PATH]
#
# Safe to run again: every step checks before it changes anything.
set -euo pipefail

REPO_URL="${INCANTA_REPO_URL:-https://github.com/Aerex0/Incanta.git}"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/incanta"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/incanta"
FONT_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/fonts"
FONT_URL="https://github.com/google/fonts/raw/main/ofl/rubik/Rubik%5Bwght%5D.ttf"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
INCANTA="$HOME/.local/bin/incanta"

YES=0
DRY=0
SYSTEM=1
VOICE=1
REPO=""
LOGOUT_NEEDED=0
HOTKEYS_DONE=0

if [[ -t 1 ]]; then
  B=$'\033[1m'; D=$'\033[2m'; R=$'\033[31m'; G=$'\033[32m'; Y=$'\033[33m'; M=$'\033[35m'; C=$'\033[36m'; N=$'\033[0m'
else
  B=""; D=""; R=""; G=""; Y=""; M=""; C=""; N=""
fi
step() { printf '\n%s==>%s %s%s%s\n' "$M" "$N" "$B" "$*" "$N"; }
ok()   { printf '  %s✔%s %s\n' "$G" "$N" "$*"; }
warn() { printf '  %s!%s %s\n' "$Y" "$N" "$*"; }
die()  { printf '%s✘ %s%s\n' "$R" "$*" "$N" >&2; exit 1; }

usage() {
  cat <<EOF
Incanta installer

Options:
  -y, --yes        accept the default answer to every question
  -n, --dry-run    print what would be done, change nothing
      --no-system  skip distro packages
      --no-voice   install without speech (type to the orb instead)
      --repo PATH  install from this checkout instead of cloning
  -h, --help       show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -y|--yes) YES=1 ;;
    -n|--dry-run) DRY=1 ;;
    --no-system) SYSTEM=0 ;;
    --no-voice) VOICE=0 ;;
    --repo) shift; REPO="${1:-}" ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
  shift
done

run() {
  if [[ $DRY -eq 1 ]]; then
    printf '  %s[dry-run]%s %s\n' "$C" "$N" "$*"
  else
    printf '  %s$ %s%s\n' "$D" "$*" "$N"
    "$@"
  fi
}

# Reads from the terminal, so it works when piped from curl.
ask() {
  local prompt="$1" default="${2:-y}" reply=""
  if [[ $YES -eq 1 || ! -r /dev/tty ]]; then [[ $default == y ]]; return; fi
  local hint="[Y/n]"; [[ $default == n ]] && hint="[y/N]"
  printf '  %s?%s %s %s ' "$C" "$N" "$prompt" "$hint" > /dev/tty
  read -r reply < /dev/tty || reply=""
  [[ ${reply:-$default} =~ ^[Yy] ]]
}

ask_secret() {
  local prompt="$1" reply=""
  if [[ $YES -eq 1 || ! -r /dev/tty ]]; then return 0; fi
  printf '  %s?%s %s ' "$C" "$N" "$prompt" > /dev/tty
  read -rs reply < /dev/tty || reply=""
  printf '\n' > /dev/tty
  printf '%s' "$reply"
}

have() { command -v "$1" >/dev/null 2>&1; }

SUDO=""
if [[ $EUID -ne 0 ]]; then
  if have sudo; then SUDO="sudo"; elif have doas; then SUDO="doas"; fi
fi
as_root() {
  if [[ -z $SUDO && $EUID -ne 0 ]]; then warn "need root for: $* (no sudo or doas found)"; return 1; fi
  run ${SUDO:+"$SUDO"} "$@"
}

# ---------------------------------------------------------------- packages
detect_pm() {
  if have pacman; then echo pacman
  elif have apt-get; then echo apt
  elif have dnf; then echo dnf
  elif have zypper; then echo zypper
  else echo unknown
  fi
}

packages_for() {
  local input
  if [[ ${XDG_SESSION_TYPE:-} == x11 ]]; then input="xdotool"; else input="ydotool wtype wl-clipboard grim slurp"; fi
  case "$1" in
    pacman) echo "git $input playerctl brightnessctl libnotify espeak-ng portaudio at-spi2-core gtk3 gtk-layer-shell python-gobject" ;;
    apt)    echo "git curl $input playerctl brightnessctl libnotify-bin espeak-ng libportaudio2 at-spi2-core python3-gi gir1.2-gtk-3.0 gir1.2-atspi-2.0 gir1.2-gtklayershell-0.1" ;;
    dnf)    echo "git $input playerctl brightnessctl libnotify espeak-ng portaudio at-spi2-core python3-gobject gtk3 gtk-layer-shell" ;;
    zypper) echo "git $input playerctl brightnessctl libnotify-tools espeak-ng portaudio at-spi2-core python3-gobject typelib-1_0-Gtk-3_0 typelib-1_0-GtkLayerShell-0_1" ;;
  esac
}

is_installed() {
  case "$1" in
    pacman) pacman -Qq "$2" >/dev/null 2>&1 ;;
    apt)    dpkg -s "$2" >/dev/null 2>&1 ;;
    *)      rpm -q "$2" >/dev/null 2>&1 ;;
  esac
}

install_packages() {
  local pm missing=() p
  pm="$(detect_pm)"
  step "System packages"
  if [[ $pm == unknown ]]; then
    warn "unknown package manager; install these yourself: $(packages_for pacman)"
    return
  fi
  for p in $(packages_for "$pm"); do
    is_installed "$pm" "$p" || missing+=("$p")
  done
  if [[ ${#missing[@]} -eq 0 ]]; then ok "all present"; return; fi
  printf '  %smissing: %s%s\n' "$D" "${missing[*]}" "$N"
  ask "Install them with $pm?" y || { warn "skipped; \`incanta doctor\` lists them again"; return; }
  case "$pm" in
    pacman) as_root pacman -S --needed --noconfirm "${missing[@]}" || warn "some packages failed" ;;
    apt)    as_root apt-get update -qq || true
            for p in "${missing[@]}"; do as_root apt-get install -y -qq "$p" || warn "could not install $p"; done ;;
    dnf)    as_root dnf install -y --skip-unavailable "${missing[@]}" || warn "some packages failed" ;;
    zypper) as_root zypper --non-interactive install "${missing[@]}" || warn "some packages failed" ;;
  esac
}

# ---------------------------------------------------------------- incanta
find_repo() {
  if [[ -n $REPO ]]; then
    [[ -f $REPO/pyproject.toml ]] || die "--repo $REPO has no pyproject.toml"
    echo "$REPO"; return
  fi
  local here
  here="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
  if [[ -n $here && -f $here/pyproject.toml && -d $here/src/incanta ]]; then echo "$here"; return; fi
  echo "$DATA_DIR/src"
}

fetch_source() {
  local dir="$1"
  step "Incanta"
  if [[ -f $dir/pyproject.toml ]]; then
    if [[ -d $dir/.git && $dir == "$DATA_DIR/src" ]]; then run git -C "$dir" pull --ff-only -q || warn "could not update; using the current copy"; fi
    ok "source in $dir"
    return
  fi
  have git || die "git is required to download Incanta"
  run mkdir -p "$(dirname "$dir")"
  run git clone -q --depth 1 "$REPO_URL" "$dir"
}

install_uv() {
  if have uv; then return; fi
  if [[ -x $HOME/.local/bin/uv ]]; then export PATH="$HOME/.local/bin:$PATH"; return; fi
  ask "Incanta installs with uv (https://docs.astral.sh/uv). Install it?" y || die "uv is required"
  if [[ $DRY -eq 1 ]]; then run sh -c "curl -LsSf https://astral.sh/uv/install.sh | sh"; return; fi
  curl -LsSf https://astral.sh/uv/install.sh | sh -s -- -q
  export PATH="$HOME/.local/bin:$PATH"
  have uv || die "uv installed but not on PATH; open a new shell and run this again"
}

install_incanta() {
  local dir="$1" spec="$1" extras=()
  [[ $VOICE -eq 1 ]] && extras+=(voice)
  if [[ $VOICE -eq 1 ]] && have nvidia-smi && ask "Use your NVIDIA GPU for faster speech recognition (about 2 GB)?" y; then
    extras+=(gpu)
  fi
  if [[ ${#extras[@]} -gt 0 ]]; then spec="${dir}[$(IFS=,; echo "${extras[*]}")]"; fi
  run uv tool install -q --force --python 3.12 "$spec"
  ok "installed $INCANTA"
  case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) run uv tool update-shell -q || warn "add $HOME/.local/bin to your PATH" ;;
  esac
}

install_font() {
  if grep -qi rubik < <(fc-list 2>/dev/null); then return; fi
  run mkdir -p "$FONT_DIR"
  run curl -fsSL -o "$FONT_DIR/Rubik.ttf" "$FONT_URL" || { warn "could not download the Rubik font; the orb uses your default font"; return; }
  run fc-cache -f "$FONT_DIR" || true
  ok "Rubik font for the orb"
}

# ---------------------------------------------------------------- desktop access
setup_input() {
  step "Keyboard and mouse control"
  if [[ ${XDG_SESSION_TYPE:-} == x11 ]]; then ok "X11: uses xdotool, nothing to set up"; return; fi
  if ! have ydotool; then warn "ydotool is not installed; Incanta can't type or click until it is"; return; fi

  local rule=/etc/udev/rules.d/80-incanta-uinput.rules in_group=1 has_rule=1
  [[ " $(id -nG "$USER") " == *" input "* ]] || in_group=0
  if [[ ! -f $rule ]] && ! grep -rqs 'KERNEL=="uinput"' /etc/udev/rules.d /usr/lib/udev/rules.d; then has_rule=0; fi
  if [[ $in_group -eq 0 || $has_rule -eq 0 ]]; then
    if ask "Let Incanta type and click (adds you to the 'input' group)?" y; then
      [[ $in_group -eq 1 ]] || as_root usermod -aG input "$USER" || true
      if [[ $has_rule -eq 0 ]]; then
        if [[ $DRY -eq 1 ]]; then
          run "write $rule"
        else
          printf 'KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"\n' | ${SUDO:+"$SUDO"} tee "$rule" >/dev/null
        fi
        as_root udevadm control --reload-rules || true
        as_root udevadm trigger --name-match=uinput || true
      fi
      [[ $in_group -eq 1 ]] || { warn "log out and back in once so typing works: Linux only grants group memberships at login, so this session cannot type or click until then"; LOGOUT_NEEDED=1; }
    fi
  else
    ok "access to /dev/uinput"
  fi

  if ! systemctl --user cat ydotool.service >/dev/null 2>&1; then
    local ydotoold
    ydotoold="$(command -v ydotoold || true)"
    [[ -n $ydotoold ]] || { warn "ydotoold not found; typing may not work"; return; }
    run mkdir -p "$SYSTEMD_USER_DIR"
    if [[ $DRY -eq 1 ]]; then
      run "write $SYSTEMD_USER_DIR/ydotool.service"
    else
      printf '[Unit]\nDescription=ydotoold\n\n[Service]\nExecStart=%s\nRestart=on-failure\n\n[Install]\nWantedBy=default.target\n' \
        "$ydotoold" > "$SYSTEMD_USER_DIR/ydotool.service"
    fi
    run systemctl --user daemon-reload
  fi
  if systemctl --user is-active --quiet ydotool.service 2>/dev/null; then
    ok "ydotool running"
  else
    run systemctl --user enable --now -q ydotool.service || warn "ydotool will start after you log in again"
  fi
}

# Lets Incanta find buttons by name in GTK and Qt apps.
setup_accessibility() {
  if have gsettings && [[ $(gsettings get org.gnome.desktop.interface toolkit-accessibility 2>/dev/null) != "true" ]]; then
    run gsettings set org.gnome.desktop.interface toolkit-accessibility true || true
  fi
  local envd="${XDG_CONFIG_HOME:-$HOME/.config}/environment.d"
  if ! grep -qs QT_LINUX_ACCESSIBILITY_ALWAYS_ON "$envd"/*.conf; then
    run mkdir -p "$envd"
    if [[ $DRY -eq 1 ]]; then run "write $envd/incanta.conf"; else printf 'QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1\n' > "$envd/incanta.conf"; fi
  fi
  ok "app accessibility on"
}

# ---------------------------------------------------------------- settings
setup_config() {
  local dir="$1" cfg="$CONFIG_DIR/config.toml" envf="$CONFIG_DIR/.env" key
  step "Settings"
  run mkdir -p "$CONFIG_DIR"
  if [[ -f $cfg ]]; then ok "keeping $cfg"; else run cp "$dir/config.example.toml" "$cfg"; fi
  if [[ $DRY -eq 0 ]]; then touch "$envf"; chmod 600 "$envf"; fi
  if grep -qsE '^SARVAM_API_KEY=.' "$envf"; then ok "Sarvam key found"; return; fi
  printf '  %sIncanta thinks with Sarvam models. Get a key at https://dashboard.sarvam.ai%s\n' "$D" "$N"
  key="$(ask_secret "Paste your SARVAM_API_KEY (hidden, Enter to skip):")"
  if [[ -z $key ]]; then warn "no key yet: add SARVAM_API_KEY=... to $envf"; return; fi
  if [[ $DRY -eq 1 ]]; then run "save SARVAM_API_KEY to $envf"; else printf 'SARVAM_API_KEY=%s\n' "$key" >> "$envf"; fi
  ok "key saved to $envf (only you can read it)"
}

setup_service() {
  step "Start at login"
  if ! ask "Run Incanta in the background and start it every time you log in?" y; then
    warn "skipped; run \`incanta service install\` any time"
    return
  fi
  if [[ $VOICE -eq 1 ]]; then run "$INCANTA" service install; else run "$INCANTA" service install --no-mic; fi
}

download_voice_models() {
  [[ $VOICE -eq 1 ]] || return
  step "Voice models"
  run "$INCANTA" setup models || warn "voice models will download on first use instead; run \`incanta setup models\` when back online"
}

setup_hotkeys() {
  step "Hotkeys"
  ask "Set up hotkeys: hold Super+Space to talk, Super+Shift+Space for the text box?" y || { warn "skipped; run \`incanta setup hotkeys\` any time"; return; }
  if [[ $DRY -eq 1 ]]; then
    run "$INCANTA" setup hotkeys
  elif "$INCANTA" setup hotkeys; then
    HOTKEYS_DONE=1
  else
    warn "could not write those hotkeys for this desktop; the lines are printed above"
  fi
}

hotkey_tips() {
  [[ $HOTKEYS_DONE -eq 1 ]] && { printf '  Hotkeys are set: hold Super+Space to talk, Super+Shift+Space for the text box.\n'; return; }
  if [[ -z ${HYPRLAND_INSTANCE_SIGNATURE:-} ]]; then
    printf '  Set a push-to-talk key: run %sincanta setup hotkeys%s.\n' "$C" "$N"
    return
  fi
  printf '  Add these to your Hyprland config (or run %sincanta setup hotkeys%s):\n' "$C" "$N"
  printf '    %sbind  = SUPER, space, exec, incanta ptt start%s\n' "$C" "$N"
  printf '    %sbindr = SUPER, space, exec, incanta ptt stop%s\n' "$C" "$N"
  printf '    %sbind  = SUPER SHIFT, space, exec, incanta overlay --open-input%s\n' "$C" "$N"
}

main() {
  printf '%s\n' "${M}${B}   ●  Incanta${N}${D}  · talk to your Linux computer${N}"
  [[ $DRY -eq 1 ]] && warn "dry run: nothing will be changed"
  [[ $(uname -s) == Linux ]] || die "Incanta runs on Linux only"

  local dir
  [[ $SYSTEM -eq 1 ]] && install_packages
  dir="$(find_repo)"
  fetch_source "$dir"
  install_uv
  install_incanta "$dir"
  install_font
  [[ $SYSTEM -eq 1 ]] && setup_input
  setup_accessibility
  setup_config "$dir"
  download_voice_models
  setup_hotkeys
  setup_service

  step "Check"
  if [[ $DRY -eq 1 ]]; then run "$INCANTA" doctor --offline; else "$INCANTA" doctor --offline || true; fi

  printf '\n%s%sDone.%s The orb is at the top of your screen: hover to type, or hold your push-to-talk key.\n' "$G" "$B" "$N"
  if [[ $LOGOUT_NEEDED -eq 1 ]]; then
    printf '  %sOne thing first: log out and back in once. Linux grants the input group at login only,%s\n' "$Y" "$N"
    printf '  %suntil then Incanta cannot type or click.%s\n' "$Y" "$N"
  fi
  hotkey_tips
  printf '  Stop anything Incanta is doing with %sSuper+Escape%s.\n' "$C" "$N"
}

main
