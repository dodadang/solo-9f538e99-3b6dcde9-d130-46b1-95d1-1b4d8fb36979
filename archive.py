"""终端应急归档：布局规划、分站落盘、离线取块与离线拼图。

布局约定（n 个原块，m 个归档站，每站最多存 cap 个 4 KiB 块）：

- 双站副本：一个原块在两个不同站各存一份。任一站离线时另一个站可直接读回，
  取回一个原块读 1 块。读取上限为 1 或 2 时都可用。
- 异或配对：两个原块 a、b 与校验块 a⊕b 分存于三个不同站。正常直接读 1 块；
  若本块所在站离线，则读另一原块 + 校验块并异或还原，共读 2 块。因此只有
  读取上限为 2 时才可用。
- 每个原块只能选一种存法，不能既做副本又参与配对。
- 布局须容忍任一归档站离线：对每个站单独离线的情况，每个原块都能在读取
  上限内取回。

归档按代（generation）写入 ``<root>/generations/<gen>/station-<i>/``，全部
文件写完后才原子替换 ``<root>/current.json``。因此规划失败或写盘失败都不会
破坏上一次成功的归档。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import uuid
from pathlib import Path

from planner import CHUNK_SIZE, MAX_CHUNKS

MIN_ARCHIVE_STATIONS = 2
MAX_ARCHIVE_STATIONS = 4
READ_LIMITS = (1, 2)
MANIFEST_VERSION = 1


class ArchiveError(Exception):
    """归档布局不可行或归档读写失败。"""


# ---------------------------------------------------------------------------
# 布局规划
# ---------------------------------------------------------------------------

def _min_slots(k: int, allow_xor: bool) -> int:
    """k 个未安排原块所需的最少存储块数（乐观下界，仅用于剪枝）。"""
    if not allow_xor:
        return 2 * k
    return 3 * (k // 2) + (2 if k % 2 else 0)


def plan_layout(n_chunks: int, capacities, read_limit: int):
    """求一套满足容量与读取上限、且容忍任一站离线的布局。

    返回 ``{"read_limit", "n_chunks", "blocks", "station_usage"}``；
    无可行布局返回 ``None``。``blocks`` 中每个原块恰有一个条目。
    """
    if read_limit not in READ_LIMITS:
        raise ValueError("取回一个原块的读取上限只能是 1 或 2 块")
    if not (1 <= int(n_chunks) <= MAX_CHUNKS):
        raise ValueError(f"原块数须在 1~{MAX_CHUNKS} 之间")
    n_chunks = int(n_chunks)
    caps = tuple(int(c) for c in capacities)
    m = len(caps)
    if m < MIN_ARCHIVE_STATIONS:
        return None
    if any(c < 0 for c in caps):
        return None

    # 两个站无法把 a、b、校验分存三处，故读取上限 2 时 m>=3 才可能用异或。
    allow_xor = read_limit == 2 and m >= 3
    failed = set()          # (剩余块数, 各站剩余容量) -> 已证实无解
    actions = []            # 依次为 replica 或 xor 动作
    all_stations = range(m)

    def dfs(k: int, caps_now: tuple) -> bool:
        if k == 0:
            return True
        key = (k, caps_now)
        if key in failed:
            return False
        if sum(caps_now) < _min_slots(k, allow_xor):
            failed.add(key)
            return False

        # 读取上限为 2 时优先配对，占用更省（两块共用三份存储）。
        if allow_xor and k >= 2:
            for a in all_stations:              # 当前块所在站
                if caps_now[a] < 1:
                    continue
                for b in range(a + 1, m):       # 配对块所在站（a<b 去重）
                    if caps_now[b] < 1:
                        continue
                    for p in all_stations:      # 校验块所在站
                        if p == a or p == b or caps_now[p] < 1:
                            continue
                        nxt = list(caps_now)
                        nxt[a] -= 1
                        nxt[b] -= 1
                        nxt[p] -= 1
                        # 固定当前块放 a、配对块放 b、校验放 p。
                        actions.append(("xor", a, b, p))
                        if dfs(k - 2, tuple(nxt)):
                            return True
                        actions.pop()

        # 双站副本。
        for a in all_stations:
            if caps_now[a] < 1:
                continue
            for b in range(a + 1, m):
                if caps_now[b] < 1:
                    continue
                nxt = list(caps_now)
                nxt[a] -= 1
                nxt[b] -= 1
                actions.append(("replica", a, b))
                if dfs(k - 1, tuple(nxt)):
                    return True
                actions.pop()

        failed.add(key)
        return False

    if not dfs(n_chunks, caps):
        return None

    blocks = []
    usage = [0] * m
    i = 0
    for act in actions:
        if act[0] == "replica":
            _, s1, s2 = act
            blocks.append({"block": i, "method": "replica", "stations": [s1, s2]})
            usage[s1] += 1
            usage[s2] += 1
            i += 1
        else:
            _, sa, sb, sp = act
            peer = i + 1
            blocks.append({
                "block": i, "method": "xor", "peer": peer,
                "station": sa, "peer_station": sb, "parity_station": sp,
            })
            blocks.append({
                "block": peer, "method": "xor", "peer": i,
                "station": sb, "peer_station": sa, "parity_station": sp,
            })
            usage[sa] += 1
            usage[sb] += 1
            usage[sp] += 1
            i += 2
    if i != n_chunks:
        raise AssertionError("布局块数不一致")

    layout = {
        "read_limit": read_limit,
        "n_chunks": n_chunks,
        "blocks": blocks,
        "station_usage": usage,
    }
    if not validate_layout(layout, caps):
        return None
    return layout


def recovery_reads(block_entry, offline_station):
    """某个原块在给定离线站下的取回方式。

    返回读取引用列表（1 或 2 项）；无法取回返回 ``None``。``offline_station``
    为 ``None`` 表示全部在线。
    """
    if block_entry["method"] == "replica":
        for s in block_entry["stations"]:
            if s != offline_station:
                return [{"type": "block", "block": block_entry["block"], "station": s}]
        return None
    if block_entry["station"] != offline_station:
        return [{"type": "block", "block": block_entry["block"],
                 "station": block_entry["station"]}]
    if (block_entry["peer_station"] == offline_station
            or block_entry["parity_station"] == offline_station):
        return None
    pair = tuple(sorted((block_entry["block"], block_entry["peer"])))
    return [
        {"type": "block", "block": block_entry["peer"],
         "station": block_entry["peer_station"]},
        {"type": "parity", "pair": pair,
         "station": block_entry["parity_station"]},
    ]


def validate_layout(layout, capacities) -> bool:
    """独立复核布局：存法合法、容量不超、任一单站离线都可在读取上限内取回。"""
    n = layout.get("n_chunks")
    blocks = layout.get("blocks") or []
    read_limit = layout.get("read_limit")
    m = len(capacities)
    if read_limit not in READ_LIMITS or not isinstance(n, int) or n < 1:
        return False
    if len(blocks) != n:
        return False
    if sorted(e.get("block") for e in blocks) != list(range(n)):
        return False

    usage = [0] * m
    parity_seen = set()
    for e in blocks:
        if e["method"] == "replica":
            ss = e.get("stations") or []
            if len(ss) != 2 or ss[0] == ss[1]:
                return False
            if any(not (0 <= s < m) for s in ss):
                return False
            usage[ss[0]] += 1
            usage[ss[1]] += 1
        elif e["method"] == "xor":
            trio = [e.get("station"), e.get("peer_station"), e.get("parity_station")]
            if any(not (0 <= s < m) for s in trio) or len(set(trio)) != 3:
                return False
            peer = e.get("peer")
            if not isinstance(peer, int) or not (0 <= peer < n) or peer == e["block"]:
                return False
            other = blocks[peer]
            if other.get("method") != "xor" or other.get("peer") != e["block"]:
                return False
            # 配对双方对三站的分工必须一致。
            if (other.get("station") != e["peer_station"]
                    or other.get("peer_station") != e["station"]
                    or other.get("parity_station") != e["parity_station"]):
                return False
            pair = tuple(sorted((e["block"], peer)))
            if pair not in parity_seen:
                parity_seen.add(pair)
                usage[e["parity_station"]] += 1
            usage[e["station"]] += 1
        else:
            return False

    if any(u > c for u, c in zip(usage, capacities)):
        return False
    if read_limit == 1 and any(e["method"] == "xor" for e in blocks):
        return False
    for offline in [None, *range(m)]:
        for e in blocks:
            reads = recovery_reads(e, offline)
            if reads is None or len(reads) > read_limit:
                return False
    return True


# ---------------------------------------------------------------------------
# 归档存储
# ---------------------------------------------------------------------------

def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b))


def _block_filename(block_index: int) -> str:
    return f"block-{block_index + 1:03d}.bin"


def _parity_filename(a: int, b: int) -> str:
    lo, hi = sorted((a, b))
    return f"parity-{lo + 1:03d}-{hi + 1:03d}.bin"


class ArchiveStore:
    """一次成功归档 = 一代目录 + 原子提交的 current.json。"""

    def __init__(self, root):
        self.root = Path(root)
        self.manifest_path = self.root / "current.json"
        self.manifest = None
        self.load_error = None
        self.reload()

    # -- 清单 -------------------------------------------------------------

    def reload(self):
        self.manifest = None
        self.load_error = None
        if not self.manifest_path.exists():
            return
        try:
            with open(self.manifest_path, encoding="utf-8") as f:
                mf = json.load(f)
            if not isinstance(mf, dict) or mf.get("version") != MANIFEST_VERSION:
                raise ValueError("清单版本不支持")
            if not mf.get("generation") or not mf.get("blocks"):
                raise ValueError("清单内容不完整")
            self.manifest = mf
        except (OSError, ValueError, json.JSONDecodeError) as e:
            self.load_error = f"归档清单读取失败：{e}"

    # -- 建立归档 ---------------------------------------------------------

    def create_archive(self, image, stations, read_limit):
        """规划并落盘。失败抛 ArchiveError，已有清单与目录不受影响。"""
        n = int(image["n_chunks"])
        chunks = image.get("chunks")
        if not chunks or len(chunks) != n:
            raise ArchiveError("上传图块数据不完整")
        if any(len(c) != CHUNK_SIZE for c in chunks):
            raise ArchiveError("存在长度不是 4 KiB 的块，无法归档")
        if read_limit not in READ_LIMITS:
            raise ArchiveError("取回一个原块的读取上限只能是 1 或 2 块")
        if not (MIN_ARCHIVE_STATIONS <= len(stations) <= MAX_ARCHIVE_STATIONS):
            raise ArchiveError(
                f"归档站数须为 {MIN_ARCHIVE_STATIONS}~{MAX_ARCHIVE_STATIONS} 个")
        seen_terms = set()
        clean_stations = []
        for s in stations:
            ti = int(s["terminal_index"])
            cap = int(s["capacity"])
            if ti in seen_terms:
                raise ArchiveError("同一终端不能重复选为归档站")
            seen_terms.add(ti)
            if not (0 <= cap <= MAX_CHUNKS):
                raise ArchiveError(f"归档站容量须为 0~{MAX_CHUNKS} 个 4 KiB 块")
            clean_stations.append({
                "terminal_index": ti,
                "name": str(s.get("name") or f"S{len(clean_stations) + 1}"),
                "capacity": cap,
            })
        caps = [s["capacity"] for s in clean_stations]
        layout = plan_layout(n, caps, read_limit)
        if layout is None:
            raise ArchiveError(
                f"在容量 {caps}、读取上限 {read_limit} 块下，没有能容忍任一归档站"
                "离线的布局")

        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise ArchiveError(f"无法创建归档目录：{e}") from e

        generation = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:8]
        gen_rel = f"generations/{generation}"
        staging = self.root / (".staging-" + generation)
        gen_dir = self.root / "generations" / generation
        committed = False
        try:
            gen_dir.parent.mkdir(parents=True, exist_ok=True)
            for i in range(len(clean_stations)):
                (staging / f"station-{i}").mkdir(parents=True, exist_ok=False)

            blocks, units = self._build_units(layout, chunks)
            for station_index, filename, payload in units:
                (staging / f"station-{station_index}" / filename).write_bytes(payload)

            os.replace(staging, gen_dir)
            committed = True

            manifest = {
                "version": MANIFEST_VERSION,
                "generation": generation,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "image": {
                    "name": image.get("name") or "image.bin",
                    "size": int(image["size"]),
                    "sha256": image["sha256"],
                    "n_chunks": n,
                    "chunk_size": CHUNK_SIZE,
                },
                "read_limit": read_limit,
                "stations": [
                    {
                        "index": i,
                        "terminal_index": s["terminal_index"],
                        "name": s["name"],
                        "capacity": s["capacity"],
                        "used": layout["station_usage"][i],
                        "dir": f"{gen_rel}/station-{i}",
                    }
                    for i, s in enumerate(clean_stations)
                ],
                "blocks": blocks,
            }
            self._commit_manifest(manifest)
            self.manifest = manifest
            self.load_error = None
            self._cleanup_generations(generation)
            return manifest
        except ArchiveError:
            raise
        except OSError as e:
            raise ArchiveError(f"归档写入失败：{e}") from e
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            if not committed:
                if gen_dir.exists():
                    shutil.rmtree(gen_dir, ignore_errors=True)
            elif not self._manifest_points_to(generation):
                # 清单提交失败：新代不可用，删掉以免挤占上一代的保留位。
                shutil.rmtree(gen_dir, ignore_errors=True)

    def _manifest_points_to(self, generation) -> bool:
        try:
            with open(self.manifest_path, encoding="utf-8") as f:
                return json.load(f).get("generation") == generation
        except (OSError, ValueError, json.JSONDecodeError):
            return False

    def _build_units(self, layout, chunks):
        """把布局展开为待写文件，并给每个块条目补上文件名引用。"""
        blocks = []
        units = []
        parity_done = set()
        for e in layout["blocks"]:
            b = e["block"]
            if e["method"] == "replica":
                stores = []
                for s in e["stations"]:
                    fn = _block_filename(b)
                    stores.append({"station": s, "file": fn})
                    units.append((s, fn, chunks[b]))
                blocks.append({"block": b, "method": "replica", "stores": stores})
            else:
                pb = e["peer"]
                pair = tuple(sorted((b, pb)))
                own_fn = _block_filename(b)
                peer_fn = _block_filename(pb)
                par_fn = _parity_filename(*pair)
                units.append((e["station"], own_fn, chunks[b]))
                if pair not in parity_done:
                    parity_done.add(pair)
                    units.append((e["parity_station"], par_fn,
                                  _xor(chunks[pair[0]], chunks[pair[1]])))
                blocks.append({
                    "block": b,
                    "method": "xor",
                    "peer": pb,
                    "own": {"station": e["station"], "file": own_fn},
                    "peer_store": {"station": e["peer_station"], "file": peer_fn},
                    "parity": {"station": e["parity_station"], "file": par_fn},
                })
        blocks.sort(key=lambda x: x["block"])
        return blocks, units

    def _commit_manifest(self, manifest):
        tmp = self.root / (".current-" + manifest["generation"] + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.manifest_path)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    def _cleanup_generations(self, current):
        """保留当前代和上一代，其余清理；清理失败不影响归档。"""
        gens_dir = self.root / "generations"
        try:
            gens = sorted((p for p in gens_dir.iterdir() if p.is_dir()),
                          key=lambda p: p.name, reverse=True)
        except OSError:
            return
        keep_previous = True
        for p in gens:
            if p.name == current:
                continue
            if keep_previous:
                keep_previous = False
                continue
            shutil.rmtree(p, ignore_errors=True)

    # -- 读取 -------------------------------------------------------------

    def _require_manifest(self):
        if self.manifest is None:
            raise ArchiveError(self.load_error or "尚无可用归档")
        return self.manifest

    def _station_dir(self, station_index):
        mf = self._require_manifest()
        return self.root / mf["stations"][station_index]["dir"]

    def _read(self, station_index, filename) -> bytes:
        path = self._station_dir(station_index) / filename
        try:
            data = path.read_bytes()
        except OSError as e:
            raise ArchiveError(f"读取归档文件失败：{path}（{e}）") from e
        if len(data) != CHUNK_SIZE:
            raise ArchiveError(f"归档文件长度异常：{path}")
        return data

    def _entry(self, block_index):
        mf = self._require_manifest()
        n = mf["image"]["n_chunks"]
        if not (0 <= block_index < n):
            raise ArchiveError(f"块号须在 1~{n} 之间")
        return mf["blocks"][block_index]

    def _block_reads(self, entry, offline_station):
        """给出取回一个原块需要的实际文件读取引用。"""
        if entry["method"] == "replica":
            for store in entry["stores"]:
                if store["station"] != offline_station:
                    return [{"type": "block", "block": entry["block"],
                             **store}]
            raise ArchiveError(
                f"块 #{entry['block'] + 1} 的所有副本所在站均离线")
        own = entry["own"]
        if own["station"] != offline_station:
            return [{"type": "block", "block": entry["block"], **own}]
        peer = entry["peer_store"]
        parity = entry["parity"]
        if peer["station"] == offline_station or parity["station"] == offline_station:
            raise ArchiveError(
                f"块 #{entry['block'] + 1} 所在站及其取回依赖站同时离线")
        return [
            {"type": "block", "block": entry["peer"], **peer},
            {"type": "parity", "pair": tuple(sorted((entry["block"],
                                                    entry["peer"]))), **parity},
        ]

    def _read_block(self, block_index, offline_station=None):
        entry = self._entry(block_index)
        reads = self._block_reads(entry, offline_station)
        if len(reads) > self._require_manifest()["read_limit"]:
            raise ArchiveError(
                f"取回块 #{block_index + 1} 需读 {len(reads)} 块，超过归档时"
                f"设定的读取上限 {self._require_manifest()['read_limit']} 块")
        values = []
        for ref in reads:
            values.append(self._read(ref["station"], ref["file"]))
        if len(values) == 1:
            chunk = values[0]
        else:
            chunk = _xor(values[0], values[1])
        return chunk, reads

    def read_profile(self, block_index):
        """各离线站（None 表示全在线）下取回该块的实际读取块数。"""
        entry = self._entry(block_index)
        m = len(self._require_manifest()["stations"])
        profile = {}
        for offline in [None, *range(m)]:
            try:
                profile[offline] = len(self._block_reads(entry, offline))
            except ArchiveError:
                profile[offline] = None
        return profile

    def retrieve_block(self, block_index, offline_station=None):
        """单独取回一个原块（末块按归档时原长截断）。"""
        mf = self._require_manifest()
        n = mf["image"]["n_chunks"]
        if offline_station is not None:
            offline_station = int(offline_station)
            if not (0 <= offline_station < len(mf["stations"])):
                raise ArchiveError("所选归档站不存在")
        chunk, reads = self._read_block(block_index, offline_station)
        length = CHUNK_SIZE
        if block_index == n - 1:
            length = mf["image"]["size"] - (n - 1) * CHUNK_SIZE
            length = max(1, min(CHUNK_SIZE, length))
        return {
            "block": block_index + 1,
            "data": chunk[:length],
            "stored_len": CHUNK_SIZE,
            "returned_len": length,
            "reads": len(reads),
            "read_refs": reads,
            "method": self._entry(block_index)["method"],
            "offline_station": offline_station,
        }

    def retrieve_image(self, offline_station=None):
        """仅从在线归档站取块、按归档原长拼图并核对 SHA-256。"""
        mf = self._require_manifest()
        if offline_station is not None:
            offline_station = int(offline_station)
            if not (0 <= offline_station < len(mf["stations"])):
                raise ArchiveError("所选归档站不存在")
        n = mf["image"]["n_chunks"]
        chunks = []
        details = []
        total_reads = 0
        for b in range(n):
            chunk, reads = self._read_block(b, offline_station)
            chunks.append(chunk)
            total_reads += len(reads)
            details.append({
                "block": b + 1,
                "method": self._entry(b)["method"],
                "reads": len(reads),
                "read_refs": reads,
            })
        data = b"".join(chunks)[:mf["image"]["size"]]
        digest = hashlib.sha256(data).hexdigest()
        if digest != mf["image"]["sha256"]:
            raise ArchiveError(
                "归档拼图 SHA-256 与归档记录不符，拒绝下发")
        return {
            "data": data,
            "sha256": digest,
            "sha256_ok": True,
            "name": mf["image"]["name"],
            "size": mf["image"]["size"],
            "offline_station": offline_station,
            "reads_total": total_reads,
            "blocks": details,
        }
