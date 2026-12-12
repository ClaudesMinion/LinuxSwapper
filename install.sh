#!/bin/sh
# Per-user install: no sudo. Links the app into ~/.local/bin and adds a menu entry.
set -e
here=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications"
ln -sf "$here/dllswapper" "$HOME/.local/bin/dllswapper"
cp "$here/dllswapper.desktop" "$HOME/.local/share/applications/dllswapper.desktop"
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
echo "Installed: run 'dllswapper' or find 'Upscaler DLL Swapper' in your app menu."
