# LinuxSwapper

Swap the DLSS, FSR and XeSS DLLs in your Linux (Proton) games for newer versions, e.g. FSR 4.1.2 or DLSS 310.9.16.
The game's originals are kept beside each DLL so you can restore them.

**AppImage** (no Python or Qt needed): download `LinuxSwapper-<version>-x86_64.AppImage` from the Releases page, then

    chmod +x LinuxSwapper-*-x86_64.AppImage
    ./LinuxSwapper-*-x86_64.AppImage

**From source** (needs Python 3.10+ and PySide6):

    ./install.sh             # per user: ~/.local/bin/dllswapper + menu entry
    dllswapper               # your games as a grid of covers
    dllswapper /path/to/game # add that folder and open its swap window

The main window shows your games with their cover art: Steam and Heroic artwork, or the icon from the
game's .exe for folders you add. Badges show which upscalers each game ships, and a SWAPPED tag shows
games you have changed. **＋ Add game** (or dropping a folder on the window) adds any game folder.

Click a game to open its swap window. Each DLL gets a row showing what is installed now and the original. Its
compact dropdown lists every available version: newest marked ★, installed ✓, your custom DLLs ✎. It also has
*↺ Original* and *＋ Add custom DLL…*.
Pick versions and press **Apply**. **Pick newest for all** and **Restore all originals** do what they say.

## What it finds

Each row in a game's swap window is one of these, with its own version dropdown:

| DLL | Row |
|---|---|
| nvngx_dlss.dll / nvngx_dlssg.dll / nvngx_dlssd.dll | DLSS Super Resolution / Frame Generation / Ray Reconstruction |
| amd_fidelityfx_dx12.dll (FSR 3.1) or amd_fidelityfx_loader + upscaler_dx12.dll (FSR 4) | FSR Upscaler |
| amd_fidelityfx_framegeneration_dx12.dll | FSR Frame Generation |
| amd_fidelityfx_denoiser_dx12.dll | FSR Ray Regeneration |
| the _vk versions | FSR Upscaler / Frame Generation (Vulkan) |
| libxess.dll, libxess_dx11.dll, libxess_fg.dll, libxell.dll | XeSS, XeSS (DX11), XeSS Frame Generation, XeLL |

A row only appears when the game ships that DLL: adding a DLSS frame-gen DLL to a game without frame gen does
nothing. FSR 3.1 keeps frame generation inside its single DLL. Swapping the FSR Upscaler to 4.x adds a separate
frame-gen DLL, and from then on frame gen has its own row.

Games come from Steam (every library in `libraryfolders.vdf`, including Flatpak Steam), Heroic (Epic, GOG, Amazon) and folders added with **＋ Add game**.

## Where the DLLs come from

- **DLSS (SR / FG / RR), XeSS, FSR 3.1**: the public [DLSS Swapper manifest](https://github.com/beeradmoore/dlss-swapper-manifest-builder). Each zip is checked against the manifest's MD5.
- **FSR 4.x upscaler, frame gen and ray regeneration**: AMD's signed DLLs in the [FidelityFX SDK](https://github.com/GPUOpen-LibrariesAndSDKs/FidelityFX-SDK) repo, one entry per SDK 2.x release (upscaler 4.0.2 … 4.1.2, frame gen 3.1.5 … 4.0.2, ray regen 1.0.0 … 1.2.1). Each file is checked against the size GitHub reports.
- **Custom DLLs**: your own modified or unofficial builds. Add them with **Custom DLLs** in the main window, or **＋ Add custom DLL…** in any dropdown. They are kept in `~/.local/share/dllswapper/custom/` and listed at the top of the matching dropdown, marked ✎. The file name decides which row they belong to.

Downloads go to a temporary folder and are deleted after the swap. Only the catalogue lists are cached (`~/.cache/dllswapper/`, one day). **Refresh catalogue** fetches them again.

## How a swap works

- **The original is saved once.** The first swap copies the game's own DLL to `<name>.original-<version>` beside it, e.g. `nvngx_dlss.dll.original-310.9.16.0`. Its version appears in the game's swap window under *Originals saved in the game folder*, on each row, and in `.dllswap.json`.
- **Versions in between are not kept.** Swapping again simply overwrites the version you installed before: it is not backed up and leaves nothing behind.
- **↺ Original** in a row's dropdown, or **Restore all originals**, puts the saved originals back. It also deletes any DLLs that a swap added and the game never had.
- **Game updates.** If the game updates a DLL, the next swap treats the updated file as the new original and replaces the old saved copy.
- **FSR 3.1 → FSR 4.x.** AMD's SDK 2 loader is interface-compatible with the old `amd_fidelityfx_dx12.dll`. It goes in under that name, with the upscaler and frame-gen DLLs beside it. Going back to a 3.1 DLL removes those added DLLs again.
- **Steam's *Verify integrity of game files*** also restores the game's own DLLs.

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

## Building the AppImage

    packaging/build-appimage.sh

This bundles a standalone Python (python-build-standalone) and PySide6 into `dist/LinuxSwapper-<version>-x86_64.AppImage`.
The version comes from `VERSION`.

## License

GPL-3.0, see `LICENSE`. The downloaded DLLs belong to their owners (NVIDIA, AMD, Intel) and are not part of this project.
