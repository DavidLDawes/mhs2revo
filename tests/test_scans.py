"""ScanStore: manifests, and confinement of every agent-supplied name to MHS_SCAN_DIR."""

import json
import os
import struct

import pytest

from mhs2revo.scans import MANIFEST, ScanError, ScanStore, ply_summary


@pytest.fixture
def store(tmp_path):
    return ScanStore.open(tmp_path / "scans")


def write_ply(path, points, binary=True):
    header = (
        f"ply\nformat {'binary_little_endian' if binary else 'ascii'} 1.0\n"
        f"element vertex {len(points)}\nproperty float x\nproperty float y\nproperty float z\n"
        "property float nx\nproperty float ny\nproperty float nz\nend_header\n"
    )
    with open(path, "wb") as f:
        f.write(header.encode())
        for x, y, z in points:
            if binary:
                f.write(struct.pack("<6f", x, y, z, 0, 0, 1))
            else:
                f.write(f"{x} {y} {z} 0 0 1\n".encode())


def test_create_and_read(store):
    m = store.create("Red Cube #1")
    assert "red-cube-1" in m["scan_id"]
    assert store.read(m["scan_id"])["views"] == []
    assert store.next_view_name(m["scan_id"]) == "view_000"
    assert [s["scan_id"] for s in store.list()] == [m["scan_id"]]


def test_add_view_stores_relative_paths(store):
    scan_id = store.create()["scan_id"]
    d = store.scan_dir(scan_id)
    (d / "view_000.ply").write_bytes(b"x")
    m = store.add_view(scan_id, {"name": "view_000", "files": [{"kind": "ply", "path": str(d / "view_000.ply")}]},
                       camera={"serial": "S1"})
    assert m["views"][0]["files"][0]["path"] == "view_000.ply"
    assert m["camera"] == {"serial": "S1"}
    assert store.next_view_name(scan_id) == "view_001"
    # the camera record is kept from the first view
    m = store.add_view(scan_id, {"name": "view_001", "files": []}, camera={"serial": "S2"})
    assert m["camera"] == {"serial": "S1"}


def test_add_view_rejects_files_outside_the_scan(store, tmp_path):
    scan_id = store.create()["scan_id"]
    outside = tmp_path / "elsewhere.ply"
    outside.write_bytes(b"x")
    with pytest.raises(ScanError):
        store.add_view(scan_id, {"name": "v", "files": [{"kind": "ply", "path": str(outside)}]})


@pytest.mark.parametrize("bad", ["", "..", "../x", "a/b", "A", "x" * 70, "/abs", "C:\\x", None])
def test_invalid_scan_ids(store, bad):
    with pytest.raises(ScanError):
        store.scan_dir(bad)


def test_unknown_scan(store):
    with pytest.raises(ScanError, match="no such scan"):
        store.read("nope")


def test_file_path_confinement(store, tmp_path):
    scan_id = store.create()["scan_id"]
    d = store.scan_dir(scan_id)
    (d / "ok.png").write_bytes(b"png")
    (tmp_path / "secret.txt").write_text("secret")

    assert store.file_path(scan_id, "ok.png") == (d / "ok.png").resolve()
    for bad in ["../secret.txt", "..\\secret.txt", str(tmp_path / "secret.txt"), "", "missing.png", "."]:
        with pytest.raises(ScanError):
            store.file_path(scan_id, bad)


def test_symlink_out_is_refused(store, tmp_path):
    scan_id = store.create()["scan_id"]
    target = tmp_path / "secret.txt"
    target.write_text("secret")
    link = store.scan_dir(scan_id) / "link.txt"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("creating symlinks isn't permitted here")
    with pytest.raises(ScanError, match="outside"):
        store.file_path(scan_id, "link.txt")


def test_delete(store):
    scan_id = store.create()["scan_id"]
    store.delete(scan_id)
    assert store.list() == []
    with pytest.raises(ScanError):
        store.delete(scan_id)


def test_list_skips_broken_manifests(store):
    good = store.create()["scan_id"]
    broken = store.root / "broken"
    broken.mkdir()
    (broken / MANIFEST).write_text("{not json")
    assert [s["scan_id"] for s in store.list()] == [good]


@pytest.mark.parametrize("binary", [True, False])
def test_ply_summary_bbox(tmp_path, binary):
    path = tmp_path / "c.ply"
    write_ply(path, [(1, 2, 3), (-1, 5, 300), (0, 0, 50)], binary=binary)
    s = ply_summary(path)
    assert s["vertices"] == 3
    assert s["has_normals"] and not s["has_color"]
    assert s["bbox_min"] == [-1, 0, 3]
    assert s["bbox_max"] == [1, 5, 300]


def test_ply_summary_truncated(tmp_path):
    path = tmp_path / "t.ply"
    write_ply(path, [(1, 2, 3), (4, 5, 6)])
    data = path.read_bytes()
    path.write_bytes(data[:-10])
    assert "error" in ply_summary(path)


def test_describe_file(store):
    scan_id = store.create()["scan_id"]
    write_ply(store.scan_dir(scan_id) / "v.ply", [(0, 0, 1)])
    info = store.describe_file(scan_id, "v.ply")
    assert info["bytes"] > 0 and len(info["sha256"]) == 64
    assert info["ply"]["vertices"] == 1
    json.dumps(info)  # serializable as a resource
