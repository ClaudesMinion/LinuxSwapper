#!/bin/sh
# Per-user install: no sudo. Links the app into ~/.local/bin and adds a menu entry.
set -e
here=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications"
ln -sf "$here/dllswapper" "$HOME/.local/bin/dllswapper"
mkdir -p "$HOME/.local/share/icons/hicolor/scalable/apps"
cp "$here/linuxswapper.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/linuxswapper.svg"
rm -f "$HOME/.local/share/applications/dllswapper.desktop"
cp "$here/linuxswapper.desktop" "$HOME/.local/share/applications/linuxswapper.desktop"
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
echo "Installed: run 'dllswapper' or find 'LinuxSwapper' in your app menu."
