#!/usr/bin/env bash
# Incanta installer: voice-controlled AI operator for the Linux desktop.
#
#   curl -fsSL https://raw.githubusercontent.com/Aerex0/Incanta/main/install.sh | bash
#   ./install.sh [--yes] [--dry-run] [--no-system] [--no-voice] [--service] [--repo PATH]
#
# Safe to run again: every step checks before it changes anything.
set -euo pipefail

REPO_URL="${INCANTA_REPO_URL:-https://github.com/Aerex0/Incanta.git}"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/incanta"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/incanta"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
AUTOSTART_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"

YES=0
DRY=0
SYSTEM=1
VOICE=1
SERVICE=0
REPO=""

# ---------------------------------------------------------------- output
if [[ -t 1 ]]; then
  B=$'\033[1m'; D=$'\033[2m'; R=$'\033[31m'; G=$'\033[32m'; Y=$'\033[33m'; M=$'\033[35m'; C=$'\033[36m'; N=$'\033[0m'
else
  B=""; D=""; R=""; G=""; Y=""; M=""; C=""; N=""
fi
step() { printf '\n%s==>%s %s%s%s\n' "$M" "$N" "$B" "$*" "$N"; }
ok()   { printf '  %s✔%s %s\n' "$G" "$N" "$*"; }
warn() { printf '  %s!%s %s\n' "$Y" "$N" "$*"; }
die()  { printf '%s✘ %s%s\n' "$R" "$*" "$N" >&2; exit 1; }
info() { printf '  %s%s%s\n' "$D" "$*" "$N"; }

usage() {
  cat <<EOF
Incanta installer

Options:
  -y, --yes        accept the default answer to every question (non-interactive)
  -n, --dry-run    print what would be done, change nothing
      --no-system  skip distro packages (ydotool, grim, ...)
      --no-voice   install without the voice extras (text/dashboard only)
      --service    start Incanta and the overlay on login (systemd --user + autostart)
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
    --service) SERVICE=1 ;;
    --repo) shift; REPO="${1:-}" ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
  shift
done

# Run (or just print) a command.
run() {
  if [[ $DRY -eq 1 ]]; then
    printf '  %s[dry-run]%s %s\n' "$C" "$N" "$*"
  else
    printf '  %s$ %s%s\n' "$D" "$*" "$N"
    "$@"
  fi
}

# Ask a yes/no question; reads from the terminal even when piped from curl.
ask() {
  local prompt="$1" default="${2:-y}" reply=""
  if [[ $YES -eq 1 || ! -r /dev/tty ]]; then [[ $default == y ]]; return; fi
  local hint="[Y/n]"; [[ $default == n ]] && hint="[y/N]"
  printf '  %s?%s %s %s ' "$C" "$N" "$prompt" "$hint" > /dev/tty
  read -r reply < /dev/tty || reply=""
  reply="${reply:-$default}"
  [[ $reply =~ ^[Yy] ]]
}

# Read a secret without echo. Prints the value on stdout.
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
  if [[ -z $SUDO && $EUID -ne 0 ]]; then warn "need root for: $*  (no sudo/doas found)"; return 1; fi
  if [[ -n $SUDO ]]; then run "$SUDO" "$@"; else run "$@"; fi
}

# ---------------------------------------------------------------- distro
detect_pm() {
  if have pacman; then echo pacman
  elif have apt-get; then echo apt
  elif have dnf; then echo dnf
  elif have zypper; then echo zypper
  else echo unknown
  fi
}

packages_for() {
  case "$1" in
    pacman) echo "ydotool wtype wl-clipboard grim slurp playerctl brightnessctl libnotify espeak-ng portaudio at-spi2-core gtk3 gtk-layer-shell python-gobject ffmpeg qrencode git" ;;
    apt)    echo "ydotool wtype wl-clipboard grim slurp playerctl brightnessctl libnotify-bin espeak-ng libportaudio2 at-spi2-core python3-gi gir1.2-gtk-3.0 gir1.2-atspi-2.0 gir1.2-gtklayershell-0.1 ffmpeg qrencode git curl" ;;
    dnf)    echo "ydotool wtype wl-clipboard grim slurp playerctl brightnessctl libnotify espeak-ng portaudio at-spi2-core python3-gobject gtk3 gtk-layer-shell ffmpeg-free qrencode git" ;;
    zypper) echo "ydotool wtype wl-clipboard grim slurp playerctl brightnessctl libnotify-tools espeak-ng portaudio at-spi2-core python3-gobject typelib-1_0-Gtk-3_0 typelib-1_0-GtkLayerShell-0_1 ffmpeg qrencode git" ;;
    *) echo "" ;;
  esac
}

is_installed() {
  case "$1" in
    pacman) pacman -Qq "$2" >/dev/null 2>&1 ;;
    apt)    dpkg -s "$2" >/dev/null 2>&1 ;;
    dnf|zypper) rpm -q "$2" >/dev/null 2>&1 ;;
    *) return 1 ;;
  esac
}

install_system() {
  local pm="$1" missing=() p
  step "System packages ($pm)"
  if [[ $pm == unknown ]]; then
    warn "unknown package manager; install these yourself: ydotool wl-clipboard grim slurp playerctl brightnessctl libnotify espeak-ng portaudio at-spi2-core gtk-layer-shell python-gobject ffmpeg"
    return
  fi
  for p in $(packages_for "$pm"); do
    is_installed "$pm" "$p" || missing+=("$p")
  done
  if [[ ${#missing[@]} -eq 0 ]]; then ok "all present"; return; fi
  info "missing: ${missing[*]}"
  if ! ask "Install ${#missing[@]} package(s) with $pm?" y; then warn "skipped; \`incanta doctor --fix\` shows them again"; return; fi
  case "$pm" in
    pacman) as_root pacman -S --needed --noconfirm "${missing[@]}" || warn "some packages failed (ydotool/wtype may be in the AUR on older setups)" ;;
    apt)    as_root apt-get update -qq || true
            # Install one by one so a package missing on an older release doesn't block the rest.
            for p in "${missing[@]}"; do as_root apt-get install -y -qq "$p" || warn "could not install $p"; done ;;
    dnf)    as_root dnf install -y --skip-unavailable "${missing[@]}" || as_root dnf install -y "${missing[@]}" || warn "some packages failed" ;;
    zypper) as_root zypper --non-interactive install "${missing[@]}" || warn "some packages failed" ;;
  esac
}

# ---------------------------------------------------------------- source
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
  step "Incanta source"
  if [[ -f $dir/pyproject.toml ]]; then
    ok "$dir"
    if [[ -d $dir/.git && $dir == "$DATA_DIR/src" ]]; then run git -C "$dir" pull --ff-only || warn "could not update; using the current checkout"; fi
    return
  fi
  have git || die "git is required to download Incanta"
  run mkdir -p "$(dirname "$dir")"
  run git clone --depth 1 "$REPO_URL" "$dir"
}

# ---------------------------------------------------------------- uv + incanta
install_uv() {
  step "uv (Python package manager)"
  if have uv; then ok "$(uv --version)"; return; fi
  if [[ -x $HOME/.local/bin/uv ]]; then export PATH="$HOME/.local/bin:$PATH"; ok "found in ~/.local/bin"; return; fi
  ask "Install uv from astral.sh?" y || die "uv is required (https://docs.astral.sh/uv/)"
  if [[ $DRY -eq 1 ]]; then run sh -c "curl -LsSf https://astral.sh/uv/install.sh | sh"; return; fi
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
  have uv || die "uv installed but not on PATH; open a new shell and re-run"
}

install_incanta() {
  local dir="$1" spec="$1"
  step "Incanta (uv tool install)"
  [[ $VOICE -eq 1 ]] && spec="${dir}[voice]"
  run uv tool install --force --python 3.12 "$spec"
  case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) warn "$HOME/.local/bin is not on PATH; run: uv tool update-shell" ;;
  esac
}

# ---------------------------------------------------------------- input
setup_input() {
  step "Keyboard & mouse control (ydotool)"
  if [[ ${XDG_SESSION_TYPE:-} == x11 ]]; then ok "X11 session: xdotool is used, nothing to set up"; return; fi
  if ! have ydotool; then warn "ydotool not installed; Incanta cannot type or click on Wayland"; return; fi

  if [[ " $(id -nG "$USER") " != *" input "* ]]; then
    if ask "Add $USER to the 'input' group (needed for /dev/uinput)?" y; then
      as_root usermod -aG input "$USER" && warn "log out and back in for the group to apply"
    fi
  else
    ok "$USER is in the input group"
  fi

  local rule=/etc/udev/rules.d/80-incanta-uinput.rules
  if [[ ! -f $rule ]] && ! grep -rqs 'KERNEL=="uinput"' /etc/udev/rules.d /usr/lib/udev/rules.d 2>/dev/null; then
    if ask "Install a udev rule so the input group can use /dev/uinput?" y; then
      if [[ $DRY -eq 1 ]]; then
        run "$SUDO" tee "$rule" "<<< KERNEL==\"uinput\", GROUP=\"input\", MODE=\"0660\", OPTIONS+=\"static_node=uinput\""
      else
        printf 'KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"\n' | $SUDO tee "$rule" >/dev/null
      fi
      as_root udevadm control --reload-rules || true
      as_root udevadm trigger --name-match=uinput || true
    fi
  else
    ok "uinput udev rule present"
  fi

  if systemctl --user cat ydotool.service >/dev/null 2>&1; then
    ok "ydotool.service available"
  else
    local ydotoold
    ydotoold="$(command -v ydotoold || true)"
    if [[ -z $ydotoold ]]; then warn "ydotoold not found (old ydotool?); typing may not work"; return; fi
    run mkdir -p "$SYSTEMD_USER_DIR"
    if [[ $DRY -eq 1 ]]; then
      run "write $SYSTEMD_USER_DIR/ydotool.service (ExecStart=$ydotoold)"
    else
      cat > "$SYSTEMD_USER_DIR/ydotool.service" <<EOF
[Unit]
Description=ydotoold (virtual input for Incanta)

[Service]
ExecStart=$ydotoold
Restart=on-failure

[Install]
WantedBy=default.target
EOF
    fi
    run systemctl --user daemon-reload
  fi
  if systemctl --user is-active --quiet ydotool.service 2>/dev/null; then
    ok "ydotool.service running"
  else
    run systemctl --user enable --now ydotool.service || warn "ydotool.service failed to start (re-login after joining the input group)"
  fi
}

# ---------------------------------------------------------------- a11y
setup_a11y() {
  step "Accessibility (AT-SPI): lets Incanta press buttons by name"
  if have gsettings; then
    if [[ $(gsettings get org.gnome.desktop.interface toolkit-accessibility 2>/dev/null || echo "") == "true" ]]; then
      ok "toolkit-accessibility already on"
    else
      run gsettings set org.gnome.desktop.interface toolkit-accessibility true || warn "could not set toolkit-accessibility"
    fi
  else
    warn "gsettings not found; GTK apps may not expose their UI tree"
  fi
  local envd="${XDG_CONFIG_HOME:-$HOME/.config}/environment.d"
  if grep -qs QT_LINUX_ACCESSIBILITY_ALWAYS_ON "$envd"/*.conf 2>/dev/null; then
    ok "Qt accessibility enabled"
  elif ask "Enable accessibility for Qt apps (environment.d, applies after re-login)?" y; then
    run mkdir -p "$envd"
    if [[ $DRY -eq 1 ]]; then
      run "append QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 to $envd/incanta.conf"
    else
      printf 'QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1\n' >> "$envd/incanta.conf"
    fi
  fi
}

# ---------------------------------------------------------------- config
write_config() {
  local dir="$1" cfg="$CONFIG_DIR/config.toml"
  step "Configuration"
  run mkdir -p "$CONFIG_DIR"
  if [[ -f $cfg ]]; then ok "keeping $cfg"; else
    if [[ -f $dir/config.example.toml ]]; then
      run cp "$dir/config.example.toml" "$cfg"
    elif [[ $DRY -eq 1 ]]; then
      run "write default $cfg"
    else
      cat > "$cfg" <<'EOF'
# Incanta configuration. Every key is optional; see config.example.toml in the repo.
[llm]
provider = "auto"      # auto: OpenCode Zen if OPENCODE_API_KEY, else OpenRouter (free models), else Ollama

[safety]
mode = "normal"        # careful | normal | trusted

[ui]
port = 7777

[ui.overlay]
corner = "top-right"
EOF
    fi
    [[ $DRY -eq 1 ]] || ok "created $cfg"
  fi

  local envf="$CONFIG_DIR/.env"
  if [[ $DRY -eq 0 ]]; then touch "$envf"; chmod 600 "$envf"; fi
  if grep -qsE '^(OPENROUTER_API_KEY|OPENCODE_API_KEY)=.' "$envf"; then
    ok "API key already in $envf"
    return
  fi
  info "Incanta runs on free models: OpenRouter (:free) or OpenCode Zen. Keys stay in $envf (mode 600)."
  info "Leave blank to skip and use a local Ollama model."
  local key
  key="$(ask_secret "OPENROUTER_API_KEY (https://openrouter.ai/keys):")"
  if [[ -n $key ]]; then
    if [[ $DRY -eq 1 ]]; then run "append OPENROUTER_API_KEY=*** to $envf"; else printf 'OPENROUTER_API_KEY=%s\n' "$key" >> "$envf"; fi
    ok "saved OPENROUTER_API_KEY"
  fi
  key="$(ask_secret "OPENCODE_API_KEY (https://opencode.ai/zen):")"
  if [[ -n $key ]]; then
    if [[ $DRY -eq 1 ]]; then run "append OPENCODE_API_KEY=*** to $envf"; else printf 'OPENCODE_API_KEY=%s\n' "$key" >> "$envf"; fi
    ok "saved OPENCODE_API_KEY"
  fi
}

# ---------------------------------------------------------------- service
setup_service() {
  local dir="$1"
  if [[ $SERVICE -eq 0 ]]; then
    ask "Start Incanta automatically when you log in?" n || return 0
  fi
  step "Autostart"
  run mkdir -p "$SYSTEMD_USER_DIR" "$AUTOSTART_DIR"
  if [[ -f $dir/packaging/incanta.service ]]; then
    run cp "$dir/packaging/incanta.service" "$SYSTEMD_USER_DIR/incanta.service"
    run systemctl --user daemon-reload
    run systemctl --user enable incanta.service
    ok "incanta.service enabled (starts with your graphical session)"
  fi
  if [[ -f $dir/packaging/incanta-overlay.desktop ]]; then
    run cp "$dir/packaging/incanta-overlay.desktop" "$AUTOSTART_DIR/incanta-overlay.desktop"
    ok "overlay autostart installed"
  fi
}

# ---------------------------------------------------------------- main
main() {
  printf '%s\n' "${M}${B}   ●  Incanta${N}${D}  — talk to your Linux desktop${N}"
  [[ $DRY -eq 1 ]] && warn "dry run: nothing will be changed"
  [[ $(uname -s) == Linux ]] || die "Incanta runs on Linux only"

  local pm dir
  pm="$(detect_pm)"
  # shellcheck disable=SC1091
  info "distro: $(. /etc/os-release 2>/dev/null && echo "${PRETTY_NAME:-unknown}") · package manager: $pm · session: ${XDG_SESSION_TYPE:-unknown} · desktop: ${XDG_CURRENT_DESKTOP:-unknown}"

  [[ $SYSTEM -eq 1 ]] && install_system "$pm"
  dir="$(find_repo)"
  fetch_source "$dir"
  install_uv
  install_incanta "$dir"
  [[ $SYSTEM -eq 1 ]] && setup_input
  setup_a11y
  write_config "$dir"
  setup_service "$dir"

  step "Health check"
  if [[ $DRY -eq 1 ]]; then
    run incanta doctor
  elif have incanta; then
    incanta doctor || true
  elif [[ -x $HOME/.local/bin/incanta ]]; then
    "$HOME/.local/bin/incanta" doctor || true
  else
    warn "incanta is not on PATH yet; open a new shell and run: incanta doctor"
  fi

  printf '\n%s\n' "${G}${B}Done.${N} Try:"
  printf '  %sincanta run%s          voice assistant (say "Hey Incanta")\n' "$C" "$N"
  printf '  %sincanta serve%s        dashboard at http://127.0.0.1:7777 (add --lan for your phone)\n' "$C" "$N"
  printf '  %sincanta overlay%s      floating orb\n' "$C" "$N"
  printf '  %sincanta do "..."%s     one-off command\n' "$C" "$N"
}

main
