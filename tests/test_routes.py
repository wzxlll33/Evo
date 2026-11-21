"""行进路线：折线压缩、地图点击吸附、状态时间点、数据库，以及全地图局部配准。"""

import os
import atexit
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "code"))
sys.stdout.reconfigure(encoding="utf-8")
TEMP = Path(tempfile.mkdtemp(prefix="evo-route-"))
atexit.register(shutil.rmtree, TEMP, ignore_errors=True)
os.environ["EVO_DATA_DIR"] = str(TEMP)

import route_planner  # noqa: E402
import routes  # noqa: E402
from hud import Hud  # noqa: E402
from route_matcher import MapMatcher  # noqa: E402
import storage  # noqa: E402


def synthetic_matcher():
    rng = np.random.default_rng(31)
    image = rng.integers(0, 255, (800, 800), dtype=np.uint8)
    for x, y in ((160, 210), (340, 420), (610, 270), (520, 650)):
        cv2.circle(image, (x, y), 24, 255, 4)
        cv2.line(image, (x - 30, y + 30), (x + 35, y - 20), 0, 5)
    path = TEMP / "map.png"
    cv2.imencode(".png", image)[1].tofile(path)
    cfg = {"reference_size": 800, "sample_size": 240, "mask_radius": .49, "center_mask": .03,
           "local_radius": .2, "ratio": .8, "min_matches": 8, "min_inliers": 6,
           "min_inlier_ratio": .4, "ransac_px": 5}
    matcher = MapMatcher(path, cfg)
    crop = cv2.cvtColor(image[280:520, 300:540], cv2.COLOR_GRAY2BGR)
    result = matcher.locate(crop)
    recovered = matcher.locate(crop, previous=(.05, .05))
    return result, recovered


def main():
    out = {}
    points = [
        {"elapsed_ms": 0, "x": 0.1, "y": 0.1, "confidence": .9},
        {"elapsed_ms": 1000, "x": 0.2, "y": 0.2, "confidence": .8},
        {"elapsed_ms": 2000, "x": 0.3, "y": 0.3, "confidence": .7},
    ]
    simple = routes.simplify(points, .001)
    out["共线折线只留首尾"] = [p["elapsed_ms"] for p in simple] == [0, 2000]
    snapped = routes.nearest_on_route(points, .205, .195)
    out["点击吸附到最近线段并插值时间"] = abs(snapped["x"] - .2) < .01 and 900 <= snapped["elapsed_ms"] <= 1100
    timed = routes.point_at_time(points, 1500)
    out["按时间插值路线坐标"] = abs(timed["x"] - .25) < 1e-6 and abs(timed["y"] - .25) < 1e-6
    motion = {"min_step_radius": .035, "max_speed_per_second": .006}
    out["相邻定位允许正常移动"] = routes.route_step_ok(
        {"elapsed_ms": 1000, "x": .5, "y": .5}, {"elapsed_ms": 11000, "x": .54, "y": .53}, motion)
    out["数秒内横跨地图的误匹配会被拒绝"] = not routes.route_step_ok(
        {"elapsed_ms": 1000, "x": .5, "y": .5}, {"elapsed_ms": 5000, "x": .2, "y": .8}, motion)
    worker = object.__new__(routes.RouteWorker)
    worker.cfg = {"matcher": {**motion, "start_confirm_radius": .045, "start_confirmations": 3,
                              "reset_after_rejects": 3, "max_gap_seconds": 20,
                              "max_consecutive_misses": 3}}
    worker.previous, worker.tentative, worker.rejects, worker.segments = {}, {}, {}, {}
    locate = lambda x, y: {"x": x, "y": y, "confidence": .8, "matches": 10}
    first = worker._accept((1, "残月"), 1000, locate(.5, .5))
    second = worker._accept((1, "残月"), 3000, locate(.505, .505))
    confirmed = worker._accept((1, "残月"), 5000, locate(.51, .51))
    jumped = worker._accept((1, "残月"), 8000, locate(.2, .8))
    out["首个位置连续三次确认后才采用"] = first is None and second is None and confirmed is not None
    out["已确认路线中的瞬移点会被丢弃"] = jumped is None and worker.previous[(1, "残月")]["x"] == .51

    # 连续三次瞬移后重新找起点：新起点另开一段，旧的一段到此为止。
    for elapsed, (x, y) in ((9000, (.21, .81)), (10000, (.2, .8))):
        worker._accept((1, "残月"), elapsed, locate(x, y))
    resumed = worker._accept((1, "残月"), 12000, locate(.205, .805))
    confirmed_again = worker._accept((1, "残月"), 14000, locate(.21, .805))
    followed = worker._accept((1, "残月"), 15000, locate(.23, .81))
    out["重定位后新起点连续三次确认会开第二个 segment"] = (
        resumed is None and confirmed_again is not None and confirmed_again["segment_id"] == 1
        and followed["segment_id"] == 1
        and worker.previous[(1, "残月")]["segment_id"] == 1)
    out["重定位前的一段保留自己的编号"] = confirmed["segment_id"] == 0

    two_segments = [
        {"elapsed_ms": 0, "x": .1, "y": .1, "confidence": .9, "segment_id": 0},
        {"elapsed_ms": 1000, "x": .11, "y": .1, "confidence": .9, "segment_id": 0},
        {"elapsed_ms": 2000, "x": .12, "y": .1, "confidence": .9, "segment_id": 0},
        {"elapsed_ms": 9000, "x": .6, "y": .6, "confidence": .8, "segment_id": 1},
        {"elapsed_ms": 10000, "x": .61, "y": .6, "confidence": .8, "segment_id": 1},
        {"elapsed_ms": 11000, "x": .62, "y": .6, "confidence": .8, "segment_id": 1},
    ]
    segmented = routes.simplify(two_segments, .05)
    out["RDP 只在同一 segment 内简化，不跨段连线"] = (
        [p["segment_id"] for p in segmented] == [0, 0, 1, 1]
        and [(p["segment_id"], p["elapsed_ms"]) for p in segmented] ==
        [(0, 0), (0, 2000), (1, 9000), (1, 11000)])
    snapped_gap = routes.nearest_on_route(segmented, .36, .35)
    out["点击吸附不会落到两段之间的空白处"] = (
        snapped_gap is not None and (snapped_gap["x"] == .12 or snapped_gap["x"] == .6)
        and snapped_gap["segment_id"] in (0, 1))
    in_gap = routes.point_at_time(segmented, 6000)
    out["时间点落在断档时只停在上段末点并标 gap"] = (
        in_gap["x"] == .12 and in_gap["y"] == .1 and in_gap["gap"] is True)
    at_start = routes.point_at_time(segmented, 9000)
    out["时间点正好是下段起点时取下段起点"] = (
        at_start["x"] == .6 and at_start["segment_id"] == 1 and not at_start.get("gap"))
    single_then_line = [
        {"elapsed_ms": 0, "x": .1, "y": .2, "confidence": .9, "segment_id": 0},
        {"elapsed_ms": 5000, "x": .8, "y": .8, "confidence": .9, "segment_id": 1},
        {"elapsed_ms": 6000, "x": .9, "y": .8, "confidence": .9, "segment_id": 1},
    ]
    snapped_single = routes.nearest_on_route(single_then_line, .11, .21)
    out["只有一个点的 segment 也能吸附（全局比较，不跳到远处线段）"] = (
        snapped_single is not None and snapped_single["segment_id"] == 0
        and snapped_single["x"] == .1 and snapped_single["y"] == .2
        and snapped_single["elapsed_ms"] == 0)
    after_last = routes.point_at_time(segmented, 15000)
    out["最后定位点之后的死亡用最后位置并标 stale，不标 gap"] = (
        after_last["x"] == .62 and after_last["y"] == .6 and after_last["gap"] is False
        and after_last["stale"] is True and after_last["position_age_ms"] == 4000)
    inferred = routes.infer_evo_event({"evo": 1600, "damage": 50}, {"evo": 1055, "damage": 170})
    out["EVO 剩余值下降量扣除伤害后推测地图事件"] = inferred is not None and inferred["key"] == "harvester"
    out["EVO 升级后的剩余值跳高不会误判固定分值事件"] = (
        routes.infer_evo_event({"evo": 20, "damage": 170}, {"evo": 1600, "damage": 170}) is None)
    cfg = routes.load_route_config()
    hud = object.__new__(Hud)
    hud.engine = lambda _image: SimpleNamespace(txts=["下一级：1,609 进化"], scores=[.999])
    evo_crop = np.zeros((69, 387, 3), dtype=np.uint8)
    out["录屏样式的中文 EVO 文本能读成剩余值"] = hud.read_evo(evo_crop, cfg["evo"])[0] == 1609

    recorder = object.__new__(routes.RouteRecorder)
    states = [
        {"elapsed_ms": 500, "damage": 0, "kills": 0, "changed": ("damage", "kills"), "ocr_confidence": .9},
        {"elapsed_ms": 1500, "damage": 120, "kills": 1, "changed": ("damage", "kills"), "ocr_confidence": .85},
    ]
    enriched, marks = recorder._with_states(points, states)
    out["状态按时间合并进路线"] = enriched[0].get("damage") is None and enriched[1]["damage"] == 0 and enriched[2]["damage"] == 120
    gap_marks = recorder._with_states(two_segments, [
        {"elapsed_ms": 6000, "damage": 10, "kills": 1, "changed": ("kills",), "ocr_confidence": .9}])[1]
    out["断档里的状态点保留时间但不编造位置"] = (
        len(gap_marks) == 1 and gap_marks[0]["elapsed_ms"] == 6000
        and gap_marks[0]["x"] is None and gap_marks[0]["y"] is None)
    stale_deaths = recorder._with_states(points, states, [(3500, "成盒")])[1]
    stale_death = [m for m in stale_deaths if m["kind"] == "death"]
    out["最后定位点之后的死亡标记仍有坐标"] = (
        len(stale_death) == 1 and stale_death[0]["x"] is not None and stale_death[0]["y"] is not None
        and stale_death[0].get("stale") is True and not stale_death[0].get("gap"))
    out["系统状态点按时间排序并生成变化说明"] = (
        [m["elapsed_ms"] for m in marks] == [500, 1500] and "伤害 +120" in marks[1]["label"])
    damage_only = [
        {"elapsed_ms": 500, "damage": 0, "kills": 0, "changed": ("damage", "kills"), "ocr_confidence": .9},
        {"elapsed_ms": 1500, "damage": 120, "kills": 0, "changed": ("damage",), "ocr_confidence": .85},
    ]
    enriched2, marks2 = recorder._with_states(points, damage_only)
    out["只变伤害不单独记时间点，伤害仍补在路线上"] = len(marks2) == 1 and enriched2[2]["damage"] == 120

    thin = routes.thin_by_time([(i * 1000, i) for i in range(600)], 60)
    gaps = [b[0] - a[0] for a, b in zip(thin, thin[1:])]
    out["状态块满了按时间均匀抽稀，最新的那块留下"] = (
        len(thin) <= 60 and thin[-1][0] == 599000 and min(gaps) >= 9000 and max(gaps) <= 11000)
    out["抽稀后开局不会整段没有状态"] = thin[0][0] <= 10000

    from collections import deque
    from datetime import datetime, timedelta
    rec = object.__new__(routes.RouteRecorder)
    rec.cfg = {"max_state_samples": 60}
    start = datetime(2026, 11, 7, 20, 0, 0)
    rec.current = {"started": start, "top_jobs": deque(), "evo_jobs": deque()}
    for second in range(120):
        rec.record_top(object(), start + timedelta(seconds=second))
    jobs = list(rec.current["top_jobs"])
    out["右上角状态块到上限后仍是按时间均匀的"] = len(jobs) <= 60 and jobs[-1][0] == 119000

    top_hud = Hud(None)
    box_frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    quiet = top_hud.top_snip(box_frame)
    same = top_hud.top_snip(box_frame)
    digit = box_frame.copy()
    digit[100:112, 1720:1750] = 255  # 伤害数字所在的一小块
    outside = box_frame.copy()
    outside[60:75, 1770:1800] = 255  # 面板缝里的战场，不是读数
    out["识别右上角时，一个数字变了也算变了"] = (
        not top_hud.changed(quiet, same) and top_hud.changed(quiet, top_hud.top_snip(digit))
        and not top_hud.changed(quiet, top_hud.top_snip(outside)))
    out["分辨率变了直接算变了"] = top_hud.changed(quiet, top_hud.top_snip(np.zeros((720, 1280, 3), dtype=np.uint8)))

    db_path = TEMP / "route.db"
    conn = storage.connect(db_path)
    match_id = storage.insert_match(conn, {"ended_at": "2026-11-06 20:00:00", "map": "风暴点"})
    storage.save_route(conn, match_id, {"map_name": "风暴点", "map_asset": "storm-point-s31.jpg", "status": "ready",
                                              "started_at": "2026-11-06 19:40:00", "ended_at": "2026-11-06 20:00:00",
                                              "coverage": .8, "processed_at": "2026-11-06 20:00:01"}, enriched, marks)
    out["数据库只保存矢量点和时间点"] = (
        storage.route_of(conn, match_id)["point_count"] == 3
        and len(storage.route_points_of(conn, match_id)) == 3
        and len(storage.route_marks_of(conn, match_id)) == 2)
    manual = routes.nearest_on_route(storage.route_points_of(conn, match_id), .24, .26)
    manual.update({"kind": "manual", "label": "手动标记"})
    mark_id = storage.add_route_mark(conn, match_id, manual)
    storage.delete_route_mark(conn, match_id, mark_id)
    out["手动时间点可以新增和删除，系统点不会误删"] = len(storage.route_marks_of(conn, match_id)) == 2
    conn.close()

    # 3.1 配对回归（A 有地图、B 没地图、C 有地图）：路线只能挂在自己的编号上，绝不按先后顺序凑。
    # 造出维护者遇到的那种顺序：A 的路线先结束、A 的对局还没存下时，B 先存下并发出配对。
    # 旧代码（先进先出）会把 A 的路线段配给 B；新代码只按编号查数据库里的时间窗。
    import queue
    bind_db = TEMP / "route-bind.db"
    bconn = storage.connect(bind_db)
    logs = []

    class StubWorker:
        def __init__(self):
            self.output = queue.Queue()

        def available(self, map_name):
            return True

        def submit(self, session_id, map_name, elapsed_ms, image):
            self.output.put((session_id, elapsed_ms,
                             {"x": .2 + elapsed_ms / 600000.0, "y": .3, "confidence": .9}))
            return True

        def interval(self):
            return 3.0

        def close(self):
            return 0

    bind = routes.RouteRecorder(bconn, log=logs.append, cfg=routes.load_route_config())
    bind.worker = StubWorker()
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)

    class StubHud:
        """路线结束后主循环用到的两个读数：这里不需要真的 OCR，只把攒下的状态块消耗掉。"""

        def read_evo(self, crop, spec):
            return None, 0.0

        def read_top(self, snip):
            return {}, {}, set()

    stub_hud = StubHud()

    def settle():
        while bind.idle_step(stub_hud, "lobby"):
            pass

    def run_route(start, end):
        bind.update(None, frame, start, True, "奥林匹斯")
        bind.update(None, frame, start + timedelta(seconds=10), True, "奥林匹斯")
        bind._drain()
        bind.update("summary", frame, end, False, None)
        settle()

    base = datetime(2026, 11, 21, 20, 0, 0)
    match_a = storage.insert_match(bconn, {"started_at": f"{base:%Y-%m-%d %H:%M:%S}",
                                           "ended_at": f"{base + timedelta(minutes=20, seconds=5):%Y-%m-%d %H:%M:%S}",
                                           "map": "奥林匹斯"})
    match_b = storage.insert_match(bconn, {"started_at": f"{base + timedelta(minutes=24):%Y-%m-%d %H:%M:%S}",
                                           "ended_at": f"{base + timedelta(minutes=45):%Y-%m-%d %H:%M:%S}",
                                           "map": "风暴点"})
    run_route(base, base + timedelta(minutes=20))
    a_session = bind.completed[0]
    bind.bind_match(match_b)  # B 先存下：旧代码这里会把 A 的路线段拿走
    out["配给先前存下的 B 局时，不会拿走 A 局还没配对的路线"] = (
        storage.route_of(bconn, match_b) is None and a_session["match_id"] is None)
    bind.bind_match(match_a)  # A 随后存下：按时间窗配给 A
    out["A 局的路线按时间窗配到 A 的编号"] = (
        storage.route_of(bconn, match_a) is not None and a_session["match_id"] == match_a
        and storage.route_of(bconn, match_a)["map_name"] == "奥林匹斯")
    start_c = base + timedelta(minutes=60)
    match_c = storage.insert_match(bconn, {"started_at": f"{start_c:%Y-%m-%d %H:%M:%S}",
                                           "ended_at": f"{start_c + timedelta(minutes=20, seconds=4):%Y-%m-%d %H:%M:%S}",
                                           "map": "奥林匹斯"})
    run_route(start_c, start_c + timedelta(minutes=20))
    c_session = bind.completed[-1]
    # C 路线结束、C 的对局还没存下时，C 的路线段不能去接 B 留下、还等着的编号
    out["C 的路线段结束时不会拿走 B 局等着的编号"] = c_session["match_id"] is None
    bind.bind_match(match_c)
    out["C 局的路线配到 C 的编号，B 始终没有路线"] = (
        storage.route_of(bconn, match_c) is not None and c_session["match_id"] == match_c
        and storage.route_of(bconn, match_b) is None)
    out["配对失败的提示只说一次（不会每帧刷日志）"] = (
        sum("没有对应的路线段" in line for line in logs) <= 1)

    # 对局先存下、路线还在进行（经验值页补记的局）：这一帧就把编号认下来，结束时写在自己身上。
    start_d = base + timedelta(minutes=120)
    match_d = storage.insert_match(bconn, {"started_at": f"{start_d:%Y-%m-%d %H:%M:%S}",
                                           "ended_at": f"{start_d + timedelta(minutes=18):%Y-%m-%d %H:%M:%S}",
                                           "map": "奥林匹斯"})
    bind.update(None, frame, start_d, True, "奥林匹斯")
    bind.update(None, frame, start_d + timedelta(seconds=10), True, "奥林匹斯")
    bind.bind_match(match_d)
    bind._drain()
    bind.update("lobby", frame, start_d + timedelta(minutes=18, seconds=3), False, None)
    settle()
    out["对局先存下时，正在进行的路线先认编号、结束时写给自己"] = (
        c_session is not None and storage.route_of(bconn, match_d) is not None
        and bind.completed[-1]["match_id"] == match_d)

    # 路线段和这一局差得太远（超过 BIND_GRACE）：宁可不写，也不挂到别的对局上；等着的编号不许给下一局。
    start_e = base + timedelta(minutes=180)
    match_e = storage.insert_match(bconn, {"started_at": f"{start_e:%Y-%m-%d %H:%M:%S}",
                                           "ended_at": f"{start_e + timedelta(minutes=60):%Y-%m-%d %H:%M:%S}",
                                           "map": "奥林匹斯"})
    run_route(start_e, start_e + timedelta(minutes=10))
    bind.bind_match(match_e)
    out["路线段和这一局时间差太多时不写入（不挂错对局）"] = (
        storage.route_of(bconn, match_e) is None and bind.completed[-1]["match_id"] is None)
    start_f = start_e + timedelta(minutes=70)
    run_route(start_f, start_f + timedelta(minutes=10))
    out["等着的旧编号不会配给下一局的路线段"] = bind.completed[-1]["match_id"] is None
    bconn.close()

    # R15B 阻断项 A：有歧义时不配。同一局时间窗附近有两段路线（或多段路线同时像几个等着的对局），
    # 分不清是哪一段，就一个都不存——不能"取最近的"、也不能靠列表顺序/编号大小打破平局。
    def new_recorder(name):
        conn = storage.connect(TEMP / f"route-{name}.db")
        bag = []
        rec = routes.RouteRecorder(conn, log=bag.append, cfg=routes.load_route_config())
        rec.worker = StubWorker()
        rec.logs = bag
        return conn, rec

    def drive(rec, start, end, map_name="奥林匹斯"):
        rec.update(None, frame, start, True, map_name)
        rec.update(None, frame, start + timedelta(seconds=10), True, map_name)
        rec._drain()
        rec.update("summary", frame, end, False, None)
        while rec.idle_step(stub_hud, "lobby"):
            pass

    def route_rows(conn, match_id):
        return tuple(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE match_id = ?", (match_id,)).fetchone()[0]
                     for table in ("match_routes", "route_points", "route_marks"))

    amb_base = datetime(2026, 11, 22, 10, 0, 0)

    # 1) 两段路线都落在同一局的时间窗里、结束时间差相同：拒绝绑定。
    aconn, amb = new_recorder("ambiguous-same")
    match_x = storage.insert_match(aconn, {"started_at": f"{amb_base:%Y-%m-%d %H:%M:%S}",
                                           "ended_at": f"{amb_base + timedelta(minutes=20):%Y-%m-%d %H:%M:%S}",
                                           "map": "奥林匹斯"})
    drive(amb, amb_base + timedelta(minutes=5), amb_base + timedelta(minutes=20, seconds=-10))
    drive(amb, amb_base + timedelta(minutes=5), amb_base + timedelta(minutes=20, seconds=10))
    logs_before = len(amb.logs)
    amb.bind_match(match_x)
    for _ in range(5):  # 同一局反复触发：日志不能每次一行
        amb.bind_match(match_x)
    ambiguous_logs = [line for line in amb.logs[logs_before:] if "分不清" in line]
    out["同一局附近有两段路线：分不清就不配（不写库、不设编号）"] = (
        storage.route_of(aconn, match_x) is None and route_rows(aconn, match_x) == (0, 0, 0)
        and all(item["match_id"] is None for item in amb.completed))
    out["歧义时不把编号留给下一局"] = not amb.unbound
    out[f"歧义日志说清候选数、连续触发也只有一行（{len(ambiguous_logs)} 行）"] = (
        len(ambiguous_logs) == 1 and "2 段路线" in ambiguous_logs[0] and "分不清" in ambiguous_logs[0])
    aconn.close()

    # 2) 两段路线都合法、一近一远：仍然拒绝，证明不是"取最近"。
    nconn, near = new_recorder("ambiguous-near")
    match_y = storage.insert_match(nconn, {"started_at": f"{amb_base:%Y-%m-%d %H:%M:%S}",
                                           "ended_at": f"{amb_base + timedelta(minutes=20):%Y-%m-%d %H:%M:%S}",
                                           "map": "奥林匹斯"})
    drive(near, amb_base + timedelta(minutes=2), amb_base + timedelta(minutes=20, seconds=5))
    drive(near, amb_base + timedelta(minutes=2), amb_base + timedelta(minutes=20, seconds=240))
    near.bind_match(match_y)
    out["两段路线一近一远也不取最近的：仍不配"] = (
        storage.route_of(nconn, match_y) is None and route_rows(nconn, match_y) == (0, 0, 0)
        and all(item["match_id"] is None for item in near.completed))
    nconn.close()

    # 3) 一段路线同时像两个等着的对局：拒绝，并把等着的编号全部丢掉（不留给下一局）。
    pconn, pending = new_recorder("ambiguous-pending")
    match_p1 = storage.insert_match(pconn, {"started_at": f"{amb_base:%Y-%m-%d %H:%M:%S}",
                                            "ended_at": f"{amb_base + timedelta(minutes=20):%Y-%m-%d %H:%M:%S}",
                                            "map": "奥林匹斯"})
    match_p2 = storage.insert_match(pconn, {"started_at": f"{amb_base:%Y-%m-%d %H:%M:%S}",
                                            "ended_at": f"{amb_base + timedelta(minutes=22):%Y-%m-%d %H:%M:%S}",
                                            "map": "奥林匹斯"})
    pending.bind_match(match_p1)  # 两局都还没配上路线，先等在这里
    pending.bind_match(match_p2)
    drive(pending, amb_base, amb_base + timedelta(minutes=21))
    first_session = pending.completed[-1]
    out["一段路线像两个等着的对局：不配，编号也不留给下一局"] = (
        first_session["match_id"] is None and not pending.unbound
        and storage.route_of(pconn, match_p1) is None and storage.route_of(pconn, match_p2) is None
        and route_rows(pconn, match_p1) == (0, 0, 0) and route_rows(pconn, match_p2) == (0, 0, 0))
    drive(pending, amb_base + timedelta(minutes=40), amb_base + timedelta(minutes=60))
    out["歧义丢掉编号后，下一段路线也不会去接"] = pending.completed[-1]["match_id"] is None
    pconn.close()

    # 4) 只有一段合法：正常绑定并写库（唯一候选才配）。
    oconn, single = new_recorder("ambiguous-single")
    match_z = storage.insert_match(oconn, {"started_at": f"{amb_base:%Y-%m-%d %H:%M:%S}",
                                           "ended_at": f"{amb_base + timedelta(minutes=20):%Y-%m-%d %H:%M:%S}",
                                           "map": "奥林匹斯"})
    drive(single, amb_base + timedelta(minutes=3), amb_base + timedelta(minutes=20, seconds=4))
    single.bind_match(match_z)
    out["只有一个合法候选时正常配对"] = (
        storage.route_of(oconn, match_z) is not None and single.completed[-1]["match_id"] == match_z)
    oconn.close()

    # 3.7 风暴点掩码撤出正式配置：生产路线不再加载 storm-point-s31-mask.png，也不跑 A*；
    # 另外两张掩码仍在配置里，但只有全地图录像证据（风险已知，不删）。
    cfg = routes.load_route_config()
    out["风暴点不在正式路线里加载掩码（P1 原型文件保留作诊断证据）"] = (
        "mask" not in cfg["maps"]["风暴点"]
        and (ROOT / "assets" / "maps" / "storm-point-s31-mask.png").is_file())
    out["其他两张掩码仍在正式配置里（风险：只有全地图录像，没有实战路线录像）"] = (
        cfg["maps"]["电力区域"].get("mask") == "e-district-night-s31-mask.png"
        and cfg["maps"]["残月"].get("mask") == "broken-moon-s31-mask.png")

    storm_db = TEMP / "route-storm.db"
    sconn = storage.connect(storm_db)
    storm_base = datetime(2026, 11, 21, 22, 0, 0)
    match_s = storage.insert_match(sconn, {
        "started_at": f"{storm_base:%Y-%m-%d %H:%M:%S}",
        "ended_at": f"{storm_base + timedelta(minutes=20):%Y-%m-%d %H:%M:%S}",
        "map": "风暴点"})
    storm = routes.RouteRecorder(sconn, log=lambda *a: None, cfg=cfg)
    storm.worker = StubWorker()
    with mock.patch.object(route_planner, "load_mask", side_effect=AssertionError("风暴点不该加载掩码")), \
            mock.patch.object(route_planner, "route_with_mask", side_effect=AssertionError("风暴点不该跑 A*")):
        storm.update(None, frame, storm_base, True, "风暴点")
        storm.update(None, frame, storm_base + timedelta(seconds=10), True, "风暴点")
        storm._drain()
        storm.update("summary", frame, storm_base + timedelta(minutes=20), False, None)
        # 结束时还攒着一个 EVO 状态块：照生产流程只在白名单画面上读掉，再配对。
        class StormHud:
            def read_evo(self, crop, spec):
                return None, 0.0

            def read_top(self, snip):
                return {}, {}, set()
        while storm.idle_step(StormHud(), "lobby"):
            pass
        storm.bind_match(match_s)
    saved_storm = storage.route_of(sconn, match_s)
    out["风暴点保存路线：不加载掩码、不跑 A*，路线照常存下"] = saved_storm is not None
    sconn.close()

    # 3.2 成盒观战：观战期间一个位置都不取（小地图上的自己不动了），复活后马上接着采；
    # 并且死亡那一刻断开成两段，面板不会画一条跨过死亡的直线。
    death_db = TEMP / "route-death.db"
    dconn = storage.connect(death_db)
    moved = []

    class CountingWorker(StubWorker):
        def __init__(self):
            super().__init__()
            self.submits = 0

        def submit(self, session_id, map_name, elapsed_ms, image):
            self.submits += 1
            moved.append(elapsed_ms)
            return super().submit(session_id, map_name, elapsed_ms, image)

    death = routes.RouteRecorder(dconn, log=lambda *a: None, cfg=routes.load_route_config())
    death.worker = CountingWorker()
    t0 = datetime(2026, 11, 21, 23, 0, 0)
    match_g = storage.insert_match(dconn, {"started_at": f"{t0:%Y-%m-%d %H:%M:%S}",
                                           "ended_at": f"{t0 + timedelta(seconds=140):%Y-%m-%d %H:%M:%S}",
                                           "map": "奥林匹斯"})
    death.update(None, frame, t0, True, "奥林匹斯")
    death.update(None, frame, t0 + timedelta(seconds=3), True, "奥林匹斯")
    death._drain()
    before = death.worker.submits
    death.record_state("成盒", t0 + timedelta(seconds=6))
    for step in range(1, 42):  # 124 秒观战，每 3 秒一帧
        death.update(None, frame, t0 + timedelta(seconds=6 + step * 3), True, "奥林匹斯")
        death._drain()
    out["成盒观战 124 秒一个位置都不取"] = death.worker.submits == before and death.current["dead"]
    death.record_state("存活", t0 + timedelta(seconds=131))
    death.update(None, frame, t0 + timedelta(seconds=131), True, "奥林匹斯")
    death._drain()
    out["复活后马上恢复取位置"] = death.worker.submits == before + 1
    death.update("summary", frame, t0 + timedelta(seconds=140), False, None)
    while death.idle_step(stub_hud, "lobby"):
        pass
    death.bind_match(match_g)
    death_route = storage.route_of(dconn, match_g)
    death_points = [dict(p) for p in storage.route_points_of(dconn, match_g)]
    death_marks = [dict(m) for m in storage.route_marks_of(dconn, match_g)]
    death_mark = [m for m in death_marks if m["kind"] == "death"]
    out["成盒的时间留在路线图上"] = (
        len(death_mark) == 1 and death_mark[0]["elapsed_ms"] == 6000 and death_mark[0]["label"] == "死亡")
    out["死亡前后的位置分成两段，不会连成一条直线"] = (
        death_route is not None and len(death_points) >= 2
        and len({p["segment_id"] for p in death_points}) >= 2
        and all(p["segment_id"] == 0 for p in death_points if p["elapsed_ms"] < 6000)
        and all(p["segment_id"] > 0 for p in death_points if p["elapsed_ms"] > 6000))
    dconn.close()

    # 3.4 赛后读状态块只在大厅、开局画面：总结页/经验值页/淘汰画面/冠军横幅/观战/认不出的画面一个都不读。
    idle_db = TEMP / "route-idle.db"
    iconn = storage.connect(idle_db)
    calls = []

    class CountingHud(StubHud):
        def read_evo(self, crop, spec):
            calls.append("evo")
            return None, 0.0

        def read_top(self, snip):
            calls.append("top")
            return {}, {}, set()

    idle_hud = CountingHud()
    idle = routes.RouteRecorder(iconn, log=lambda *a: None, cfg=routes.load_route_config())
    idle.worker = StubWorker()
    t1 = datetime(2026, 11, 22, 0, 0, 0)
    match_h = storage.insert_match(iconn, {"started_at": f"{t1:%Y-%m-%d %H:%M:%S}",
                                           "ended_at": f"{t1 + timedelta(minutes=20):%Y-%m-%d %H:%M:%S}",
                                           "map": "奥林匹斯"})
    for step in range(4):  # EVO 小块每次都在变：这样才会攒下几个状态块等着赛后读
        shot = frame.copy()
        shot[940:980, 60:350] = step * 40
        idle.update(None, shot, t1 + timedelta(seconds=step * 10), True, "奥林匹斯")
    idle.update("summary", frame, t1 + timedelta(minutes=20), False, None)
    idle._drain()
    idle.bind_match(match_h)
    jobs_before = len(idle.completed[0]["evo_jobs"]) + len(idle.completed[0]["top_jobs"])
    refused = [screen for screen in ("summary", "xp", "eliminated", "champion", "squad_out", None, "unknown")
               if not idle.idle_step(idle_hud, screen)]
    out["总结页、经验值页、淘汰画面、冠军横幅、观战、认不出的画面上不读状态块"] = (
        len(refused) == 7 and not calls and jobs_before > 0
        and len(idle.completed[0]["evo_jobs"]) + len(idle.completed[0]["top_jobs"]) == jobs_before)
    out["大厅上每轮只读一个状态块"] = idle.idle_step(idle_hud, "lobby") and len(calls) == 1
    out["开局画面上也读一个"] = idle.idle_step(idle_hud, "match_start") and len(calls) == 2
    idle.stop(t1 + timedelta(minutes=21), None)  # 关掉程序：剩下的状态块直接丢，不在别的画面上补读
    out["退出时不在非白名单画面上补读，已经读到的照常保存"] = (
        len(calls) == 2 and storage.route_of(iconn, match_h) is not None)
    iconn.close()

    import panel_app
    panel_app.app.config["DB"] = db_path
    client = panel_app.app.test_client()
    page = client.get(f"/matches/{match_id}/route")
    body = page.get_data(as_text=True)
    out["路线页能读取真实数据库并绘制"] = page.status_code == 200 and "route-line" in body and "伤害 +120" in body
    conn = storage.connect(db_path)
    view = routes.route_view(conn, match_id)
    conn.close()
    out["路线接口给时间点标出这一刻的击杀"] = any(m.get("events") == ["kills"] for m in view["marks"])
    response = client.post(f"/matches/{match_id}/route/marks", data={"token": panel_app.app.config["TOKEN"], "x": .2, "y": .2})
    conn = storage.connect(db_path)
    out["点击路线接口新增手动时间点"] = response.status_code == 200 and len(storage.route_marks_of(conn, match_id)) == 3
    storage.add_route_mark(conn, match_id, {**stale_death[0], "kind": "death", "label": "死亡", "note": None,
                                            "created_at": "2026-11-06 20:00:02"})
    conn.close()
    body = client.get(f"/matches/{match_id}/route").get_data(as_text=True)
    out["最后已知位置的死亡标记照常画在地图上（带 stale 提示）"] = (
        '"stale": 1' in body and '"kind": "death"' in body and '"x": 0.3' in body)

    # 旧数据库（第 10 版，没有 segment_id 和 route_raw_points）打开时自动升级；
    # 老路线照样能读，新路线能同时存简化点、原始点和段号。
    old_path = TEMP / "route-old.db"
    old = storage.connect(old_path)
    old_match = storage.insert_match(old, {"ended_at": "2026-11-05 21:00:00", "map": "残月"})
    storage.save_route(old, old_match, {"map_name": "残月", "map_asset": "broken-moon-s31.jpg",
                                        "status": "ready", "started_at": "2026-11-05 20:40:00",
                                        "ended_at": "2026-11-05 21:00:00", "coverage": .6,
                                        "processed_at": "2026-11-05 21:00:01"}, points)
    old.execute("PRAGMA user_version = 10")
    old.execute("ALTER TABLE route_points DROP COLUMN segment_id")
    old.execute("ALTER TABLE route_marks DROP COLUMN stale")
    old.execute("DROP TABLE route_raw_points")
    old.commit()
    old.close()
    old = storage.connect(old_path)
    old_columns = {r[1] for r in old.execute("PRAGMA table_info(route_points)")}
    old_tables = {r[0] for r in old.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    old_points = storage.route_points_of(old, old_match)
    out["从第 10 版升级：加段号、原始点表和 stale 列"] = (
        old.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        and "segment_id" in old_columns and "route_raw_points" in old_tables
        and "stale" in {r[1] for r in old.execute("PRAGMA table_info(route_marks)")}
        and len(old_points) == 3 and all(p["segment_id"] == 0 for p in old_points))
    saved = routes.simplify(two_segments, .05)
    storage.save_route(old, old_match, {"map_name": "残月", "map_asset": "broken-moon-s31.jpg", "status": "ready",
                                        "started_at": "2026-11-05 20:40:00", "ended_at": "2026-11-05 21:00:00",
                                        "coverage": .6, "processed_at": "2026-11-05 21:00:01"},
                         saved, (), two_segments)
    stored = storage.route_points_of(old, old_match)
    raw = storage.route_raw_points_of(old, old_match)
    out["数据库保留简化点的段号和全部原始定位点"] = (
        [p["segment_id"] for p in stored] == [0, 0, 1, 1] and len(raw) == 6
        and [p["segment_id"] for p in raw] == [0, 0, 0, 1, 1, 1]
        and abs(raw[3]["x"] - .6) < 1e-9 and raw[0]["confidence"] == .9)
    old.close()

    # 第 9 版（还没有任何路线表）升级到 11：路线表、段号、原始点、stale 都要一次建好，旧数据不受影响。
    v9_path = TEMP / "route-v9.db"
    v9 = storage.connect(v9_path)
    v9_match = storage.insert_match(v9, {"ended_at": "2026-11-05 21:00:00", "map": "残月"})
    for table in ("route_marks", "route_points", "route_raw_points", "match_routes"):
        v9.execute(f"DROP TABLE {table}")
    v9.execute("PRAGMA user_version = 9")
    v9.commit()
    v9.close()
    shutil.copyfile(v9_path, TEMP / "route-v9-copy.db")
    v9 = storage.connect(v9_path)
    v9_tables = {r[0] for r in v9.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    out["从第 9 版升级：建路线表并保留旧对局"] = (
        v9.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        and {"match_routes", "route_points", "route_raw_points", "route_marks"} <= v9_tables
        and v9.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 1)
    storage.save_route(v9, v9_match, {"map_name": "残月", "map_asset": "broken-moon-s31.jpg", "status": "ready",
                                      "started_at": "2026-11-05 20:40:00", "ended_at": "2026-11-05 21:00:00",
                                      "coverage": .6, "processed_at": "2026-11-05 21:00:01"},
                       routes.simplify(two_segments, .05), [stale_death[0]], two_segments)
    v9_marks = storage.route_marks_of(v9, v9_match)
    out["从第 9 版升级后能存原始点、段号和 stale 死亡点"] = (
        len(storage.route_raw_points_of(v9, v9_match)) == 6
        and [p["segment_id"] for p in storage.route_points_of(v9, v9_match)] == [0, 0, 1, 1]
        and len(v9_marks) == 1 and v9_marks[0]["stale"] == 1 and v9_marks[0]["kind"] == "death")
    v9.close()

    # 升级事务失败时整个撤回：版本号、旧表都保持原样，之后还能正常打开。
    fail_path = TEMP / "route-v9-copy.db"
    original_migration = storage.MIGRATIONS[11]
    storage.MIGRATIONS[11] = original_migration + ["INSERT INTO no_such_table DEFAULT VALUES"]
    failed = False
    try:
        storage.connect(fail_path)
    except sqlite3.OperationalError:
        failed = True
    finally:
        storage.MIGRATIONS[11] = original_migration
    raw = sqlite3.connect(fail_path)
    rolled_back = (raw.execute("PRAGMA user_version").fetchone()[0] == 9
                   and not raw.execute("SELECT name FROM sqlite_master WHERE name = 'route_points'").fetchone())
    raw.close()
    reopened = storage.connect(fail_path)
    out["升级失败会撤回，原数据库还能打开"] = (
        failed and rolled_back and reopened.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION)
    reopened.close()

    located, recovered = synthetic_matcher()
    out["小地图能配准到预置全地图"] = located is not None and abs(located["x"] - .525) < .04 and abs(located["y"] - .5) < .04
    out["局部位置错误时会回退全图重新定位"] = recovered is not None and abs(recovered["x"] - .525) < .04

    template = (ROOT / "panel" / "templates" / "route.html").read_text(encoding="utf-8")
    out["路线页支持悬停、点击和时间点表格"] = all(x in template for x in ("pointermove", "add_route_mark", "时间点"))
    out["路线图支持原生全屏和兼容回退"] = all(x in template for x in
                                           ("requestFullscreen", "fullscreenchange", "is-expanded", "退出全屏"))
    out["路线图支持光标中心滚轮缩放和拖动平移"] = all(x in template for x in
                                                    ('"wheel"', "passive:false", "pointerdown", "route-canvas"))
    out["放大时路线图标和描边反向缩小"] = all(x in template for x in
                                             ("resizeOverlays", "5 / zoom", "9 / zoom", "placeMark") )
    out["路线页面按 segment 画多条折线，两段之间不连线"] = (
        'id="route-lines"' in template and '<polyline id="route-line">' not in template
        and "drawSegments" in template and "segment_id" in template
        and 'setAttribute("class", "route-line")' in template
        and 'setAttribute("class", "route-point")' in template)

    out["放大到地图原图像素就停，不再拉大"] = all(x in template for x in
                                                ("function maxZoom()", "naturalWidth", "devicePixelRatio",
                                                 "Math.min(maxZoom()"))
    out["路线图上击杀画菱形、助攻画三角，并带图例"] = all(x in template for x in
                                                ("route-key", "markKind", "kill", "assist", "M0 -10 L10 0 L0 10 L-10 0 Z"))
    out["地图上只画击杀、助攻、死亡，系统点和手动点不上图"] = (
        "route-key death" in template and "if (!kind) return;" in template and "route-key auto" not in template
        and "route-key manual" not in template)
    tagged = routes.mark_events([
        {"kind": "auto", "label": "剩余小队 20", "kills": 0, "assists": 0, "rp_delta": -20},
        {"kind": "auto", "label": "击杀 +1", "kills": 1, "assists": 0, "rp_delta": -15},
        {"kind": "auto", "label": "击杀 +1、助攻 +1", "kills": 2, "assists": 1, "rp_delta": 131},
        {"kind": "manual", "label": "手动标记", "kills": 2, "assists": 1, "rp_delta": 131},
        {"kind": "auto", "label": "助攻 +1", "kills": 2, "assists": 2, "rp_delta": 223},
    ])
    out["时间点标出这一刻多了击杀还是助攻"] = [m["events"] for m in tagged] == [
        [], ["kills"], ["kills", "assists"], [], ["assists"]]
    out["每个时间点显示当时的 RP"] = [m["rp_delta"] for m in tagged] == [-20, -15, 131, 131, 223]
    out["时间点表格里有右上角 RP 这一列"] = ("右上角 RP" in template and "mark.rp_delta" in template
                                        and "colspan=\"10\"" in template)
    _, death_marks = recorder._with_states(points, states, [(1200, "存活"), (1200, "成盒"), (900, "倒地")])
    deaths = [m for m in death_marks if m["kind"] == "death"]
    out["成盒会变成路线上的死亡标记，位置按时间取"] = (
        len(deaths) == 1 and deaths[0]["label"] == "死亡" and deaths[0]["elapsed_ms"] == 1200
        and abs(deaths[0]["x"] - .22) < .01 and deaths[0]["damage"] == 0)
    out["存活和倒地不单独记成时间点"] = len(death_marks) == len(marks) + 1
    for name, ok in out.items():
        print(f"{'✅' if ok else '❌'} {name}")
    return all(out.values())


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
