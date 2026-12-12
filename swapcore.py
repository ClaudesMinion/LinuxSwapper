"""Core of the DLSS / FSR / XeSS DLL swapper: no GUI code here.

- reads the version resource of Windows DLLs (pure Python, no pefile)
- finds games in Steam and Heroic libraries, plus folders added by hand
- finds upscaler DLLs inside a game folder ("slots")
- builds a catalogue of downloadable versions:
    * DLSS, DLSS Frame Gen, DLSS Ray Reconstruction, XeSS, FSR 3.1: the public
      DLSS Swapper manifest (zip per DLL, md5 checked)
    * FSR 4.x: AMD's signed DLLs in the FidelityFX SDK repository (size checked)
- swaps DLLs in, keeping the game's original next to it as <name>.dllswap-orig,
  and restores them

Run `python3 swapcore.py --help` for a small command line front end.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

APP = "dllswapper"
CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / APP
CUSTOM = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / APP / "custom"
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP / "config.json"
USER_AGENT = "dll-swapper/1.0"

BACKUP_TAG = ".original-"   # nvngx_dlss.dll -> nvngx_dlss.dll.original-310.9.16.0
STATE_FILE = ".dllswap.json"

MANIFEST_URL = "https://raw.githubusercontent.com/beeradmoore/dlss-swapper-manifest-builder/main/manifest.json"
FFX_REPO = "GPUOpen-LibrariesAndSDKs/FidelityFX-SDK"
FFX_RAW = "https://raw.githubusercontent.com/" + FFX_REPO + "/{tag}/Kits/FidelityFX/signedbin/{name}"
CATALOGUE_MAX_AGE = 24 * 3600
# FSR Upscaling version of SDK releases whose notes do not name it in the usual heading.
FFX_KNOWN = {"v2.0.0": "4.0.2", "v2.1.0": "4.0.3", "v2.1.1": "4.0.3"}
# Frame gen / ray regen versions read from the DLLs of releases whose notes do not name them.
FFX_KNOWN_FG = {"v2.0.0": "3.1.5", "v2.1.0": "4.0.0", "v2.1.1": "4.0.0", "v2.2.0": "4.0.0"}
FFX_KNOWN_RR = {"v2.1.0": "1.0.0", "v2.1.1": "1.0.0"}


class SwapError(Exception):
    pass


# --------------------------------------------------------------------------
# DLL families
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Family:
    key: str
    label: str
    files: tuple  # lower-case file names that belong to this family


FAMILIES = [
    Family("dlss", "DLSS Super Resolution", ("nvngx_dlss.dll",)),
    Family("dlss_g", "DLSS Frame Generation", ("nvngx_dlssg.dll",)),
    Family("dlss_d", "DLSS Ray Reconstruction", ("nvngx_dlssd.dll",)),
    Family("fsr_dx12", "FSR Upscaler (DX12)", ("amd_fidelityfx_dx12.dll", "amd_fidelityfx_loader_dx12.dll",
                                               "amd_fidelityfx_upscaler_dx12.dll")),
    Family("fsr_fg_dx12", "FSR Frame Generation (DX12)", ("amd_fidelityfx_framegeneration_dx12.dll",)),
    Family("fsr_rr_dx12", "FSR Ray Regeneration (DX12)", ("amd_fidelityfx_denoiser_dx12.dll",)),
    Family("fsr_vk", "FSR Upscaler (Vulkan)", ("amd_fidelityfx_vk.dll", "amd_fidelityfx_loader_vk.dll",
                                               "amd_fidelityfx_upscaler_vk.dll")),
    Family("fsr_fg_vk", "FSR Frame Generation (Vulkan)", ("amd_fidelityfx_framegeneration_vk.dll",)),
    Family("xess", "XeSS", ("libxess.dll",)),
    Family("xess_dx11", "XeSS (DX11)", ("libxess_dx11.dll",)),
    Family("xess_fg", "XeSS Frame Generation", ("libxess_fg.dll",)),
    Family("xell", "Intel XeLL", ("libxell.dll",)),
]
FAMILY = {f.key: f for f in FAMILIES}
FILE_FAMILY = {name: f.key for f in FAMILIES for name in f.files}


def fsr_api(family: str) -> str:
    """'dx12' / 'vk' for FSR families, '' for the rest."""
    return family.rsplit("_", 1)[1] if family.startswith("fsr") else ""


# Manifest list -> (family, file name inside the zip / installed name)
MANIFEST_LISTS = {
    "dlss": ("dlss", "nvngx_dlss.dll"),
    "dlss_g": ("dlss_g", "nvngx_dlssg.dll"),
    "dlss_d": ("dlss_d", "nvngx_dlssd.dll"),
    "fsr_31_dx12": ("fsr_dx12", "amd_fidelityfx_dx12.dll"),
    "fsr_31_vk": ("fsr_vk", "amd_fidelityfx_vk.dll"),
    "xess": ("xess", "libxess.dll"),
    "xess_dx11": ("xess_dx11", "libxess_dx11.dll"),
    "xess_fg": ("xess_fg", "libxess_fg.dll"),
    "xell": ("xell", "libxell.dll"),
}


# --------------------------------------------------------------------------
# PE version resource
# --------------------------------------------------------------------------

@dataclass
class DllVersion:
    file_version: str = ""
    product_version: str = ""
    strings: dict = field(default_factory=dict)

    def display(self, family: str = "") -> str:
        v = self.file_version or self.strings.get("FileVersion", "") or "?"
        if family in ("fsr_dx12", "fsr_vk"):
            fsr = fsr_names().get(v)
            if fsr:
                return f"FSR {fsr} ({v})"
        return v


_FSR_NAMES = None


def fsr_names() -> dict:
    """FSR DLL file version -> FSR version ("1.0.1.41314" -> "3.1.4"), from the cached manifest."""
    global _FSR_NAMES
    if _FSR_NAMES is None:
        _FSR_NAMES = {}
        try:
            man = json.loads((CACHE / "manifest.json").read_text())
            for lst in ("fsr_31_dx12", "fsr_31_vk"):
                for r in man.get(lst, []):
                    if r.get("internal_name"):
                        _FSR_NAMES[r["version"]] = r["internal_name"]
        except (OSError, ValueError):
            pass
    return _FSR_NAMES


def _u16z(buf, off):
    end = off
    while end + 1 < len(buf) and buf[end:end + 2] != b"\0\0":
        end += 2
    return buf[off:end].decode("utf-16-le", "replace"), end + 2


def _align4(n):
    return (n + 3) & ~3


def _parse_node(buf, off, depth=0):
    length, vlen, typ = struct.unpack_from("<HHH", buf, off)
    end_node = min(off + length, len(buf))
    key, pos = _u16z(buf, off + 6)
    pos = _align4(pos)
    if typ == 1:
        raw = buf[pos:pos + vlen * 2]
        value = raw.decode("utf-16-le", "replace").rstrip("\0")
        pos += vlen * 2
    else:
        value = buf[pos:pos + vlen]
        pos += vlen
    children = []
    pos = _align4(pos)
    while depth < 4 and pos + 6 <= end_node:
        clen = struct.unpack_from("<H", buf, pos)[0]
        if clen == 0:
            break
        children.append(_parse_node(buf, pos, depth + 1))
        pos = _align4(pos + clen)
    return key, value, children


def _pe_resources(path, types, max_total=16 << 20) -> dict:
    """{type id: {resource id: bytes}} for the wanted resource types of a PE file ({} if none)."""
    out = {}
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
            if head[:2] != b"MZ":
                return out
            pe = struct.unpack_from("<I", head, 0x3C)[0]
            f.seek(pe)
            hdr = f.read(24 + 240)
            if hdr[:4] != b"PE\0\0":
                return out
            nsec, = struct.unpack_from("<H", hdr, 6)
            optsize, = struct.unpack_from("<H", hdr, 20)
            opt = 24
            magic, = struct.unpack_from("<H", hdr, opt)
            dd = opt + (112 if magic == 0x20B else 96)
            rsrc_rva, rsrc_size = struct.unpack_from("<II", hdr, dd + 2 * 8)
            if not rsrc_rva:
                return out
            f.seek(pe + 24 + optsize)
            sec = f.read(40 * nsec)
            sections = [struct.unpack_from("<IIII", sec, i * 40 + 8) for i in range(nsec)]

            def rva2off(rva):
                for vsize, va, rawsize, rawptr in sections:
                    if va <= rva < va + max(vsize, rawsize):
                        return rva - va + rawptr
                raise SwapError("rva outside sections")

            f.seek(rva2off(rsrc_rva))
            # the directory tables sit at the start of .rsrc; the data they point to is read separately
            rs = f.read(min(rsrc_size, 1 << 20))

            def entries(off):
                named, ids = struct.unpack_from("<HH", rs, off + 12)
                for i in range(named + ids):
                    yield struct.unpack_from("<II", rs, off + 16 + i * 8)

            def first_leaf(off):
                for _, data in entries(off):
                    return first_leaf(data & 0x7FFFFFFF) if data & 0x80000000 else data
                return None

            total = 0
            for tname, tdata in entries(0):
                if tname & 0x80000000 or tname not in types or not tdata & 0x80000000:
                    continue
                got = out.setdefault(tname, {})
                for rname, rdata in entries(tdata & 0x7FFFFFFF):
                    leaf = first_leaf(rdata & 0x7FFFFFFF) if rdata & 0x80000000 else rdata
                    if leaf is None:
                        continue
                    data_rva, data_size = struct.unpack_from("<II", rs, leaf)
                    total += data_size
                    if total > max_total:
                        break
                    f.seek(rva2off(data_rva))
                    got[rname] = f.read(data_size)
    except (OSError, struct.error, SwapError):
        pass
    return out


def read_version(path) -> DllVersion | None:
    """Version info of a PE file, or None when it has none / is not a PE."""
    blobs = _pe_resources(path, (16,)).get(16)  # RT_VERSION
    if not blobs:
        return None
    blob = next(iter(blobs.values()))
    v = DllVersion()
    sig = blob.find(struct.pack("<I", 0xFEEF04BD))
    if sig >= 0 and sig + 24 <= len(blob):
        fms, fls, pms, pls = struct.unpack_from("<IIII", blob, sig + 8)
        v.file_version = f"{fms >> 16}.{fms & 0xFFFF}.{fls >> 16}.{fls & 0xFFFF}"
        v.product_version = f"{pms >> 16}.{pms & 0xFFFF}.{pls >> 16}.{pls & 0xFFFF}"
    try:
        _, _, kids = _parse_node(blob, 0)
        for key, _, tables in kids:
            if key == "StringFileInfo":
                for _, _, strings in tables:
                    for skey, sval, _ in strings:
                        if isinstance(sval, str):
                            v.strings.setdefault(skey, sval)
    except (struct.error, IndexError):
        pass
    return v


def md5sum(path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def exe_icon(path) -> bytes | None:
    """The largest icon of a Windows .exe, as the bytes of a one-image .ico file."""
    res = _pe_resources(path, (3, 14))  # RT_ICON, RT_GROUP_ICON
    groups, icons = res.get(14), res.get(3)
    if not groups or not icons:
        return None
    grp = next(iter(groups.values()))
    try:
        count = struct.unpack_from("<H", grp, 4)[0]
        best = None
        for i in range(count):
            w, h, colours, _, planes, bits, size, rid = struct.unpack_from("<BBBBHHIH", grp, 6 + i * 14)
            score = ((w or 256) * (h or 256), bits)
            if rid in icons and (best is None or score > best[0]):
                best = (score, (w, h, colours, planes, bits, rid))
    except struct.error:
        return None
    if not best:
        return None
    w, h, colours, planes, bits, rid = best[1]
    data = icons[rid]
    return struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", w, h, colours, 0, planes, bits, len(data), 22) + data


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def load_config() -> dict:
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        return {"folders": []}


def save_config(cfg: dict):
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.replace(tmp, CONFIG)


# --------------------------------------------------------------------------
# Game discovery
# --------------------------------------------------------------------------

@dataclass
class Game:
    name: str
    path: Path
    source: str  # Steam / Heroic / Folder
    appid: str = ""      # Steam app id, or Heroic app name


def _steam_roots():
    home = Path.home()
    cands = [home / ".local/share/Steam", home / ".steam/steam", home / ".steam/root",
             home / ".var/app/com.valvesoftware.Steam/.local/share/Steam"]
    seen, out = set(), []
    for c in cands:
        try:
            r = c.resolve()
        except OSError:
            continue
        if r not in seen and (r / "steamapps").is_dir():
            seen.add(r)
            out.append(r)
    return out


def _vdf_values(text, key):
    return re.findall(r'"%s"\s+"((?:[^"\\]|\\.)*)"' % re.escape(key), text, re.I)


def steam_games():
    libs, seen = [], set()
    for root in _steam_roots():
        for lib in [root] + [Path(p.replace("\\\\", "\\")) for p in _read_vdf_paths(root)]:
            try:
                r = lib.resolve()
            except OSError:
                continue
            if r not in seen and (r / "steamapps").is_dir():
                seen.add(r)
                libs.append(r)
    games = []
    skip = re.compile(r"^(Proton|Steam Linux Runtime|Steamworks Common|SteamVR)", re.I)
    for lib in libs:
        for acf in sorted((lib / "steamapps").glob("appmanifest_*.acf")):
            try:
                text = acf.read_text(errors="replace")
            except OSError:
                continue
            name = (_vdf_values(text, "name") or [acf.stem])[0]
            inst = (_vdf_values(text, "installdir") or [""])[0]
            appid = (_vdf_values(text, "appid") or [""])[0]
            path = lib / "steamapps/common" / inst
            if inst and path.is_dir() and not skip.match(name):
                games.append(Game(name, path, "Steam", appid))
    return games


def _read_vdf_paths(root):
    try:
        return _vdf_values((root / "steamapps/libraryfolders.vdf").read_text(errors="replace"), "path")
    except OSError:
        return []


HEROIC_BASES = (Path.home() / ".config/heroic", Path.home() / ".var/app/com.heroicgameslauncher.hgl/config/heroic")


def _heroic_library(base: Path) -> dict:
    """Heroic app name -> {title, art: [urls]} from its store caches."""
    out = {}
    for name in ("gog_library.json", "legendary_library.json", "nile_library.json"):
        try:
            d = json.loads((base / "store_cache" / name).read_text())
        except (OSError, ValueError):
            continue
        stack = [d]
        while stack:  # the layouts differ between stores: look for any dict with app_name
            x = stack.pop()
            if isinstance(x, dict):
                if x.get("app_name") and (x.get("art_square") or x.get("art_cover")):
                    out[x["app_name"]] = {"title": x.get("title", ""),
                                          "art": [x.get(k) for k in ("art_square", "art_cover", "art_icon") if x.get(k)]}
                else:
                    stack.extend(x.values())
            elif isinstance(x, list):
                stack.extend(x)
    return out


def heroic_games():
    games = []
    for base in HEROIC_BASES:
        lib = _heroic_library(base)
        try:
            legendary = json.loads((base / "legendaryConfig/legendary/installed.json").read_text())
            for app, v in legendary.items():
                if isinstance(v, dict) and v.get("install_path"):
                    games.append(Game(v.get("title") or Path(v["install_path"]).name, Path(v["install_path"]), "Heroic (Epic)", app))
        except (OSError, ValueError, AttributeError):
            pass
        try:
            gog = json.loads((base / "gog_store/installed.json").read_text())
            for v in gog.get("installed", []):
                p, app = v.get("install_path"), v.get("appName", "")
                if p:
                    title = lib.get(app, {}).get("title") or Path(p).name
                    games.append(Game(title, Path(p), "Heroic (GOG)", app))
        except (OSError, ValueError, AttributeError):
            pass
        try:
            nile = json.loads((base / "nile_config/nile/installed.json").read_text())
            for v in nile if isinstance(nile, list) else []:
                p, app = v.get("path"), v.get("id", "")
                if p:
                    games.append(Game(lib.get(app, {}).get("title") or Path(p).name, Path(p), "Heroic (Amazon)", app))
        except (OSError, ValueError, AttributeError):
            pass
    return [g for g in games if g.path.is_dir()]


EXE_SKIP = re.compile(r"unins|setup|install|crash|redist|vc_?redist|dxsetup|prereq|helper|report|easyanticheat|"
                      r"battleye|^be_|eac|launcherpatcher|cefprocess|webhelper|update|dotnet|vcrun|ue4prereq|"
                      r"diagnost|benchmark|server|sdk", re.I)


def main_exe(game_path: Path, depth=4) -> Path | None:
    """The game's own .exe: the biggest one that is not an installer or helper."""
    best = None
    base = len(game_path.parts)
    for dirpath, dirnames, filenames in os.walk(game_path):
        if len(Path(dirpath).parts) - base >= depth:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIRS and not EXE_SKIP.search(d)]
        for fn in filenames:
            if fn.lower().endswith(".exe") and not EXE_SKIP.search(fn):
                try:
                    size = os.path.getsize(os.path.join(dirpath, fn))
                except OSError:
                    continue
                if best is None or size > best[0]:
                    best = (size, Path(dirpath) / fn)
    return best[1] if best else None


def game_art(game: Game) -> tuple[Path, str] | None:
    """(image file, "cover" | "icon") for a game: store artwork first, else the icon of its .exe."""
    if game.source == "Steam" and game.appid:
        for root in _steam_roots():
            d = root / "appcache/librarycache" / game.appid
            if not d.is_dir():
                continue
            found = {p.name: p for p in d.rglob("*.jpg")}
            for name in ("library_600x900.jpg", "library_capsule.jpg"):
                if name in found:
                    return found[name], "cover"
            for name in ("header.jpg", "library_header.jpg"):
                if name in found:
                    return found[name], "wide"
    if game.source.startswith("Heroic") and game.appid:
        for base in HEROIC_BASES:
            for url in _heroic_library(base).get(game.appid, {}).get("art", []):
                p = base / "images-cache" / hashlib.sha256(url.encode()).hexdigest()
                if p.is_file():
                    return p, "cover"
    cache = CACHE / "icons" / (hashlib.md5(str(game.path).encode()).hexdigest() + ".ico")
    if cache.is_file():
        return cache, "icon"
    exe = main_exe(game.path)
    ico = exe_icon(exe) if exe else None
    if ico:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(ico)
        return cache, "icon"
    return None


def all_games(cfg=None):
    cfg = cfg if cfg is not None else load_config()
    games = steam_games() + heroic_games()
    for p in cfg.get("folders", []):
        if Path(p).is_dir():
            games.append(Game(Path(p).name, Path(p), "Folder"))
    seen, out = set(), []
    for g in games:
        try:
            key = g.path.resolve()
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            out.append(g)
    return sorted(out, key=lambda g: g.name.lower())


# --------------------------------------------------------------------------
# Slots: one swappable thing inside a game folder
# --------------------------------------------------------------------------

@dataclass
class Slot:
    family: str
    dir: Path
    files: dict  # lower-case name -> actual Path, for the files present
    version: str = ""
    swapped: bool = False
    original_version: str = ""   # version of the game's own DLL ("" if never swapped)
    original_saved_as: str = ""  # backup file name in the game folder, "" if the file was added by a swap
    installed_label: str = ""

    @property
    def label(self):
        return FAMILY[self.family].label

    def rel(self, game_path: Path):
        try:
            r = self.dir.relative_to(game_path)
            return str(r) if str(r) != "." else "(game folder)"
        except ValueError:
            return str(self.dir)

    @property
    def fsr_kind(self):
        """For the FSR upscaler: '31' when the game loads the single FSR 3.1 DLL, 'sdk2' for split SDK 2 DLLs."""
        if self.family not in ("fsr_dx12", "fsr_vk"):
            return ""
        api = fsr_api(self.family)
        if f"amd_fidelityfx_{api}.dll" in self.files or f"amd_fidelityfx_{api}.dll" in _read_state(self.dir).get("files", {}):
            return "31"
        return "sdk2"


SKIP_DIRS = {"_commonredist", "__installer", "redist", "directx", "vcredist", "shadercache", "compatdata"}


def find_slots(game_path: Path, max_files=400_000) -> list[Slot]:
    found = {}  # (dir, family) -> {name: path}
    count = 0
    for dirpath, dirnames, filenames in os.walk(game_path, followlinks=False):
        dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIRS]
        for fn in filenames:
            count += 1
            fam = FILE_FAMILY.get(fn.lower())
            if fam:
                found.setdefault((dirpath, fam), {})[fn.lower()] = Path(dirpath) / fn
        if count > max_files:
            break
    slots = [Slot(fam, Path(d), files) for (d, fam), files in found.items()]
    for s in slots:
        refresh_slot(s)
    order = [f.key for f in FAMILIES]
    slots.sort(key=lambda s: (order.index(s.family), str(s.dir)))
    return slots


def _main_file(slot: Slot):
    f = slot.files
    api = fsr_api(slot.family)
    if slot.family in ("fsr_dx12", "fsr_vk"):
        for n in (f"amd_fidelityfx_upscaler_{api}.dll", f"amd_fidelityfx_{api}.dll", f"amd_fidelityfx_loader_{api}.dll"):
            if n in f:
                return f[n]
    return next(iter(f.values()))


def dll_version(path: Path, family: str) -> str:
    """Version as shown to the user: '310.9.16.0', 'FSR 3.1.4 (1.0.1.41314)', 'FSR 4.1.2.4555'."""
    v = read_version(path)
    if not v:
        return "?"
    name = path.name.lower()
    if name.startswith("amd_fidelityfx_upscaler_"):
        return f"FSR {v.file_version}"  # the SDK 2 upscaler's file version is the FSR version
    if name.startswith("amd_fidelityfx_loader_") or (name.startswith("amd_fidelityfx_") and v.file_version.startswith("2.")):
        return f"SDK loader {v.file_version}"
    return v.display(family)


def refresh_slot(slot: Slot):
    files = {}  # re-read the directory so files added/removed by a swap are seen
    try:
        for p in slot.dir.iterdir():
            if FILE_FAMILY.get(p.name.lower()) == slot.family and p.is_file():
                files[p.name.lower()] = p
    except OSError:
        pass
    slot.files = files
    slot.swapped, slot.installed_label, slot.original_version, slot.original_saved_as = False, "", "", ""
    if not files:
        slot.version = "(missing)"
        return slot
    main = _main_file(slot)
    slot.version = dll_version(main, slot.family)
    recs = _read_state(slot.dir).get("files", {})
    mine = {n: r for n, r in recs.items() if n in files and _still_ours(files[n], r)}
    if mine:
        slot.swapped = True
        rec = next((r for r in mine.values() if r.get("backup")), None) or mine.get(main.name.lower()) \
            or next(iter(mine.values()))
        slot.installed_label = rec.get("installed_label", "")
        if rec.get("backup"):
            slot.original_version = rec.get("original_version") or "?"
            slot.original_saved_as = rec["backup"]
        else:
            slot.original_version = "none - added by a swap"
    return slot


def _still_ours(path: Path, rec: dict) -> bool:
    """Is the file still the one a swap put there? (size check: cheap, and a game update changes it)"""
    try:
        return path.stat().st_size == rec.get("installed_size")
    except OSError:
        return False


# --------------------------------------------------------------------------
# Catalogue
# --------------------------------------------------------------------------

@dataclass
class Entry:
    family: str
    label: str           # full label, e.g. "310.9.16.0" or "FSR 4.1.2 (SDK v2.4.0)"
    sort_key: tuple
    source: str          # "manifest", "fidelityfx" or "custom"
    short: str = ""      # compact text for the dropdown
    kind: str = ""       # FSR upscaler: "31" or "sdk2"
    url: str = ""        # manifest: zip url
    zip_member: str = ""
    md5: str = ""
    size: int = 0
    files: dict = field(default_factory=dict)  # name -> (url or local path, size)
    note: str = ""
    dev: bool = False
    custom_dir: str = ""
    companions: dict = field(default_factory=dict)  # file name -> label of that file's own catalogue entry

    @property
    def download_size(self):
        if self.source == "custom":
            return 0
        return sum(s for _, s in self.files.values()) if self.files else self.size


def _http_get(url, timeout=30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _cached_json(name, url_fetch, force=False):
    path = CACHE / name
    if not force and path.exists() and time.time() - path.stat().st_mtime < CATALOGUE_MAX_AGE:
        try:
            return json.loads(path.read_text())
        except ValueError:
            pass
    try:
        data = url_fetch()
    except Exception:
        if path.exists():
            return json.loads(path.read_text())
        raise
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return data


def _fetch_fidelityfx():
    """[{tag, upscaler, fg, rr, files: {name: size}}] for every SDK 2.x release with signed DLLs."""
    rels = json.loads(_http_get(f"https://api.github.com/repos/{FFX_REPO}/releases?per_page=30"))
    out, seen = [], set()
    for rel in rels:
        tag = rel.get("tag_name", "")
        if not re.match(r"^v2\.", tag) or rel.get("draft") or rel.get("prerelease"):
            continue
        body = rel.get("body") or ""
        up = re.search(r"FSR\W*Upscaling\s+(\d+\.\d+\.\d+)", body)
        fg = re.search(r"FSR\W*Frame Generation\s+(\d+\.\d+\.\d+)", body)
        rr = re.search(r"FSR\W*Ray Regeneration\s+(\d+\.\d+\.\d+)", body)
        tree = json.loads(_http_get(f"https://api.github.com/repos/{FFX_REPO}/git/trees/{tag}?recursive=1"))
        files = {Path(e["path"]).name: e.get("size", 0) for e in tree.get("tree", [])
                 if e["path"].startswith("Kits/FidelityFX/signedbin/") and e["path"].endswith(".dll")}
        sig = tuple(sorted(files.items()))
        if not files or sig in seen:
            continue
        seen.add(sig)
        out.append({"tag": tag, "upscaler": up.group(1) if up else FFX_KNOWN.get(tag, ""),
                    "fg": fg.group(1) if fg else FFX_KNOWN_FG.get(tag, ""),
                    "rr": rr.group(1) if rr else FFX_KNOWN_RR.get(tag, ""), "files": files})
    return out


def _vkey(text, bonus=0):
    n = (tuple(int(x) for x in re.findall(r"\d+", text or "")[:3]) + (0, 0, 0))[:3]
    return n[0] * 10**6 + n[1] * 10**3 + n[2] + bonus


def load_catalogue(force=False) -> dict[str, list[Entry]]:
    """family -> entries, custom DLLs first, then newest first. Raises on network failure with no cache."""
    cat: dict[str, list[Entry]] = {f.key: [] for f in FAMILIES}
    errors = []
    try:
        man = _cached_json("manifest.json", lambda: json.loads(_http_get(MANIFEST_URL, 60)), force)
        for lst, (fam, member) in MANIFEST_LISTS.items():
            for r in man.get(lst, []):
                ver = r.get("version", "?")
                extra = r.get("additional_label") or ""
                label, short, note, kind = ver, ver, "", ""
                key = (r.get("version_number", 0), 0)
                if fam.startswith("fsr"):
                    kind = "31"
                    fsrv = r.get("internal_name") or ""
                    label = f"FSR {fsrv} ({ver})" if fsrv else ver
                    short = f"FSR {fsrv}" if fsrv else ver
                    note = f"FSR {fsrv} single DLL, file version {ver}"
                    key = (_vkey(fsrv), r.get("version_number", 0))  # file versions are not in FSR order
                elif extra:
                    label = short = f"{ver} {extra}"
                cat[fam].append(Entry(
                    fam, label, key, "manifest", short=short, kind=kind,
                    url=r["download_url"], zip_member=member, md5=(r.get("md5_hash") or "").upper(),
                    size=r.get("zip_file_size", 0), note=note or r.get("file_description", ""), dev=bool(r.get("is_dev_file"))))
    except Exception as e:  # noqa: BLE001
        errors.append(f"DLSS Swapper manifest: {e}")
    try:
        ffx = _cached_json("fidelityfx2.json", _fetch_fidelityfx, force)
        for rel in ffx:
            tag, sdk = rel["tag"], rel["tag"].lstrip("v")
            sdk_short = ".".join(sdk.split(".")[:2])

            def files_of(*names):
                return {n: (FFX_RAW.format(tag=tag, name=n), rel["files"][n]) for n in names}
            for api in ("dx12", "vk"):
                loader, up, fg = (f"amd_fidelityfx_{x}_{api}.dll" for x in ("loader", "upscaler", "framegeneration"))
                if loader in rel["files"] and up in rel["files"]:
                    v = rel["upscaler"] or "4.x"
                    names = [loader, up] + ([fg] if fg in rel["files"] else [])
                    comp = {fg: f"FG {rel['fg'] or '?'} (SDK {tag})"} if fg in rel["files"] else {}
                    cat[f"fsr_{api}"].append(Entry(
                        f"fsr_{api}", f"FSR {v} (SDK {tag})", (10**18 + _vkey(v), 1), "fidelityfx",
                        short=f"FSR {v} · SDK {sdk_short}", kind="sdk2", files=files_of(*names), companions=comp,
                        note=f"FSR Upscaling {v} from FidelityFX SDK {tag}: loader + upscaler"
                             " (+ frame gen DLL when the game has none yet)"))
                if fg in rel["files"]:
                    v = rel["fg"]
                    cat[f"fsr_fg_{api}"].append(Entry(
                        f"fsr_fg_{api}", f"FG {v or '?'} (SDK {tag})", (_vkey(sdk), 1), "fidelityfx",
                        short=f"FG {v} · SDK {sdk_short}" if v else f"SDK {sdk_short}", files=files_of(fg),
                        note=f"FSR Frame Generation {v or '(version not in release notes)'} from FidelityFX SDK {tag}"))
            dn = "amd_fidelityfx_denoiser_dx12.dll"
            if dn in rel["files"]:
                v = rel["rr"]
                cat["fsr_rr_dx12"].append(Entry(
                    "fsr_rr_dx12", f"RR {v or '?'} (SDK {tag})", (_vkey(sdk), 1), "fidelityfx",
                    short=f"RR {v} · SDK {sdk_short}" if v else f"SDK {sdk_short}", files=files_of(dn),
                    note=f"FSR Ray Regeneration {v or '(version not in release notes)'} from FidelityFX SDK {tag}"))
    except Exception as e:  # noqa: BLE001
        errors.append(f"FidelityFX SDK (GitHub): {e}")
    if errors and not any(cat.values()):
        raise SwapError("; ".join(errors))
    for v in cat.values():
        v.sort(key=lambda e: e.sort_key, reverse=True)
        shorts, labels = [e.short for e in v], [e.label for e in v]
        for e in v:  # two builds with the same version number: tell them apart
            if shorts.count(e.short) > 1 and e.md5:
                e.short += f" #{e.md5[:6].lower()}"
            if labels.count(e.label) > 1 and e.md5:
                e.label += f" #{e.md5[:6].lower()}"
    for e in custom_entries():
        cat[e.family].insert(0, e)
    cat["_errors"] = errors  # type: ignore[assignment]
    return cat


def entries_for(slot: Slot, cat) -> list[Entry]:
    es = cat.get(slot.family, [])
    if slot.family in ("fsr_dx12", "fsr_vk") and slot.fsr_kind == "sdk2":
        es = [e for e in es if e.kind == "sdk2"]  # the game loads the split DLLs: a single 3.1 DLL would not be used
    return es


# --------------------------------------------------------------------------
# Custom DLL library (your own modified / unofficial builds)
# --------------------------------------------------------------------------

def custom_entries() -> list[Entry]:
    out = []
    if not CUSTOM.is_dir():
        return out
    for meta in sorted(CUSTOM.glob("*/*/meta.json")):
        try:
            m = json.loads(meta.read_text())
        except (OSError, ValueError):
            continue
        d = meta.parent
        files = {n: (str(d / n), (d / n).stat().st_size) for n in m.get("files", []) if (d / n).is_file()}
        if not files or m.get("family") not in FAMILY:
            continue
        names = set(files)
        fam = m["family"]
        kind = ""
        if fam in ("fsr_dx12", "fsr_vk"):
            kind = "31" if f"amd_fidelityfx_{fsr_api(fam)}.dll" in names else "sdk2"
        out.append(Entry(fam, f"Custom: {m.get('name', d.name)}", (2**62, 0), "custom",
                         short=f"✎ {m.get('name', d.name)}", kind=kind, files=files,
                         note=f"Custom DLL ({m.get('version', '?')}): {', '.join(sorted(names))}", custom_dir=str(d)))
    return out


def add_custom(paths: list, name: str = "") -> Entry:
    """Copy your own DLL(s) into the custom library. All files must belong to one family."""
    paths = [Path(p) for p in paths]
    fams = {FILE_FAMILY.get(p.name.lower()) for p in paths}
    if None in fams:
        bad = [p.name for p in paths if p.name.lower() not in FILE_FAMILY]
        raise SwapError(f"Not a known upscaler DLL name: {', '.join(bad)}. Expected e.g. nvngx_dlss.dll, "
                        "amd_fidelityfx_upscaler_dx12.dll, libxess.dll")
    if len(fams) != 1:
        raise SwapError("Add one kind at a time (e.g. only DLSS Super Resolution files)")
    fam = fams.pop()
    main = paths[0]
    for p in paths:
        if "upscaler" in p.name.lower():
            main = p
    version = dll_version(main, fam)
    name = (name or f"{main.stem} {version}").strip()
    d = CUSTOM / fam / (re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:60] + "-" + hashlib.md5(name.encode()).hexdigest()[:6])
    if d.exists():
        raise SwapError(f"A custom DLL called '{name}' already exists")
    d.mkdir(parents=True)
    for p in paths:
        shutil.copyfile(p, d / p.name.lower())
    (d / "meta.json").write_text(json.dumps({"family": fam, "name": name, "version": version,
                                             "files": [p.name.lower() for p in paths],
                                             "added": time.strftime("%Y-%m-%d %H:%M"), "from": str(main)}, indent=2))
    return next(e for e in custom_entries() if e.custom_dir == str(d))


def remove_custom(entry: Entry):
    if entry.source != "custom" or not entry.custom_dir.startswith(str(CUSTOM)):
        raise SwapError("Not a custom DLL")
    shutil.rmtree(entry.custom_dir)


# --------------------------------------------------------------------------
# Download (to a temporary folder: only the game's originals are ever kept)
# --------------------------------------------------------------------------

def _download(url, dest: Path, expect_size=0, progress=None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as out:
        total = int(r.headers.get("Content-Length") or expect_size or 0)
        done = 0
        while True:
            chunk = r.read(1 << 18)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    if expect_size and tmp.stat().st_size != expect_size:
        got = tmp.stat().st_size
        tmp.unlink(missing_ok=True)
        raise SwapError(f"{url}: got {got} bytes, expected {expect_size}")
    os.replace(tmp, dest)


def fetch(entry: Entry, names, workdir: Path, progress=None) -> dict[str, Path]:
    """{file name: local path} for the wanted files of an entry. Downloads go into workdir."""
    if entry.source == "custom":
        return {n: Path(entry.files[n][0]) for n in names}
    out = {}
    if entry.files:
        names = list(names)
        for i, n in enumerate(names):
            url, size = entry.files[n]
            p = workdir / n
            cb = (lambda done, total, i=i, n=n: progress(i, len(names), done, total, n)) if progress else None
            _download(url, p, size, cb)
            out[n] = p
        return out
    zpath = workdir / "download.zip"
    _download(entry.url, zpath, 0, (lambda done, total: progress(0, 1, done, total, entry.zip_member)) if progress else None)
    p = workdir / entry.zip_member
    with zipfile.ZipFile(zpath) as z:
        member = next((m for m in z.infolist() if Path(m.filename).name.lower() == entry.zip_member), None)
        if member is None:
            raise SwapError(f"{entry.zip_member} not found in {entry.url}")
        with z.open(member) as src, open(p, "wb") as dst:  # written under our own name: no path from the zip is used
            shutil.copyfileobj(src, dst)
    zpath.unlink()
    if entry.md5 and md5sum(p) != entry.md5:
        raise SwapError(f"md5 mismatch for {entry.label}")
    return {entry.zip_member: p}


# --------------------------------------------------------------------------
# Swap / restore
#
# .dllswap.json in the DLL's folder has one record per file a swap touched:
#   backup            the game's original, saved beside it as <name>.original-<version>
#                     (None when the file did not exist before: restore deletes it)
#   original_version  version of that original
#   installed_*       what the swap put there
# Versions installed between the original and the next swap are overwritten, never kept.
# --------------------------------------------------------------------------

def _read_state(d: Path) -> dict:
    try:
        st = json.loads((d / STATE_FILE).read_text())
        return st if "files" in st else {"files": {}}
    except (OSError, ValueError):
        return {"files": {}}


def _write_state(d: Path, st: dict):
    p = d / STATE_FILE
    if not st.get("files"):
        p.unlink(missing_ok=True)
        return
    st["note"] = "Written by Upscaler DLL Swapper. Originals are saved beside each DLL as <name>.original-<version>."
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=2))
    os.replace(tmp, p)


def _place(src: Path, dest: Path):
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".dllswap-", suffix=".tmp")
    os.close(fd)
    try:
        shutil.copyfile(src, tmp)
        os.chmod(tmp, (dest.stat().st_mode & 0o777) if dest.exists() else 0o644)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _plan(slot: Slot, entry: Entry) -> dict[str, str]:
    """{file name to write in the game folder: file name in the entry}."""
    names = set(entry.files) if entry.files else {entry.zip_member}
    api = fsr_api(slot.family)
    if slot.family in ("fsr_dx12", "fsr_vk"):
        single, loader = f"amd_fidelityfx_{api}.dll", f"amd_fidelityfx_loader_{api}.dll"
        upscaler, fg = f"amd_fidelityfx_upscaler_{api}.dll", f"amd_fidelityfx_framegeneration_{api}.dll"
        if entry.kind == "31":
            return {single: single}
        plan = {}
        if upscaler in names:
            plan[upscaler] = upscaler
        if loader in names:
            # A game built on FSR 3.1 loads amd_fidelityfx_<api>.dll; the SDK 2 loader is interface-compatible
            # with it, so it goes in under that name and finds the upscaler / frame gen DLLs beside it.
            plan[single if slot.fsr_kind == "31" else loader] = loader
        if fg in names and not (slot.dir / fg).exists():
            plan[fg] = fg  # FSR 3.1 had frame gen inside its single DLL: the loader needs the separate one
        return plan
    target = next(iter(slot.files), None) or next(iter(names))  # keep the name the game uses
    return {target: next(iter(names))}


def _backup_name(dest: Path, family: str) -> tuple[str, str]:
    v = read_version(dest)
    raw = (v.file_version if v else "") or "unknown"
    return f"{dest.name}{BACKUP_TAG}{raw}", dll_version(dest, family)


def swap(slot: Slot, entry: Entry, progress=None) -> Slot:
    d = slot.dir
    if not os.access(d, os.W_OK):
        raise SwapError(f"No write access to {d}")
    plan = _plan(slot, entry)
    state = _read_state(d)
    recs = state["files"]
    existing = {p.name.lower(): p for p in d.iterdir() if p.is_file()}
    with tempfile.TemporaryDirectory(prefix="dllswap-") as tmp:
        sources = fetch(entry, set(plan.values()), Path(tmp), progress)

        # FSR upscaler going back to a single 3.1 DLL: the split DLLs a swap added are not used any more.
        if entry.kind == "31":
            api = fsr_api(slot.family)
            for name in [n for n, r in recs.items() if r.get("backup") is None and n.startswith("amd_fidelityfx_")
                         and n.endswith(f"_{api}.dll") and n not in plan]:
                _restore_file(d, name, recs.pop(name), existing)

        for name, src_name in plan.items():
            dest = existing.get(name, d / name)
            rec = recs.get(name)
            if dest.exists():
                if not (rec and md5sum(dest) == rec.get("installed_md5")):
                    # The game's own file (new, or the game updated it): save it as the original.
                    if rec and rec.get("backup"):
                        (d / rec["backup"]).unlink(missing_ok=True)  # an older original the game replaced
                    bak, ver = _backup_name(dest, slot.family)
                    shutil.copy2(dest, d / bak)
                    rec = {"name": dest.name, "backup": bak, "original_version": ver}
                # else: a version a previous swap installed - it is simply overwritten, not kept
            elif rec is None:
                rec = {"name": name, "backup": None, "original_version": ""}
            _place(sources[src_name], dest)
            rec.update(family=FILE_FAMILY.get(name, slot.family), installed_label=entry.companions.get(name, entry.label),
                       installed_md5=md5sum(dest),
                       installed_size=dest.stat().st_size, installed_version=dll_version(dest, slot.family),
                       when=time.strftime("%Y-%m-%d %H:%M"))
            recs[name] = rec
    _write_state(d, state)
    return refresh_slot(slot)


def _restore_file(d: Path, name: str, rec: dict, existing: dict):
    dest = existing.get(name, d / rec.get("name", name))
    if rec.get("backup"):
        bak = d / rec["backup"]
        if bak.exists():
            os.replace(bak, dest)
        # backup gone: leave whatever is there rather than delete a game file
    elif dest.exists() and md5sum(dest) == rec.get("installed_md5"):
        dest.unlink()  # added by a swap: the game never had it


def restore(slot: Slot) -> Slot:
    d = slot.dir
    state = _read_state(d)
    recs = state["files"]
    names = [n for n in recs if FILE_FAMILY.get(n) == slot.family]
    if slot.family in ("fsr_dx12", "fsr_vk"):
        # frame gen / ray regen DLLs that only exist because of the upscaler swap go too
        api = fsr_api(slot.family)
        names += [n for n, r in recs.items() if n not in names and r.get("backup") is None
                  and n.startswith("amd_fidelityfx_") and n.endswith(f"_{api}.dll")]
    if not names:
        return refresh_slot(slot)  # nothing of ours here (e.g. already removed with the upscaler)
    existing = {p.name.lower(): p for p in d.iterdir() if p.is_file()}
    for n in names:
        _restore_file(d, n, recs.pop(n), existing)
    _write_state(d, state)
    return refresh_slot(slot)


def originals(game_path: Path) -> list[dict]:
    """Every original DLL saved in a game folder: [{dir, name, backup, version, family}]."""
    out = []
    seen = set()
    for s in find_slots(game_path):
        if s.dir in seen:
            continue
        seen.add(s.dir)
        for n, r in _read_state(s.dir).get("files", {}).items():
            out.append({"dir": s.dir, "name": r.get("name", n), "backup": r.get("backup"),
                        "version": r.get("original_version", ""), "family": r.get("family", "")})
    return out


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def _cli():
    import argparse
    ap = argparse.ArgumentParser(description="Swap DLSS / FSR / XeSS DLLs in games")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("games", help="list games that contain upscaler DLLs")
    s = sub.add_parser("scan", help="list upscaler DLLs in a folder")
    s.add_argument("folder")
    c = sub.add_parser("catalogue", help="list downloadable versions")
    c.add_argument("family", nargs="?", choices=list(FAMILY))
    c.add_argument("--refresh", action="store_true")
    w = sub.add_parser("swap", help="swap a family in a folder (all slots of that family)")
    w.add_argument("folder")
    w.add_argument("family", choices=list(FAMILY))
    w.add_argument("version", help="'latest' or text contained in the version label")
    r = sub.add_parser("restore", help="restore originals in a folder")
    r.add_argument("folder")
    r.add_argument("family", nargs="?", choices=list(FAMILY))
    a = ap.parse_args()

    def show(slots, base):
        for sl in slots:
            extra = f"  [swapped to {sl.installed_label}, original {sl.original_version}]" if sl.swapped else ""
            print(f"  {sl.label:26} {sl.version:22} {sl.rel(base)}{extra}")

    if a.cmd == "games":
        for g in all_games():
            slots = find_slots(g.path)
            if slots:
                print(f"{g.name}  ({g.source})  {g.path}")
                show(slots, g.path)
    elif a.cmd == "scan":
        show(find_slots(Path(a.folder)), Path(a.folder))
    elif a.cmd == "catalogue":
        cat = load_catalogue(a.refresh)
        for e in cat.pop("_errors"):
            print("warning:", e)
        for fam, es in cat.items():
            if a.family and fam != a.family:
                continue
            print(FAMILY[fam].label)
            for e in es[:8]:
                print(f"  {e.label:34} {e.download_size / 1e6:6.1f} MB  {e.note}")
    elif a.cmd == "swap":
        cat = load_catalogue()
        for sl in [s for s in find_slots(Path(a.folder)) if s.family == a.family]:
            es = [e for e in entries_for(sl, cat) if not e.dev and (e.source != "custom" or a.version != "latest")]
            e = es[0] if a.version == "latest" else next((e for e in es if a.version in e.label), None)
            if not e:
                raise SystemExit(f"no version matching {a.version!r}")
            print(f"{sl.dir}: {sl.version} -> {e.label}")
            last = [None]

            def prog(i, n, done, total, name):
                pct = done * 100 // max(total, 1)
                if (name, pct // 10) != last[0]:
                    last[0] = (name, pct // 10)
                    print(f"\r  {name} {pct:3d}%   ", end="", flush=True)
            swap(sl, e, prog)
            print(f"\r  now {sl.version}" + " " * 30)
    elif a.cmd == "restore":
        for sl in find_slots(Path(a.folder)):
            if sl.swapped and (not a.family or sl.family == a.family):
                restore(sl)
                print(f"{sl.label} in {sl.dir}: restored {sl.version}")


if __name__ == "__main__":
    _cli()
