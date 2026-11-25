"""站台终端窄带组播补传演练网页，含终端应急归档。

流程：上传新图（≤32 KiB，切 4 KiB 块，至多 8 块）→ 登记 2~4 台终端首播
实收块号 → 逐轮规划补传（限帧数、限各终端异或解码次数，可注入某终端漏收
某帧）→ 各终端独立拼图，SHA-256 与新图相符才替换可下载的旧图。

补传完成后可把已校验通过的终端选为归档站，按容量与读取上限规划布局
（双站副本或异或三站分存），落盘到各站目录。中心图源或任一归档站离线时，
「下载新图」入口只从在线归档站取块、按归档原长拼图并核对 SHA-256。
"""
import hashlib
import io
import os
import threading

from flask import (Flask, flash, redirect, render_template, request,
                   send_file, url_for)

from archive import (MAX_ARCHIVE_STATIONS, MIN_ARCHIVE_STATIONS, READ_LIMITS,
                     ArchiveError, ArchiveStore)
from planner import (CHUNK_SIZE, MAX_CHUNKS, MAX_FRAME_LIMIT, apply_round,
                     plan_round, reassemble, split_chunks)

app = Flask(__name__)
app.secret_key = "multicast-repair-drill-dev-key"

LOCK = threading.Lock()
MIN_TERMINALS = 2
MAX_TERMINALS = 4

ARCHIVE_ROOT = os.environ.get(
    "ARCHIVE_ROOT",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "archive_data"),
)
ARCHIVE = ArchiveStore(ARCHIVE_ROOT)


def _fresh_state():
    return {
        "image": None,
        "terminals": [],
        "rounds": [],
        "sim": {"center_offline": False, "offline_station": None},
        "last_block": None,
    }


STATE = _fresh_state()


def _mask_of(indices):
    m = 0
    for c in indices:
        m |= 1 << c
    return m


def _missing_list(mask, n_chunks):
    """缺块号，1 基，供页面显示。"""
    return [c + 1 for c in range(n_chunks) if not (mask >> c) & 1]


def _owned_list(mask, n_chunks):
    return [c + 1 for c in range(n_chunks) if (mask >> c) & 1]


def _fmt_frame(fr):
    kind, a, b = fr
    if kind == "single":
        return f"单块 #{a + 1}"
    return f"异或 #{a + 1}⊕#{b + 1}"


def _terminal_view(t, n_chunks):
    return {
        "name": t["name"],
        "owned": _owned_list(t["mask"], n_chunks),
        "missing": _missing_list(t["mask"], n_chunks),
        "completed": t["completed"],
        "total_decodes": t["total_decodes"],
    }


def _view_state():
    img = STATE["image"]
    n = img["n_chunks"] if img else 0
    sim = STATE["sim"]
    return {
        "image": img,
        "terminals": [_terminal_view(t, n) for t in STATE["terminals"]],
        "rounds": STATE["rounds"],
        "chunk_size": CHUNK_SIZE,
        "max_chunks": MAX_CHUNKS,
        "max_frame_limit": MAX_FRAME_LIMIT,
        "min_terminals": MIN_TERMINALS,
        "max_terminals": MAX_TERMINALS,
        "term_rows": range(MAX_TERMINALS),
        "sim": sim,
        "archive": _archive_view(sim),
        "archive_read_limits": READ_LIMITS,
        "min_archive_stations": MIN_ARCHIVE_STATIONS,
        "max_archive_stations": MAX_ARCHIVE_STATIONS,
        "verified_terminals": [
            {"index": i, "name": t["name"]}
            for i, t in enumerate(STATE["terminals"]) if t["completed"]
        ],
        "terminal_rows": [
            {"index": i, "name": t["name"], "completed": t["completed"]}
            for i, t in enumerate(STATE["terminals"])
        ],
        "last_block": STATE.get("last_block"),
        "archive_root": str(ARCHIVE.root),
    }


def _archive_view(sim):
    """归档面板视图：清单摘要、各站占用与在线/离线、逐块取回块数。"""
    mf = ARCHIVE.manifest
    if mf is None:
        return {"manifest": None, "error": ARCHIVE.load_error}

    offline = sim.get("offline_station")
    stations = []
    for s in mf["stations"]:
        stations.append({
            **s,
            "offline": offline is not None and s["index"] == offline,
            "avail": s["capacity"] - s["used"],
        })
    blocks = []
    for e in mf["blocks"]:
        b = e["block"]
        if e["method"] == "replica":
            where = "、".join(f"S{x['station'] + 1}" for x in e["stores"])
            method = f"双站副本（{where}）"
        else:
            method = (
                f"异或三站分存（本块 S{e['own']['station'] + 1}、"
                f"配对块 S{e['peer_store']['station'] + 1}、"
                f"校验 S{e['parity']['station'] + 1}）"
            )
        profile = ARCHIVE.read_profile(b)
        blocks.append({
            "block": b + 1,
            "method_name": "副本" if e["method"] == "replica" else "异或配对",
            "detail": method,
            "reads_online": profile.get(None),
            "reads_if_offline": {
                s["index"]: profile.get(s["index"]) for s in mf["stations"]
            },
        })
    return {
        "manifest": mf,
        "error": ARCHIVE.load_error,
        "stations": stations,
        "blocks": blocks,
        "offline_station": offline,
        "center_offline": bool(sim.get("center_offline")),
        "center_image_available": bool(
            STATE["image"] and not sim.get("center_offline")),
        "simulated": bool(sim.get("center_offline") or offline is not None),
    }


@app.get("/")
def index():
    with LOCK:
        return render_template("index.html", **_view_state())


@app.post("/upload")
def upload():
    f = request.files.get("image")
    if not f or not f.filename:
        flash("未选择图片文件")
        return redirect(url_for("index"))
    data = f.read()
    try:
        chunks, size = split_chunks(data)
    except ValueError as e:
        flash(f"上传被拒：{e}")
        return redirect(url_for("index"))
    with LOCK:
        STATE.clear()
        STATE.update(_fresh_state())
        STATE["image"] = {
            "name": f.filename,
            "size": size,
            "sha256": hashlib.sha256(data).hexdigest(),
            "n_chunks": len(chunks),
            "chunks": chunks,
            "data": data,
        }
    flash(f"已载入新图：{f.filename}，{size} 字节，切为 {len(chunks)} 块。请登记终端首播实收块号。")
    return redirect(url_for("index"))


@app.post("/terminals")
def setup_terminals():
    with LOCK:
        img = STATE["image"]
        if not img:
            flash("请先上传新图")
            return redirect(url_for("index"))
        n = img["n_chunks"]
        terminals = []
        for i in range(MAX_TERMINALS):
            if not request.form.get(f"enable_{i}"):
                continue
            got = set()
            for v in request.form.getlist(f"recv_{i}"):
                c = int(v)
                if 1 <= c <= n:
                    got.add(c - 1)
            name = request.form.get(f"name_{i}", "").strip() or f"T{len(terminals) + 1}"
            terminals.append({
                "name": name,
                "mask": _mask_of(got),
                "completed": False,
                "total_decodes": 0,
                "old": f"旧图占位：终端 {name} 尚未收齐新图。\n".encode(),
                "ext": ".txt",
            })
        if not (MIN_TERMINALS <= len(terminals) <= MAX_TERMINALS):
            flash(f"启用的终端数须为 {MIN_TERMINALS}~{MAX_TERMINALS} 台，当前 {len(terminals)} 台")
            return redirect(url_for("index"))
        STATE["terminals"] = terminals
        STATE["rounds"] = []
        # 首播即收齐的终端立即校验替换
        full = (1 << n) - 1
        for t in terminals:
            if t["mask"] == full:
                _try_finalize(t)
    flash(f"已登记 {len(terminals)} 台终端首播实收情况。")
    return redirect(url_for("index"))


def _try_finalize(t):
    """收齐后重组，SHA-256 与新图相符才替换可下载旧图。"""
    img = STATE["image"]
    data = reassemble(img["chunks"], img["size"])
    digest = hashlib.sha256(data).hexdigest()
    if digest == img["sha256"]:
        t["old"] = data
        t["ext"] = _guess_ext(img["name"])
        t["completed"] = True
        return True
    return False


def _guess_ext(filename):
    if "." in filename:
        return "." + filename.rsplit(".", 1)[1]
    return ".bin"


@app.post("/round")
def run_round():
    with LOCK:
        img = STATE["image"]
        terms = STATE["terminals"]
        if not img or not terms:
            flash("请先上传新图并登记终端")
            return redirect(url_for("index"))
        n = img["n_chunks"]
        try:
            frame_limit = int(request.form.get("frame_limit", ""))
        except ValueError:
            flash("帧数限额须为整数")
            return redirect(url_for("index"))
        if not (1 <= frame_limit <= MAX_FRAME_LIMIT):
            flash(f"帧数限额须在 1~{MAX_FRAME_LIMIT} 之间")
            return redirect(url_for("index"))
        quotas = []
        for i in range(len(terms)):
            try:
                q = int(request.form.get(f"quota_{i}", "0"))
            except ValueError:
                q = -1
            if not (0 <= q <= MAX_CHUNKS):
                flash(f"终端 {terms[i]['name']} 的解码额度须为 0~{MAX_CHUNKS} 的整数")
                return redirect(url_for("index"))
            quotas.append(q)
        fault = None
        ft = request.form.get("fault_terminal", "")
        ff = request.form.get("fault_frame", "").strip()
        if ft != "" and ff:
            try:
                fi, fn = int(ft), int(ff)
            except ValueError:
                fi, fn = -1, 0
            if 0 <= fi < len(terms) and fn >= 1:
                fault = (fi, fn)

        masks = [t["mask"] for t in terms]
        frames = plan_round(masks, quotas, frame_limit, n)
        if frames is None:
            flash("无方案：本轮限额内无法让各站收齐，已保留各站已收块，未发送任何帧。")
            return redirect(url_for("index"))
        if frames == []:
            flash("各站均已收齐，无需补传。")
            return redirect(url_for("index"))
        if fault and fault[1] > len(frames):
            fault = None  # 指定的漏收帧号超出实发帧数，忽略

        results = apply_round(masks, quotas, frames, fault)
        full = (1 << n) - 1
        rec_terminals = []
        for i, (t, r) in enumerate(zip(terms, results)):
            before = _missing_list(t["mask"], n)
            t["mask"] = r["mask"]
            t["total_decodes"] += r["decodes"]
            just_completed = False
            if t["mask"] == full and not t["completed"]:
                just_completed = _try_finalize(t)
            rec_terminals.append({
                "name": t["name"],
                "before_missing": before,
                "after_missing": _missing_list(t["mask"], n),
                "received": r["received"],
                "missed_frame": r["missed_frame"],
                "decoded": [(no, c + 1) for no, c in r["decoded"]],
                "decodes": r["decodes"],
                "quota": quotas[i],
                "completed": t["completed"],
                "just_completed": just_completed,
            })
        STATE["rounds"].append({
            "no": len(STATE["rounds"]) + 1,
            "frame_limit": frame_limit,
            "frames": [_fmt_frame(fr) for fr in frames],
            "fault": (terms[fault[0]]["name"], fault[1]) if fault else None,
            "terminals": rec_terminals,
        })
        done = sum(1 for t in terms if t["completed"])
        flash(f"第 {len(STATE['rounds'])} 轮已发送 {len(frames)} 帧；{done}/{len(terms)} 台已收齐并校验替换。")
    return redirect(url_for("index"))


@app.post("/reset")
def reset():
    with LOCK:
        STATE.clear()
        STATE.update(_fresh_state())
    flash("演练已重置；归档数据保留，可继续做离线取图演练。")
    return redirect(url_for("index"))


@app.post("/archive")
def create_archive():
    with LOCK:
        img = STATE["image"]
        terms = STATE["terminals"]
        if not img:
            flash("请先上传新图并完成补传，归档只接受已校验通过的终端。")
            return redirect(url_for("index"))
        try:
            read_limit = int(request.form.get("read_limit", ""))
        except ValueError:
            read_limit = -1
        if read_limit not in READ_LIMITS:
            flash("取回一个原块的读取上限只能是 1 或 2 块")
            return redirect(url_for("index"))
        selected = []
        for i, t in enumerate(terms):
            if not request.form.get(f"archive_station_{i}"):
                continue
            try:
                cap = int(request.form.get(f"capacity_{i}", ""))
            except ValueError:
                cap = -1
            if not (0 <= cap <= MAX_CHUNKS):
                cap = -1
            selected.append({
                "terminal_index": i,
                "name": t["name"],
                "capacity": cap,
                "verified": t["completed"],
            })
        if not (MIN_ARCHIVE_STATIONS <= len(selected) <= MAX_ARCHIVE_STATIONS):
            flash(
                f"归档站数须为 {MIN_ARCHIVE_STATIONS}~{MAX_ARCHIVE_STATIONS} 个"
                f"（当前选了 {len(selected)} 个）")
            return redirect(url_for("index"))
        unverified = [s["name"] for s in selected if not s["verified"]]
        if unverified:
            flash("只有已校验通过（SHA-256 相符）的终端才能作为归档站："
                  + "、".join(unverified))
            return redirect(url_for("index"))
        bad_cap = [s["name"] for s in selected if s["capacity"] < 0]
        if bad_cap:
            flash(f"以下归档站的容量须为 0~{MAX_CHUNKS} 的整数："
                  + "、".join(bad_cap))
            return redirect(url_for("index"))
        stations = [{"terminal_index": s["terminal_index"],
                     "name": s["name"], "capacity": s["capacity"]}
                    for s in selected]
        try:
            mf = ARCHIVE.create_archive(img, stations, read_limit)
        except ArchiveError as e:
            flash(f"归档失败，已保留上次成功的归档：{e}")
            return redirect(url_for("index"))
        STATE["sim"] = {"center_offline": False, "offline_station": None}
        STATE["last_block"] = None
        usage = "、".join(
            f"S{s['index'] + 1}（{s['name']}）{s['used']}/{s['capacity']}"
            for s in mf["stations"])
        flash(f"归档完成（代 {mf['generation']}，读取上限 {read_limit} 块）：{usage}。")
    return redirect(url_for("index"))


@app.post("/simulate")
def simulate():
    with LOCK:
        mf = ARCHIVE.manifest
        center_offline = bool(request.form.get("center_offline"))
        raw = request.form.get("offline_station", "")
        offline = None
        if raw != "":
            try:
                offline = int(raw)
            except ValueError:
                offline = None
        if offline is not None:
            if mf is None:
                flash("尚无归档，无法选择归档站离线")
                return redirect(url_for("index"))
            if not (0 <= offline < len(mf["stations"])):
                flash("所选归档站不存在")
                return redirect(url_for("index"))
        STATE["sim"] = {"center_offline": center_offline,
                        "offline_station": offline}
        parts = []
        parts.append("中心图源离线" if center_offline else "中心图源在线")
        if offline is None:
            parts.append("各归档站在线")
        else:
            parts.append(f"S{offline + 1}（{mf['stations'][offline]['name']}）离线")
        flash("故障模拟：" + "，".join(parts) + "。")
    return redirect(url_for("index"))


@app.post("/archive/block")
def retrieve_block():
    with LOCK:
        if ARCHIVE.manifest is None:
            flash("尚无可用归档")
            return redirect(url_for("index"))
        n = ARCHIVE.manifest["image"]["n_chunks"]
        try:
            block = int(request.form.get("block", ""))
        except ValueError:
            block = 0
        if not (1 <= block <= n):
            flash(f"块号须在 1~{n} 之间")
            return redirect(url_for("index"))
        raw = request.form.get("offline_station", "")
        offline = None
        if raw != "":
            try:
                offline = int(raw)
            except ValueError:
                offline = None
            if not (0 <= offline < len(ARCHIVE.manifest["stations"])):
                flash("所选归档站不存在")
                return redirect(url_for("index"))
        try:
            res = ARCHIVE.retrieve_block(block - 1, offline)
        except ArchiveError as e:
            flash(f"取回失败：{e}")
            return redirect(url_for("index"))
        STATE["last_block"] = {
            "block": res["block"],
            "reads": res["reads"],
            "read_refs": res["read_refs"],
            "returned_len": res["returned_len"],
            "stored_len": res["stored_len"],
            "offline_station": offline,
            "data": res["data"],
        }
        how = "、".join(
            f"S{r['station'] + 1}/{'块#' + str(r['block'] + 1) if r['type'] == 'block' else '校验'}"
            for r in res["read_refs"])
        flash(
            f"已单独取回块 #{res['block']}（读取上限 "
            f"{ARCHIVE.manifest['read_limit']}）：实际读取 {res['reads']} 块"
            f"（{how}），返回 {res['returned_len']} 字节。")
    return redirect(url_for("index"))


@app.get("/archive/block/download")
def download_block():
    with LOCK:
        last = STATE.get("last_block")
        if not last:
            flash("尚未单独取回原块")
            return redirect(url_for("index"))
        return send_file(
            io.BytesIO(last["data"]),
            as_attachment=True,
            download_name=f"block-{last['block']:03d}.bin",
        )


@app.get("/terminal/<int:tid>/download")
def download(tid):
    with LOCK:
        if not (0 <= tid < len(STATE["terminals"])):
            flash("终端不存在")
            return redirect(url_for("index"))
        t = STATE["terminals"][tid]
        return send_file(
            io.BytesIO(t["old"]),
            as_attachment=True,
            download_name=f"{t['name']}_current{t['ext']}",
        )


def _archive_download_required():
    """「下载新图」是否必须改走归档：中心离线、选了归档站离线，或本地无上传图。"""
    sim = STATE["sim"]
    if sim.get("offline_station") is not None:
        return True
    return bool(sim.get("center_offline") or STATE["image"] is None)


@app.get("/image/download")
def download_new():
    with LOCK:
        img = STATE["image"]
        sim = STATE["sim"]
        if _archive_download_required():
            if ARCHIVE.manifest is None:
                if sim.get("center_offline"):
                    flash("中心图源离线，且尚无可用归档，无法下载新图。")
                else:
                    flash("尚未上传新图，也尚无可用归档。")
                return redirect(url_for("index"))
            try:
                res = ARCHIVE.retrieve_image(sim.get("offline_station"))
            except ArchiveError as e:
                flash(f"无法从归档取图：{e}")
                return redirect(url_for("index"))
            return send_file(
                io.BytesIO(res["data"]),
                as_attachment=True,
                download_name=res["name"],
                etag=res["sha256"],
            )
        if not img:
            flash("尚未上传新图，也尚无可用归档。")
            return redirect(url_for("index"))
        return send_file(io.BytesIO(img["data"]), as_attachment=True,
                         download_name=img["name"])


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, threaded=True)
