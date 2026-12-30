#!/usr/bin/env bash
# Install Slackwater for the current user.
#   ./install.sh               install or update
#   ./install.sh --yes         the same, without package manager prompts
#   ./install.sh --uninstall   remove the app (your stored sign-in stays in the keyring)
# NixOS users install the flake instead; see README.md.
set -euo pipefail

src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
data="${XDG_DATA_HOME:-$HOME/.local/share}"
prefix="$data/slackwater"
bin="$HOME/.local/bin/slackwater"
desktop="$data/applications/slackwater.desktop"
icon="$data/icons/hicolor/scalable/apps/slackwater.svg"
python=/usr/bin/python3

die() {
    echo "$*" >&2
    exit 1
}

as_root() {
    if ((EUID == 0)); then "$@"; else sudo "$@"; fi
}

family() {
    local id
    # shellcheck disable=SC1091
    . /etc/os-release
    for id in ${ID:-} ${ID_LIKE:-}; do
        case $id in
            nixos) echo nixos && return ;;
            debian | ubuntu) echo debian && return ;;
            fedora) echo fedora && return ;;
            arch) echo arch && return ;;
            opensuse* | suse) echo suse && return ;;
        esac
    done
    echo unknown
}

installed() {
    case $distro in
        debian) [[ $(dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null) == installed ]] ;;
        fedora | suse) rpm -q --whatprovides "$1" >/dev/null 2>&1 ;;
        arch) pacman -T "$1" >/dev/null 2>&1 ;;
    esac
}

install_packages() {
    local package missing=()
    for package in "$@"; do
        installed "$package" || missing+=("$package")
    done
    ((${#missing[@]})) || return 0
    echo "Installing system packages: ${missing[*]}"
    case $distro in
        debian)
            as_root apt-get update
            as_root apt-get install ${yes:+-y} "${missing[@]}"
            ;;
        fedora) as_root dnf install ${yes:+-y} "${missing[@]}" ;;
        arch) as_root pacman -S --needed ${yes:+--noconfirm} "${missing[@]}" ;;
        suse) as_root zypper ${yes:+--non-interactive} install "${missing[@]}" ;;
    esac
}

# The distro's PySide6 keeps the desktop's Qt style. PyPI's is the fallback.
system_pyside() {
    [[ -x $python ]] && "$python" -c '
import PySide6, PySide6.QtWidgets
raise SystemExit(PySide6.__version_info__[:2] < (6, 6))' 2>/dev/null
}

yes=""
case ${1:-} in
    "") ;;
    --yes) yes=1 ;;
    --uninstall)
        rm -rf "$prefix"
        rm -f "$bin" "$desktop" "$icon"
        echo "Slackwater removed. To delete the stored sign-in too, use Sign out in the app first."
        exit 0
        ;;
    *) die "Usage: $0 [--yes | --uninstall]" ;;
esac

[[ -z ${SUDO_USER:-} ]] || die "Run this without sudo. It asks for your password when it needs it."

distro=$(family)
case $distro in
    debian)
        install_packages python3 python3-venv libmpv2
        # Ubuntu 24.04 and Debian 12 have no PySide6 packages.
        if apt-cache show python3-pyside6.qtwidgets >/dev/null 2>&1; then
            install_packages python3-pyside6.qtwidgets python3-pyside6.qtgui \
                python3-pyside6.qtcore qt6-wayland qt6-svg-plugins
        else
            # Libraries that the PySide6 wheels from PyPI expect the system to have.
            install_packages libegl1 libgl1 libfontconfig1 libdbus-1-3 libxkbcommon-x11-0 \
                libxcb-cursor0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 \
                libxcb-render-util0 libxcb-shape0 libxcb-xinerama0 libwayland-cursor0 \
                libwayland-egl1
        fi
        ;;
    fedora) install_packages python3 python3-pyside6 mpv-libs ;;
    arch) install_packages python pyside6 mpv ;;
    suse) install_packages python3 python3-pip python3-pyside6 libmpv2 ;;
    nixos) die "On NixOS, install the flake instead. See the NixOS section of README.md." ;;
    *)
        echo "Unrecognized distribution. Continuing: you need Python 3.11 or newer with venv," >&2
        echo "and libmpv." >&2
        ;;
esac

[[ -x $python ]] || python=$(command -v python3) || die "Python 3 is missing."
"$python" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' ||
    die "Slackwater needs Python 3.11 or newer. $("$python" --version) is too old."

# Only the distro's PySide6 calls for seeing the system's Python packages.
skip=""
venv_options=()
if system_pyside; then
    skip=PySide6
    venv_options=(--system-site-packages)
fi
requirements=$("$python" - "$src/pyproject.toml" "$skip" <<'EOF'
import sys, tomllib

with open(sys.argv[1], "rb") as file:
    for requirement in tomllib.load(file)["project"]["dependencies"]:
        if not (sys.argv[2] and requirement.startswith(sys.argv[2])):
            print(requirement)
EOF
)
mapfile -t dependencies <<<"$requirements"

mkdir -p "$prefix" "$(dirname "$bin")" "$(dirname "$desktop")" "$(dirname "$icon")"
rm -rf "$prefix/app"
mkdir -p "$prefix/app"
cp -R "$src/slackwater" "$prefix/app/"
rm -rf "$prefix/app/slackwater/__pycache__"

# --clear rebuilds after a system upgrade has changed the Python version.
"$python" -m venv --clear "${venv_options[@]}" "$prefix/venv"
"$prefix/venv/bin/python" -m pip install --quiet "${dependencies[@]}"

cat >"$bin" <<EOF
#!/bin/sh
# -P keeps the current directory off Python's import path.
PYTHONPATH="$prefix/app" exec "$prefix/venv/bin/python" -P -m slackwater "\$@"
EOF
chmod +x "$bin"

cp "$src/data/slackwater.svg" "$icon"
# The launcher needs the full path: ~/.local/bin may not be on the desktop's PATH.
while IFS= read -r line; do
    [[ $line == Exec=* ]] && line="Exec=\"$bin\""
    printf '%s\n' "$line"
done <"$src/data/slackwater.desktop" >"$desktop"

echo "Installed. Start Slackwater from the application launcher, or run: $bin"
