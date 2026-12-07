#!/usr/bin/env bash
# device-setup.sh — Configure the writerdeck to launch Folio on boot.
# Run this after app-setup.sh has completed and the device has rebooted.

set -e
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== Journal Device Setup ==="
echo ""

# Append auto-launch block to ~/.bashrc (idempotent)
BASHRC_MARKER="# Auto-launch on TTY1 (physical console)"
if grep -qF "$BASHRC_MARKER" ~/.bashrc; then
    echo "  ~/.bashrc: already configured, skipping."
else
    echo "  Configuring ~/.bashrc auto-launch..."
    echo "" >> ~/.bashrc
    cat "${SCRIPT_DIR}/support/bashrc" >> ~/.bashrc
fi

# Install start-deck.sh with the correct repo path substituted in.
#
# The existing file holds the deck's screen rotation, and the template's
# default is none -- so overwriting it blindly turned every rotated deck
# sideways, with nothing to say why. Carry the rotation over (from the
# DECK_ROTATE_* settings, or from a hand-written wlr-randr line in an
# older file) and keep a dated backup of whatever was there.
echo "  Installing ~/start-deck.sh..."
rot_output=""
rot_transform=""
if [ -f ~/start-deck.sh ]; then
    backup=~/start-deck.sh.bak-$(date +%Y%m%d-%H%M%S)
    cp ~/start-deck.sh "$backup"
    echo "    previous file kept as $backup"
    # DECK_ROTATE_OUTPUT="HDMI-A-1" or DECK_ROTATE_OUTPUT="${DECK_ROTATE_OUTPUT:-HDMI-A-1}"
    val() {
        sed -n "s/^$1=\"\(.*\)\"[[:space:]]*\$/\1/p" ~/start-deck.sh | tail -1 \
            | sed 's/^\${[A-Z_]*:-\(.*\)}$/\1/'
    }
    rot_output="$(val DECK_ROTATE_OUTPUT)"
    rot_transform="$(val DECK_ROTATE_TRANSFORM)"
    if [ -z "$rot_output" ]; then
        # Older files rotated with a literal wlr-randr command.
        line="$(grep -E '^[[:space:]]*wlr-randr .*--output [^ $"]+.*--transform [^ $"]+' ~/start-deck.sh | tail -1)"
        if [ -n "$line" ]; then
            rot_output="$(printf '%s\n' "$line" | sed -n 's/.*--output \([^ ]*\).*/\1/p')"
            rot_transform="$(printf '%s\n' "$line" | sed -n 's/.*--transform \([^ ]*\).*/\1/p')"
        fi
    fi
fi
sed "s|/path/to/journal|${SCRIPT_DIR}|g" \
    "${SCRIPT_DIR}/support/start-deck.sh" > ~/start-deck.sh
if [ -n "$rot_output" ]; then
    sed -i.tmp \
        -e "s|^DECK_ROTATE_OUTPUT=.*|DECK_ROTATE_OUTPUT=\"\${DECK_ROTATE_OUTPUT:-${rot_output}}\"|" \
        -e "s|^DECK_ROTATE_TRANSFORM=.*|DECK_ROTATE_TRANSFORM=\"\${DECK_ROTATE_TRANSFORM:-${rot_transform:-90}}\"|" \
        ~/start-deck.sh
    rm -f ~/start-deck.sh.tmp
    echo "    kept screen rotation: ${rot_output}, transform ${rot_transform:-90}"
else
    echo "    no screen rotation set (edit DECK_ROTATE_* in ~/start-deck.sh for a portrait panel)"
fi
chmod +x ~/start-deck.sh

# Install foot terminal config
echo "  Installing foot terminal config..."
mkdir -p ~/.config/foot
cp "${SCRIPT_DIR}/support/foot.ini" ~/.config/foot/foot.ini

# ── Boot tuning (optional, idempotent, needs sudo) ───────────────────
# A writerdeck doesn't need the network up before it starts writing.
# These two changes cut ~20s off boot-to-Journal on a Pi and no-op
# cleanly on images that lack the relevant bits.
echo "  Tuning boot for a faster start to Journal..."

# 1. cloud-init: provisioning overhead a deck never uses. Disable via the
#    reversible flag, NOT a purge -- a purge can strand a deck whose Wi-Fi
#    config is cloud-init/netplan-managed.
if [ -d /etc/cloud ] && [ ! -e /etc/cloud/cloud-init.disabled ]; then
    echo "    - disabling cloud-init (undo: sudo rm /etc/cloud/cloud-init.disabled)"
    sudo touch /etc/cloud/cloud-init.disabled || echo "      (skipped: needs sudo)"
fi

# 2. Stop logins -- and the tty1 autologin that launches Journal -- from
#    waiting on network.target. Journal then starts ~15s sooner; Wi-Fi and
#    Syncthing come up in the background. A full-unit override in /etc is
#    required because After= can't be reset from a drop-in.
_us_vendor=/usr/lib/systemd/system/systemd-user-sessions.service
_us_local=/etc/systemd/system/systemd-user-sessions.service
if [ ! -e "$_us_local" ] && grep -qE '^After=.*network\.target' "$_us_vendor" 2>/dev/null; then
    echo "    - removing the network.target wait from systemd-user-sessions"
    if sudo cp "$_us_vendor" "$_us_local"; then
        sudo sed -i '/^After=/ s/ *network\.target//' "$_us_local"
        sudo systemctl daemon-reload || true
    else
        echo "      (skipped: needs sudo)"
    fi
fi

echo ""
echo "Done. Reboot and Journal will launch automatically on TTY1."
