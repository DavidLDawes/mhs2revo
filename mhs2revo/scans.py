"""Scan results on disk: one directory per scan under MHS_SCAN_DIR, with a manifest.

    <MHS_SCAN_DIR>/<scan_id>/manifest.json
    <MHS_SCAN_DIR>/<scan_id>/view_000_depth.png, view_000.ply, ...

The manifest records what the agent needs to use the files later without asking the
camera again: which camera and settings, each view's files, its calibration, and the
turntable angle if one was given.

Everything an agent can name here (a scan id, a file name) is resolved against the
scan root and refused if it lands outside it - the same confinement mhs2core's
`_read_program_file()` applies to MHS_PROGRAM_DIR. revo-bridge itself writes wherever
it is told, so this module is the only thing keeping captures inside the root.

No MCP, no bridge: plain synchronous file handling, unit-tested directly.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import secrets
import shutil
import struct
from dataclasses import dataclass
from pathlib import Path

MANIFEST = "manifest.json"
MANIFEST_VERSION = 1

_SCAN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_LABEL_RE = re.compile(r"[^a-z0-9]+")


class ScanError(ValueError):
    """A scan or file that doesn't exist, or a name that isn't allowed."""


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


@dataclass
class ScanStore:
    root: Path

    @classmethod
    def open(cls, root: str | os.PathLike) -> "ScanStore":
        path = Path(root)
        path.mkdir(parents=True, exist_ok=True)
        return cls(root=path.resolve(strict=True))

    # ----------------------------------------------------------------- paths

    def _scan_dir(self, scan_id: str) -> Path:
        if not isinstance(scan_id, str) or not _SCAN_ID_RE.match(scan_id):
            raise ScanError(f"invalid scan id {scan_id!r}")
        path = (self.root / scan_id).resolve()
        if path.parent != self.root:
            raise ScanError(f"scan id {scan_id!r} resolves outside MHS_SCAN_DIR - refused")
        return path

    def scan_dir(self, scan_id: str) -> Path:
        """An existing scan's directory."""
        path = self._scan_dir(scan_id)
        if not (path / MANIFEST).is_file():
            raise ScanError(f"no such scan {scan_id!r}")
        return path

    def file_path(self, scan_id: str, name: str) -> Path:
        """A file inside a scan, confined to that scan's directory (no `..`, no
        absolute paths, no symlinks pointing out)."""
        base = self.scan_dir(scan_id)
        if not isinstance(name, str) or not name or "/" in name or "\\" in name:
            raise ScanError(f"invalid file name {name!r}")
        try:
            path = (base / name).resolve(strict=True)
        except FileNotFoundError:
            raise ScanError(f"no file {name!r} in scan {scan_id!r}") from None
        if path.parent != base:
            raise ScanError(f"{name!r} resolves outside scan {scan_id!r} - refused")
        if not path.is_file():
            raise ScanError(f"{name!r} is not a regular file")
        return path

    # -------------------------------------------------------------- manifest

    def create(self, label: str | None = None) -> dict:
        """A new, empty scan. The id is a timestamp plus random suffix, and the
        label (lowercased, non-alphanumerics folded to `-`) if given."""
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        slug = _LABEL_RE.sub("-", (label or "").lower()).strip("-")[:24]
        scan_id = "-".join(p for p in (stamp, slug, secrets.token_hex(2)) if p)
        path = self._scan_dir(scan_id)
        path.mkdir()
        manifest = {
            "manifest_version": MANIFEST_VERSION,
            "scan_id": scan_id,
            "label": label,
            "created": _now(),
            "camera": None,
            "views": [],
        }
        self._write(path, manifest)
        return manifest

    def read(self, scan_id: str) -> dict:
        return json.loads((self.scan_dir(scan_id) / MANIFEST).read_text(encoding="utf-8"))

    def _write(self, path: Path, manifest: dict) -> None:
        tmp = path / (MANIFEST + ".tmp")
        tmp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        os.replace(tmp, path / MANIFEST)

    def next_view_name(self, scan_id: str) -> str:
        return f"view_{len(self.read(scan_id)['views']):03d}"

    def add_view(self, scan_id: str, view: dict, camera: dict | None = None) -> dict:
        """Append one capture's record. File paths in `view["files"]` are stored
        relative to the scan directory, so a scan can be moved or copied as a unit."""
        path = self.scan_dir(scan_id)
        manifest = self.read(scan_id)
        files = []
        for f in view.get("files", []):
            file_path = Path(f["path"]).resolve()
            if file_path.parent != path:
                raise ScanError(f"capture wrote {f['path']!r} outside scan {scan_id!r}")
            files.append({**f, "path": file_path.name})
        manifest["views"].append({**view, "files": files, "captured": _now()})
        if camera is not None and manifest.get("camera") is None:
            manifest["camera"] = camera
        self._write(path, manifest)
        return manifest

    def list(self) -> list[dict]:
        scans = []
        for entry in sorted(self.root.iterdir()):
            if entry.is_dir() and (entry / MANIFEST).is_file():
                try:
                    m = json.loads((entry / MANIFEST).read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                scans.append({
                    "scan_id": m.get("scan_id", entry.name),
                    "label": m.get("label"),
                    "created": m.get("created"),
                    "views": len(m.get("views", [])),
                })
        return scans

    def delete(self, scan_id: str) -> None:
        shutil.rmtree(self.scan_dir(scan_id))

    # ------------------------------------------------------------ file info

    def describe_file(self, scan_id: str, name: str) -> dict:
        path = self.file_path(scan_id, name)
        info = {
            "scan_id": scan_id,
            "name": name,
            "path": str(path),
            "bytes": path.stat().st_size,
            "sha256": _sha256(path),
        }
        if path.suffix.lower() == ".ply":
            info["ply"] = ply_summary(path)
        return info


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ply_summary(path: Path) -> dict:
    """Header facts, plus the bounding box of x/y/z for the SDK's layouts (binary
    little-endian or ascii, float x y z first). Unknown layouts give header facts only."""
    with open(path, "rb") as f:
        header_lines = []
        while True:
            line = f.readline()
            if not line:
                return {"error": "no end_header"}
            text = line.decode("ascii", errors="replace").strip()
            header_lines.append(text)
            if text == "end_header":
                break
            if len(header_lines) > 200:
                return {"error": "header too long"}

        fmt = next((l.split()[1] for l in header_lines if l.startswith("format ")), None)
        vertices = 0
        props: list[tuple[str, str]] = []
        in_vertex = False
        for l in header_lines:
            parts = l.split()
            if parts[:1] == ["element"]:
                in_vertex = len(parts) == 3 and parts[1] == "vertex"
                if in_vertex:
                    vertices = int(parts[2])
            elif parts[:1] == ["property"] and in_vertex and len(parts) == 3:
                props.append((parts[1], parts[2]))

        summary: dict = {
            "format": fmt,
            "vertices": vertices,
            "properties": [name for _, name in props],
            "has_color": any(name == "red" for _, name in props),
            "has_normals": any(name == "nx" for _, name in props),
        }
        if vertices == 0 or [n for _, n in props[:3]] != ["x", "y", "z"]:
            return summary

        sizes = {"float": 4, "uchar": 1, "char": 1, "short": 2, "ushort": 2, "int": 4, "uint": 4, "double": 8}
        codes = {"float": "f", "uchar": "B", "char": "b", "short": "h", "ushort": "H", "int": "i", "uint": "I", "double": "d"}
        if any(t not in sizes for t, _ in props):
            return summary

        lo = [float("inf")] * 3
        hi = [float("-inf")] * 3
        if fmt == "binary_little_endian":
            record = struct.Struct("<" + "".join(codes[t] for t, _ in props))
            data = f.read(record.size * vertices)
            if len(data) < record.size * vertices:
                summary["error"] = "file shorter than the header says"
                return summary
            for values in record.iter_unpack(data):
                for i in range(3):
                    v = values[i]
                    if v < lo[i]:
                        lo[i] = v
                    if v > hi[i]:
                        hi[i] = v
        elif fmt == "ascii":
            for _ in range(vertices):
                parts = f.readline().split()
                for i in range(3):
                    v = float(parts[i])
                    lo[i] = min(lo[i], v)
                    hi[i] = max(hi[i], v)
        else:
            return summary

        summary["bbox_min"] = lo
        summary["bbox_max"] = hi
        return summary
