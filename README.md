# Upscaler DLL Swapper

Swap the DLSS, FSR and XeSS DLLs in your Linux (Proton) games for newer versions, e.g. FSR 4.1.2 or DLSS 310.9.16.
The game's originals are kept beside each DLL so you can restore them.

    ./install.sh             # per user: ~/.local/bin/dllswapper + menu entry
    dllswapper               # your games as a grid of covers
    dllswapper /path/to/game # add that folder and open its swap window

The main window shows your games with their cover art: Steam and Heroic artwork, or the icon from the
game's .exe for folders you add. Badges show which upscalers each game ships, and a SWAPPED tag shows
games you have changed. **＋ Add game** (or dropping a folder on the window) adds any game folder.

Click a game to open its swap window. Each DLL gets a row with what is installed now, the original, and a
dropdown of every available version (newest marked ★), *Restore original*, or *Use a DLL file from disk…*.
Pick versions and press **Apply**. **Pick newest for all** and **Restore all originals** do what they say.

## What it finds

| DLL | Family |
|---|---|
| nvngx_dlss.dll / nvngx_dlssg.dll / nvngx_dlssd.dll | DLSS Super Resolution / Frame Gen / Ray Reconstruction |
| amd_fidelityfx_dx12.dll, amd_fidelityfx_vk.dll | FSR 3.1 (single DLL) |
| amd_fidelityfx_loader / upscaler / framegeneration_{dx12,vk}.dll | FSR 4.x (SDK 2 split DLLs) |
| libxess.dll, libxess_dx11.dll, libxess_fg.dll, libxell.dll | XeSS, XeSS FG, XeLL |

Games come from Steam (every library in `libraryfolders.vdf`, including Flatpak Steam), Heroic (Epic, GOG, Amazon) and folders added with **Add game folder…**.

## Where the downloads come from

- **DLSS, XeSS, FSR 3.1**: the public [DLSS Swapper manifest](https://github.com/beeradmoore/dlss-swapper-manifest-builder). Each zip is checked against the manifest's MD5.
- **FSR 4.x**: AMD's signed DLLs in the [FidelityFX SDK](https://github.com/GPUOpen-LibrariesAndSDKs/FidelityFX-SDK) repo, one entry per SDK 2.x release (4.0.2 … 4.1.2). Each file is checked against the size GitHub reports.

The catalogue is cached for a day in `~/.cache/dllswapper/` and the downloaded DLLs are kept there too. **Refresh catalogue** fetches it again.

## How a swap works

- The original is copied to `<name>.dllswap-orig`, and the new DLL goes in under the game's own file name.
- `.dllswap.json` in that folder records what was installed, by MD5. If the game updates its DLL later, the next swap takes the updated file as the new original.
- **FSR 3.1 → FSR 4.x**: AMD's SDK 2 loader is interface-compatible with the old `amd_fidelityfx_dx12.dll`. It goes in under that name, with `amd_fidelityfx_upscaler_dx12.dll` and `amd_fidelityfx_framegeneration_dx12.dll` beside it. Restore puts the old DLL back and removes the two extra files.
- **Restore** puts back the originals and deletes only files it added that are still unchanged.
- Steam's *Verify integrity of game files* also restores the game's own DLLs.

Avoid swapping in online games with anti-cheat: a changed DLL can be flagged.

## FSR 4 on Proton

On AMD GPUs, FSR 4 under Proton needs a Proton that supports it, such as Proton-CachyOS or GE-Proton. Useful launch options:

- `PROTON_FSR4_INDICATOR=1` shows an on-screen watermark of the FSR version in use.
- `PROTON_FSR4_UPGRADE=1` (or e.g. `=4.1.1`) makes Proton itself upgrade FSR 3.1 games to FSR 4.

## Command line

    python3 swapcore.py games
    python3 swapcore.py scan <folder>
    python3 swapcore.py catalogue [family] [--refresh]
    python3 swapcore.py swap <folder> <family> latest|<text in version>
    python3 swapcore.py restore <folder> [family]
