"""终端应急归档测试：布局规划、容量拒绝、落盘占用、失败保留、离线取图。"""
import hashlib
import io
import json
import os
import shutil

import pytest

import archive as arc
import app as web
from planner import CHUNK_SIZE

DATA_3 = bytes(range(256)) * 40 + b"tail"          # 3 块
DATA_4 = bytes(range(256)) * 60 + b"four"          # 4 块


@pytest.fixture
def client(tmp_path, monkeypatch):
    store = arc.ArchiveStore(tmp_path / "archive")
    monkeypatch.setattr(web, "ARCHIVE", store)
    with web.LOCK:
        web.STATE.clear()
        web.STATE.update(web._fresh_state())
    web.app.config.update(TESTING=True)
    return web.app.test_client()


def _upload(client, data=DATA_4, name="new.png"):
    return client.post("/upload", data={"image": (io.BytesIO(data), name)},
                       content_type="multipart/form-data", follow_redirects=True)


def _all_verified_terminals(client, count=3, data=DATA_4):
    _upload(client, data)
    n = web.STATE["image"]["n_chunks"]
    form = {}
    for i in range(count):
        form[f"enable_{i}"] = "on"
        form[f"name_{i}"] = f"T{i + 1}"
        form[f"recv_{i}"] = [str(c) for c in range(1, n + 1)]
    return client.post("/terminals", data=form, follow_redirects=True)


def _archive(client, caps, read_limit, count=None):
    count = count if count is not None else len(caps)
    form = {"read_limit": str(read_limit)}
    for i, cap in enumerate(caps):
        form[f"archive_station_{i}"] = "on"
        form[f"capacity_{i}"] = str(cap)
    return client.post("/archive", data=form, follow_redirects=True)


def _manifest(client):
    return web.ARCHIVE.manifest


# ---------- 布局规划 ----------

def test_plan_replica_survives_any_offline():
    layout = arc.plan_layout(3, [3, 3], read_limit=1)
    assert layout is not None
    assert all(b["method"] == "replica" for b in layout["blocks"])
    assert arc.validate_layout(layout, [3, 3])
    for off in (None, 0, 1):
        for b in layout["blocks"]:
            assert len(arc.recovery_reads(b, off)) == 1


def test_plan_xor_uses_three_stations_and_reads_two_when_offline():
    layout = arc.plan_layout(4, [2, 2, 2], read_limit=2)
    assert layout is not None
    assert all(b["method"] == "xor" for b in layout["blocks"])
    assert layout["station_usage"] == [2, 2, 2]
    # 某块所在站离线时读 2 块（另一原块 + 校验），其余 1 块。
    for b in layout["blocks"]:
        assert len(arc.recovery_reads(b, None)) == 1
        offline = b["station"]
        assert len(arc.recovery_reads(b, offline)) == 2


def test_plan_read_limit_one_forbids_xor():
    # 容量上异或够用，但读取上限为 1 时异或块无法容忍自身站离线。
    assert arc.plan_layout(4, [2, 2, 2], read_limit=1) is None


def test_plan_insufficient_capacity():
    assert arc.plan_layout(4, [3, 3], read_limit=1) is None
    assert arc.plan_layout(4, [2, 2], read_limit=2) is None


def test_plan_invalid_inputs():
    with pytest.raises(ValueError):
        arc.plan_layout(3, [3, 3], read_limit=3)
    with pytest.raises(ValueError):
        arc.plan_layout(0, [3, 3], read_limit=1)


# ---------- 容量拒绝 ----------

def test_archive_rejected_when_capacity_too_small(client):
    _all_verified_terminals(client)
    r = _archive(client, [3, 3], read_limit=1)
    assert "归档失败".encode() in r.data
    assert "已保留上次成功的归档".encode() in r.data
    assert _manifest(client) is None
    assert not (web.ARCHIVE.root / "current.json").exists()


def test_archive_rejects_unverified_terminal(client):
    _upload(client, DATA_3)
    # 两台都只收部分块，均未校验通过
    client.post("/terminals", data={
        "enable_0": "on", "name_0": "T1", "recv_0": ["1", "2"],
        "enable_1": "on", "name_1": "T2", "recv_1": ["1"],
    }, follow_redirects=True)
    r = _archive(client, [3, 3], read_limit=1)
    assert "只有已校验通过".encode() in r.data
    assert _manifest(client) is None


def test_archive_rejects_bad_read_limit(client):
    _all_verified_terminals(client)
    r = _archive(client, [3, 3], read_limit=0)
    assert "读取上限只能是 1 或 2".encode() in r.data
    assert _manifest(client) is None


# ---------- 落盘与实际占用 ----------

def test_archive_writes_station_dirs_and_reported_usage(client):
    _all_verified_terminals(client, data=DATA_3)
    r = _archive(client, [3, 3], read_limit=1)
    assert "归档完成".encode() in r.data
    mf = _manifest(client)
    assert mf is not None
    assert [s["used"] for s in mf["stations"]] == [3, 3]
    for s in mf["stations"]:
        d = web.ARCHIVE.root / s["dir"]
        files = list(d.glob("*.bin"))
        assert len(files) == s["used"]
        assert all(f.stat().st_size == CHUNK_SIZE for f in files)
    # 页面显示实际占用
    assert "实际占用".encode() in client.get("/").data


def test_archive_xor_layout_stores_parity_files(client):
    _all_verified_terminals(client)
    _archive(client, [2, 2, 2], read_limit=2)
    mf = _manifest(client)
    assert all(b["method"] == "xor" for b in mf["blocks"])
    all_files = []
    for s in mf["stations"]:
        all_files += [p.name for p in (web.ARCHIVE.root / s["dir"]).glob("*.bin")]
    parities = [f for f in all_files if f.startswith("parity-")]
    assert len(parities) == mf["image"]["n_chunks"] // 2
    assert sum(s["used"] for s in mf["stations"]) == 6


# ---------- 失败保留上一次归档 ----------

def test_failed_archive_keeps_previous_generation(client):
    _all_verified_terminals(client, data=DATA_3)
    _archive(client, [3, 3], read_limit=1)
    first = _manifest(client)
    assert first is not None
    r = _archive(client, [2, 2], read_limit=1)  # 容量不足，应失败
    assert "归档失败".encode() in r.data
    assert _manifest(client)["generation"] == first["generation"]
    # 旧归档仍可取图
    assert client.get("/image/download").data == DATA_3


# ---------- 离线取图 ----------

def test_download_uses_archive_when_center_offline(client):
    _all_verified_terminals(client)
    _archive(client, [2, 2, 2], read_limit=2)
    with web.LOCK:
        web.STATE["image"] = None  # 模拟重启后上传图不在内存里
    client.post("/simulate", data={"center_offline": "on"}, follow_redirects=True)
    dl = client.get("/image/download")
    assert dl.status_code == 200
    assert dl.data == DATA_4
    assert hashlib.sha256(dl.data).hexdigest() == \
        _manifest(client)["image"]["sha256"]


def test_download_with_station_offline_and_center_offline(client):
    _all_verified_terminals(client)
    _archive(client, [2, 2, 2], read_limit=2)
    with web.LOCK:
        web.STATE["image"] = None
    for off in range(3):
        client.post("/simulate", data={"center_offline": "on",
                                       "offline_station": str(off)},
                    follow_redirects=True)
        dl = client.get("/image/download")
        assert dl.status_code == 200
        assert dl.data == DATA_4


def test_download_does_not_read_offline_station(client):
    _all_verified_terminals(client)
    _archive(client, [2, 2, 2], read_limit=2)
    with web.LOCK:
        web.STATE["image"] = None
    mf = _manifest(client)
    # 把 S2 的目录整个删掉：取图若碰到它就会失败。
    shutil.rmtree(web.ARCHIVE.root / mf["stations"][1]["dir"])
    client.post("/simulate", data={"center_offline": "on",
                                   "offline_station": "1"},
                follow_redirects=True)
    dl = client.get("/image/download")
    assert dl.status_code == 200
    assert dl.data == DATA_4


def test_center_offline_without_archive_is_rejected(client):
    client.post("/simulate", data={"center_offline": "on"}, follow_redirects=True)
    dl = client.get("/image/download")
    assert dl.status_code == 302
    page = client.get("/")
    assert "尚无可用归档".encode() in page.data


# ---------- 单独取回原块与读取块数 ----------

def test_retrieve_block_read_count_reporting(client):
    _all_verified_terminals(client)
    _archive(client, [2, 2, 2], read_limit=2)
    mf = _manifest(client)
    entry = mf["blocks"][0]
    # 全在线读 1 块
    r = client.post("/archive/block", data={"block": "1"}, follow_redirects=True)
    assert "实际读取 1 块".encode() in r.data
    # 让本块所在站离线，异或布局应读 2 块
    own = entry["own"]["station"]
    r = client.post("/archive/block",
                    data={"block": "1", "offline_station": str(own)},
                    follow_redirects=True)
    assert "实际读取 2 块".encode() in r.data
    # 取回内容正确
    dl = client.get("/archive/block/download")
    assert dl.data == DATA_4[:CHUNK_SIZE]


def test_retrieve_last_block_truncated_to_original_length(client):
    _all_verified_terminals(client, data=DATA_3)
    _archive(client, [3, 3], read_limit=1)
    r = client.post("/archive/block", data={"block": "3"}, follow_redirects=True)
    assert f"返回 {len(DATA_3) - 2 * CHUNK_SIZE} 字节".encode() in r.data
    dl = client.get("/archive/block/download")
    assert dl.data == DATA_3[2 * CHUNK_SIZE:]


# ---------- 重启后仍可用 ----------

def test_reload_archive_after_restart(client, tmp_path):
    _all_verified_terminals(client)
    _archive(client, [2, 2, 2], read_limit=2)
    gen = _manifest(client)["generation"]
    root = web.ARCHIVE.root
    # 重启：清空内存状态、重建 store，上传图也不在
    with web.LOCK:
        web.STATE.clear()
        web.STATE.update(web._fresh_state())
    web.ARCHIVE = arc.ArchiveStore(root)
    assert web.ARCHIVE.manifest["generation"] == gen
    client.post("/simulate", data={"center_offline": "on",
                                   "offline_station": "1"},
                follow_redirects=True)
    dl = client.get("/image/download")
    assert dl.status_code == 200 and dl.data == DATA_4


def test_corrupt_archive_manifest_reported(client, tmp_path):
    root = web.ARCHIVE.root
    root.mkdir(parents=True, exist_ok=True)
    (root / "current.json").write_text("{not json", encoding="utf-8")
    store = arc.ArchiveStore(root)
    assert store.manifest is None
    assert "读取失败" in store.load_error


# ---------- 页面 ----------

def test_index_renders_archive_panel(client):
    _all_verified_terminals(client)
    _archive(client, [2, 2, 2], read_limit=2)
    page = client.get("/").data
    assert "终端应急归档".encode() in page
    assert "故障模拟".encode() in page
    assert "单独取回原块".encode() in page
