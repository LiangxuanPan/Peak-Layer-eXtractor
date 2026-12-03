#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Convert vendor raw data to mzML with ProteoWizard's msconvert.

Peak Layer eXtractor analyses chromatograms, and the bundled ProteoWizard build can
read the native files written by the instruments: Thermo .raw files, AB SCIEX
.wiff / .wiff.scan pairs and Waters MassLynx .raw folders (Agilent/Bruker .d
folders work too).  Converting is done locally - no mzML file has to be
prepared or supplied by the user beforehand.

Waters writes one .raw folder per sample, so an acquisition folder usually
holds many of them.  Such a folder is converted as one multi-sample dataset:
every .raw becomes one mzML, and all of them appear together in the samples
list.

The conversion is cached per source file (path, size and modification time),
so re-opening a raw file reuses the mzML written the first time.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

# --------------------------------------------------------------------- types

VENDOR_LABELS = {
    "thermo": "Thermo",
    "sciex": "AB SCIEX",
    "waters": "Waters",
    "agilent": "Agilent / Bruker",
}


class MsConvertNotFound(RuntimeError):
    """ProteoWizard's msconvert executable could not be located."""


class RawConversionError(RuntimeError):
    """msconvert failed; the message carries the tail of its log."""

    def __init__(self, message: str, log: tuple[str, ...] = ()):
        super().__init__(message)
        self.log = log


class RawConversionCancelled(RuntimeError):
    """The user stopped the conversion."""


@dataclass
class Conversion:
    """Result of one raw -> mzML conversion (or a cache hit)."""

    source: Path
    kind: str
    output_dir: Path
    files: list[Path]
    cached: bool = False
    command: tuple[str, ...] = field(default_factory=tuple)
    # a folder of samples is converted dataset by dataset; one unreadable
    # sample must not throw away the others, so failures are reported here
    failures: tuple[tuple[str, str], ...] = ()

    @property
    def vendor(self) -> str:
        return VENDOR_LABELS.get(self.kind, self.kind.title())


@dataclass
class ConvertedDataset:
    """One completed conversion found in the mzML cache."""

    source: Path
    kind: str
    output_dir: Path
    files: list[Path]
    created: float = 0.0

    @property
    def vendor(self) -> str:
        return VENDOR_LABELS.get(self.kind, self.kind.title())

    @property
    def label(self) -> str:
        return f"{self.vendor} · {self.source.name}"


# ------------------------------------------------------------------ settings

APP_NAME = "PeakLayerExtractor"
LEGACY_APP_NAME = "PeakClimber"


def _config_dir_for(name: str) -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        return base / name
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / name
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / name.lower()


def _legacy_config_dir() -> Path:
    """The settings folder written by PeakClimber before the rename."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        return base / LEGACY_APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / LEGACY_APP_NAME
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / LEGACY_APP_NAME


def config_dir() -> Path:
    """Directory for the tiny settings file, per platform."""
    return _config_dir_for(APP_NAME)


def settings_file() -> Path:
    return config_dir() / "conversion.json"


def load_settings() -> dict:
    """Settings for msconvert and the output folder; empty when unset."""
    paths = [settings_file()]
    legacy = _legacy_config_dir() / "conversion.json"
    if legacy != paths[0]:
        paths.append(legacy)
    for path in paths:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def save_settings(settings: dict) -> None:
    path = settings_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2), encoding="utf-8")


def _cache_dir_for(name: str) -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / name
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / name
    base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / name.lower()


def default_output_dir() -> Path:
    """
    Where converted mzML files live.  Kept outside the source folder so a
    read-only data share still works, but configurable in the app.
    """
    configured = str(load_settings().get("output_dir") or "").strip()
    if configured:
        return Path(configured).expanduser()
    env = os.environ.get("PLX_MZML_DIR") or os.environ.get("PEAKCLIMBER_MZML_DIR")
    if env:
        return Path(env).expanduser()

    target = _cache_dir_for(APP_NAME) / "mzML"
    legacy = _cache_dir_for(LEGACY_APP_NAME) / "mzML"
    # Keep the mzML cache from an older install instead of converting the same
    # raw files again. A same-disk rename is instant; if it fails (permissions,
    # another volume), the old folder is used in place.
    if not target.exists() and legacy.is_dir():
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            legacy.rename(target)
        except OSError:
            return legacy
    return target


# ------------------------------------------------------------- msconvert loc

def _resource_dirs() -> list[Path]:
    """
    Folders that may hold the bundled ProteoWizard build.

    A frozen app looks beside the executable first (so the folder can be
    shipped next to a one-file build), then inside the unpacked bundle; a
    normal Python run looks beside the source files.
    """
    dirs: list[Path] = []
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent)
        bundle = getattr(sys, "_MEIPASS", None)
        if bundle:
            dirs.append(Path(bundle))
    # in a source checkout the folder sits beside the project root
    dirs.append(Path(__file__).resolve().parents[2])

    unique: list[Path] = []
    for folder in dirs:
        if folder not in unique:
            unique.append(folder)
    return unique


def _bundled_msconvert() -> Path | None:
    names = ("msconvert.exe", "msconvert") if sys.platform == "win32" else ("msconvert",)
    for root in _resource_dirs():
        for name in names:
            candidate = root / "ProteoWizard" / name
            if candidate.is_file():
                return candidate
    return None


def _installed_msconvert() -> Path | None:
    """ProteoWizard installed in the usual Windows location."""
    if sys.platform != "win32":
        return None
    roots = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "ProteoWizard",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "ProteoWizard",
    ]
    for root in roots:
        try:
            candidates = sorted(root.glob("*/msconvert.exe"), reverse=True)
        except OSError:
            continue
        for candidate in candidates:
            if candidate.is_file():
                return candidate
    return None


def find_msconvert(explicit: str | os.PathLike | None = None,
                   use_settings: bool = True) -> Path | None:
    """
    Locate msconvert, in priority order: an explicit path, the
    PLX_MSCONVERT environment variable (or the legacy PEAKCLIMBER_MSCONVERT),
    the saved setting, the copy bundled in the ProteoWizard folder, PATH, then
    a normal install.
    """
    if explicit:
        candidate = Path(explicit).expanduser()
        if candidate.is_file():
            return candidate
        return None

    env = os.environ.get("PLX_MSCONVERT") or os.environ.get("PEAKCLIMBER_MSCONVERT")
    if env:
        candidate = Path(env).expanduser()
        if candidate.is_file():
            return candidate

    if use_settings:
        configured = str(load_settings().get("msconvert") or "").strip()
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_file():
                return candidate

    bundled = _bundled_msconvert()
    if bundled:
        return bundled

    on_path = shutil.which("msconvert")
    if on_path:
        return Path(on_path)

    return _installed_msconvert()


# ----------------------------------------------------------- vendor detection

def raw_kind(path: str | os.PathLike) -> str | None:
    """
    Vendor of a raw dataset, or None when the path is not a supported source.

    Waters writes .raw as a folder; Thermo writes .raw as a single file, so
    the extension alone is not enough.
    """
    p = Path(path)
    suffix = p.suffix.lower()

    if suffix == ".raw":
        return "waters" if p.is_dir() else "thermo"
    if suffix in (".wiff", ".wiff2"):
        return "sciex"
    if suffix == ".d" and p.is_dir():
        return "agilent"
    return None


def is_raw_source(path: str | os.PathLike) -> bool:
    return raw_kind(path) is not None


def describe_source(path: str | os.PathLike) -> str:
    """Short label shown in selection dialogs."""
    p = Path(path)
    kind = raw_kind(p)
    vendor = VENDOR_LABELS.get(kind or "", "Raw")
    return f"{vendor} · {p.name}"


def _sources_list(source) -> list[Path]:
    """One dataset path, or a sequence of them, as a list of Paths."""
    if isinstance(source, (str, os.PathLike)):
        return [Path(source).expanduser()]
    return [Path(item).expanduser() for item in source]


def _set_name(sources: list[Path]) -> str:
    """Folder name that stands in for a group of datasets."""
    if len(sources) == 1:
        return sources[0].stem
    parents = {str(path.parent.resolve()) for path in sources}
    if len(parents) == 1:
        return sources[0].parent.name or "raw"
    try:
        common = Path(os.path.commonpath([str(path.parent) for path in sources]))
    except ValueError:
        return "raw"
    return common.name or "raw"


def _set_root(sources: list[Path]) -> Path:
    """The folder a multi-sample conversion is reported as coming from."""
    if len(sources) == 1:
        return sources[0]
    try:
        return Path(os.path.commonpath([str(path) for path in sources]))
    except ValueError:
        return sources[0].parent


def _common_kind(sources: list[Path]) -> str:
    """One vendor when every dataset comes from the same instrument."""
    kinds = {raw_kind(path) for path in sources}
    if len(kinds) == 1:
        kind = kinds.pop()
        if kind:
            return kind
    return "mixed"


def describe_sources(sources) -> str:
    """
    Short label for several datasets converted together, e.g. a Waters
    acquisition folder that holds one .raw folder per sample.
    """
    items = _sources_list(sources)
    kinds = {raw_kind(path) for path in items}
    if len(kinds) == 1 and None not in kinds:
        vendor = VENDOR_LABELS.get(kinds.pop(), "Raw")
    else:
        vendor = "Raw"
    samples = len(items)
    return f"{vendor} · {_set_name(items)} ({samples} datasets)"


# -------------------------------------------------------------- source cache

def _source_files(source: Path) -> list[Path]:
    """Every file that changes what the instrument dataset contains."""
    if source.is_dir():
        try:
            return sorted(p for p in source.rglob("*") if p.is_file())
        except OSError:
            return []

    files = [source]
    if source.suffix.lower() in (".wiff", ".wiff2"):
        # AB SCIEX splits the acquisition into .wiff + .wiff.scan
        for extra in sorted(source.parent.glob(source.name + ".*")):
            if extra.is_file() and extra.name != source.name:
                files.append(extra)
    return files


def source_signature(source) -> str:
    """
    Fingerprint of a raw dataset - or of the datasets converted together:
    absolute path plus the size and mtime of every part.  A changed scan or a
    re-acquisition gets a new cache folder.
    """
    digest = hashlib.sha1()
    for p in (path.expanduser().resolve() for path in _sources_list(source)):
        digest.update(str(p).encode("utf-8", "replace"))
        for item in _source_files(p):
            try:
                stat = item.stat()
            except OSError:
                continue
            name = item.relative_to(p).as_posix() if p.is_dir() else item.name
            digest.update(f"\0{name}\0{stat.st_size}\0{stat.st_mtime_ns}".encode("utf-8", "replace"))
    return digest.hexdigest()


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._-")
    return cleaned or "raw"


def cache_folder(source: Path, output_root: Path) -> Path:
    """
    Cache folder for one dataset, or for a group converted together; a group
    is named after the folder that holds its samples.
    """
    sources = _sources_list(source)
    if len(sources) == 1:
        kind = raw_kind(sources[0]) or "raw"
    else:
        kind = _common_kind(sources)
    signature = source_signature(sources if len(sources) > 1 else sources[0])[:10]
    return output_root / kind / f"{_slug(_set_name(sources))}__{signature}"


def _mzml_files(folder: Path) -> list[Path]:
    try:
        files = list(folder.glob("*.mzML")) + list(folder.glob("*.mzml"))
    except OSError:
        return []
    return sorted({p.resolve() for p in files if p.is_file()},
                  key=lambda p: p.name.lower())


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _completion_marker(folder: Path) -> Path:
    """New completion marker, falling back to one written by old PeakClimber."""
    preferred = folder / ".plx-complete"
    if preferred.is_file():
        return preferred
    legacy = folder / ".peakclimber-complete"
    return legacy if legacy.is_file() else preferred


def _cache_complete(marker: Path, files: list[Path]) -> bool:
    """A cache hit needs the marker and every mzML file it lists."""
    try:
        manifest = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    expected = manifest.get("files")
    if not isinstance(expected, list) or not expected:
        return False
    present = {path.name for path in files}
    return all(str(name) in present for name in expected)


def list_converted(output_root: str | os.PathLike | None = None) -> list[ConvertedDataset]:
    """
    Completed conversions in the cache, newest first.  Reads only the small
    marker files and stats the mzML files, so the browser opens instantly even
    with large Thermo datasets on disk.
    """
    root = Path(output_root) if output_root else default_output_dir()
    root = root.expanduser()
    if not root.is_dir():
        return []

    markers: set[Path] = set()
    try:
        for pattern in ("*/*/.plx-complete", "*/*/.peakclimber-complete"):
            markers.update(root.glob(pattern))
    except OSError:
        return []

    datasets: list[ConvertedDataset] = []
    for marker in sorted(markers):
        try:
            manifest = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict):
            continue

        output_dir = marker.parent
        files = _mzml_files(output_dir)
        if not _cache_complete(marker, files):
            continue

        source_text = str(manifest.get("source") or "").strip()
        source = Path(source_text) if source_text else output_dir
        kind = str(manifest.get("kind") or output_dir.parent.name)
        try:
            created = float(manifest.get("created") or marker.stat().st_mtime)
        except (TypeError, ValueError, OSError):
            created = 0.0
        datasets.append(ConvertedDataset(source, kind, output_dir, files, created))

    datasets.sort(key=lambda dataset: dataset.created, reverse=True)
    return datasets


def remove_converted(dataset: ConvertedDataset,
                     output_root: str | os.PathLike | None = None) -> None:
    """Delete one cached conversion (its marker disappears with the folder)."""
    root = Path(output_root) if output_root else default_output_dir()
    root = root.expanduser()
    output_dir = dataset.output_dir
    if not _is_within(output_dir, root) or output_dir.resolve() == root.resolve():
        raise ValueError("Refusing to delete a folder outside the mzML cache.")
    if output_dir.is_dir():
        shutil.rmtree(output_dir)
    try:
        output_dir.parent.rmdir()  # keep the vendor folder tidy when empty
    except OSError:
        pass


# ----------------------------------------------------------------- scanning

def scan_raw_sources(folder: str | os.PathLike) -> list[Path]:
    """
    Find raw datasets under a folder, without descending into Waters .raw or
    Agilent/Bruker .d folders (their contents are part of the dataset).
    """
    root = Path(folder).expanduser()
    if raw_kind(root) is not None:
        return [root]
    if not root.is_dir():
        return []

    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        remaining = []
        for name in dirnames:
            child = here / name
            if child.suffix.lower() in (".raw", ".d") and raw_kind(child):
                found.append(child)
            else:
                remaining.append(name)
        dirnames[:] = remaining

        for name in filenames:
            child = here / name
            if raw_kind(child):
                found.append(child)

    unique = {p.resolve(): p for p in found}
    return sorted(unique.values(), key=lambda p: (p.suffix.lower(), p.name.lower()))


# ---------------------------------------------------------------- conversion

_SPECTRA_RE = re.compile(r"writing (spectra|chromatograms):\s*(\d+)\s*/\s*(\d+)")
_OUTPUT_RE = re.compile(r"writing output file:\s*(.+)\s*$")
_PROCESSING_RE = re.compile(r"processing file:\s*(.+)\s*$")


def _build_command(exe: Path, source: Path, out_dir: Path) -> list[str]:
    return [
        str(exe),
        str(source),
        "--mzML",
        "--zlib",       # much smaller mzML; pyteomics decodes it transparently
        "-v",           # progress lines ("writing spectra: 1/135715")
        "--outdir", str(out_dir),
    ]


def _clear_folder(folder: Path) -> None:
    """Remove a partial conversion so it cannot be mistaken for a cache hit."""
    for item in folder.iterdir():
        try:
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
        except OSError:
            pass


def _tail(lines: list[str], count: int = 40) -> tuple[str, ...]:
    return tuple(lines[-count:])


def _run_msconvert(command: list[str], log: list[str], progress, cancel) -> None:
    """
    Run msconvert, streaming its output.  msconvert redraws progress with a
    bare carriage return, so the stream is read a character at a time.
    """
    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=0,
            creationflags=creationflags,
        )
    except OSError as exc:
        raise RawConversionError(f"Could not start msconvert: {exc}") from exc

    lines: queue.Queue[str | None] = queue.Queue()

    def read_stream() -> None:
        buffer: list[str] = []
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(1)
            if chunk == "":
                break
            if chunk in "\r\n":
                line = "".join(buffer).strip()
                buffer.clear()
                if line:
                    lines.put(line)
            else:
                buffer.append(chunk)
        line = "".join(buffer).strip()
        if line:
            lines.put(line)
        lines.put(None)

    reader = threading.Thread(target=read_stream, name="msconvert-output", daemon=True)
    reader.start()

    def handle(line: str) -> None:
        match = _SPECTRA_RE.search(line)
        if match:
            done, total = int(match.group(2)), int(match.group(3))
            if total:
                fraction = max(0.0, min(1.0, done / total))
                if progress:
                    progress(fraction, f"Writing mzML… {fraction * 100:.0f}% "
                                      f"({done:,}/{total:,})")
            return
        match = _OUTPUT_RE.search(line)
        if match:
            if progress:
                progress(None, f"Writing {Path(match.group(1)).name}…")
            return
        match = _PROCESSING_RE.search(line)
        if match:
            if progress:
                progress(0.0, f"Reading {Path(match.group(1)).name}…")
            return
        log.append(line)

    while True:
        if cancel is not None and cancel.is_set():
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            raise RawConversionCancelled("The conversion was cancelled.")

        try:
            line = lines.get(timeout=0.1)
        except queue.Empty:
            if proc.poll() is not None and not reader.is_alive():
                break
            continue

        if line is None:
            break
        handle(line)

    code = proc.wait()
    reader.join(timeout=2)
    if code != 0:
        raise RawConversionError(
            f"msconvert stopped with exit code {code}.", _tail(log)
        )


def _group_progress(progress, position: int, total: int, name: str):
    """Turn one dataset's 0..1 progress into the group's overall fraction."""
    prefix = f"{position + 1}/{total} {name}"

    def report(fraction, message):
        text = f"{prefix}: {message}" if message else prefix
        if fraction is None:
            progress(None, text)
            return
        progress((position + fraction) / total, text)

    return report


def convert_raw(
    source,
    *,
    msconvert: str | os.PathLike | None = None,
    output_root: str | os.PathLike | None = None,
    reuse: bool = True,
    progress=None,
    cancel: threading.Event | None = None,
) -> Conversion:
    """
    Convert one Thermo/AB SCIEX/Waters raw dataset to mzML.

    ``source`` may also be a list of datasets that belong to one folder of
    samples (Waters writes one .raw folder per sample).  They are converted
    into a single cache folder, so one mzML appears per sample and the whole
    folder behaves as one multi-sample dataset.

    progress(fraction, message) is called from the calling thread; fraction is
    None when only a message is ready.  Raises MsConvertNotFound,
    RawConversionError or RawConversionCancelled.
    """
    sources = _sources_list(source)
    if not sources:
        raise ValueError("No raw dataset was given.")
    for item in sources:
        if raw_kind(item) is None:
            raise ValueError(
                f"{item.name} is not a supported raw dataset "
                "(Thermo .raw, AB SCIEX .wiff, Waters .raw folder, .d folder)."
            )

    several = len(sources) > 1
    if several:
        kind = _common_kind(sources)
        origin = _set_root(sources)
    else:
        kind = raw_kind(sources[0])
        origin = sources[0]

    exe = find_msconvert(msconvert)
    if exe is None:
        raise MsConvertNotFound(
            "msconvert was not found. Put ProteoWizard beside the app in the "
            "ProteoWizard folder, or choose the executable under "
            "File > Conversion settings…"
        )

    root = Path(output_root) if output_root else default_output_dir()
    root = root.expanduser()
    for item in sources:
        if item.is_dir() and _is_within(root, item):
            raise ValueError(
                "The mzML output folder cannot be inside the raw dataset being "
                "converted: choose a folder beside or outside it."
            )
    root.mkdir(parents=True, exist_ok=True)

    out_dir = cache_folder(sources if several else sources[0], root)
    out_dir.mkdir(parents=True, exist_ok=True)
    existing = _mzml_files(out_dir)

    if reuse and _cache_complete(_completion_marker(out_dir), existing):
        if progress:
            progress(1.0, f"Using the mzML converted earlier from {origin.name}")
        return Conversion(origin, kind, out_dir, existing, cached=True)

    # a failed or cancelled run leaves partial mzML files behind; start clean
    _clear_folder(out_dir)
    marker = out_dir / ".plx-complete"

    total = len(sources)
    commands: list[str] = []
    failures: list[tuple[str, str]] = []
    first_error: RawConversionError | None = None

    for position, item in enumerate(sources):
        command = _build_command(exe, item, out_dir)
        commands.append(" ".join(command))
        log: list[str] = [f"command: {' '.join(command)}"]
        if progress:
            if several:
                progress(position / total,
                         f"Converting {position + 1}/{total} {item.name}…")
                report = _group_progress(progress, position, total, item.name)
            else:
                progress(0.0, f"Converting {item.name} with ProteoWizard…")
                report = progress
        else:
            report = None

        # a failed sample can leave its own partial mzML behind; it must not
        # join the dataset as a half-written sample
        before = {path.name for path in _mzml_files(out_dir)}
        try:
            _run_msconvert(command, log, report, cancel)
        except RawConversionCancelled:
            # do not leave a multi-gigabyte partial file behind after a cancel
            _clear_folder(out_dir)
            raise
        except RawConversionError as err:
            if not several:
                _clear_folder(out_dir)
                raise
            for path in _mzml_files(out_dir):
                if path.name not in before:
                    try:
                        path.unlink()
                    except OSError:
                        pass
            failures.append((item.name, str(err)))
            first_error = first_error or err

    files = _mzml_files(out_dir)
    if not files:
        _clear_folder(out_dir)
        if first_error is not None:
            raise RawConversionError(
                f"msconvert failed for every dataset in {origin.name}.",
                getattr(first_error, "log", ()),
            )
        raise RawConversionError(
            "msconvert finished but wrote no mzML file.", _tail(log)
        )

    marker.write_text(
        json.dumps({
            "source": str(origin.resolve()),
            "sources": [str(item.resolve()) for item in sources],
            "kind": kind,
            "created": time.time(),
            "command": commands,
            "files": [p.name for p in files],
            "failures": [list(entry) for entry in failures],
        }, indent=2),
        encoding="utf-8",
    )
    if progress:
        if several:
            progress(1.0,
                     f"Converted {len(files)} of {total} samples from "
                     f"{origin.name} to mzML")
        else:
            progress(1.0, f"Converted {sources[0].name} to mzML")
    return Conversion(
        origin, kind, out_dir, files, cached=False,
        command=tuple(commands), failures=tuple(failures),
    )
