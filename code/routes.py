"""对局行进路线：低频裁小地图，后台配准到预置全地图，最终只保存带时间戳的矢量折线。

对局中的采集线程只做三件很便宜的事：按配置裁小地图、复制小块、放进有上限的队列。
特征提取和配准在一个低优先级后台线程里持续做；队列变长或单张变慢时，采样间隔会从 3 秒逐步放慢，
但软件开着就会继续消化。成功以后原始小地图块立即释放，数据库只留下归一化坐标、时间和置信度。

地图底图放在 assets/maps/，每张图只存一份；每局不另存路线截图。面板用底图 + SVG 折线即时绘制，
所以路线可以悬停、点击并按时间取状态，同时比 PNG 小得多。
"""

from __future__ import annotations

import math
import json
import queue
import threading
import ctypes
from collections import deque
from datetime import datetime, timedelta
from functools import lru_cache
from time import perf_counter

import storage
from layout import cut
from paths import APP_DIR, CONFIG_DIR
from route_tracking import RouteTracker, route_step_ok, sample_interval

CONFIG_NAME = "routes.json"
ASSET_DIR = APP_DIR / "assets" / "maps"
END_SCREENS = {"eliminated", "champion", "summary", "xp", "squad_out", "lobby"}
ZERO_STATE_FIELDS = {"kills", "assists", "participation", "damage"}
ROUTE_EVENT_FIELDS = ("kills", "assists")  # 面板在路线图上单独画形状的两项（击杀、助攻）
DEATH_STATE = "成盒"  # 与 in_match.STATE_DEAD 同一个词（那一局里自己成盒 = 死亡）
# 路线段和对局怎么配对（2026-11-21）：只按"这一局的编号 + 时间窗"配，绝不按先后顺序拿一个凑。
# 一局有地图、下一局没地图时（A/B/C 里的 B），以前是先进先出：C 的路线会被记到 B 上、A 的路线可能
# 被记到 B 上，整条路线挂错对局。路线段的结束时间和这一局结束时间相差这么多秒以内才算同一局。
BIND_GRACE = 300
BIND_KEEP = 900  # 没配上对的路线段/对局留这么久，过期就丢掉：宁可没有路线，也不配给下一局
# 配路线不靠"最近"：候选必须唯一。两个方向（对局找路线段、路线段找对局）都只走 _evidence()，
# 零个候选或多于一个候选都算"说不清是哪一局"，一律不保存，也不把编号留给下一局（R15B 阻断项 A）。
MIN_ROUTE_SECONDS = 60  # 短于 1 分钟的路线段多半是认错地图/刚开局就结束，不当成任何一局的证据
MAX_MATCH_SECONDS = 3 * 3600  # 时间窗超过 3 小时的多半是数据库里的坏数据（或者程序卡住），不配
# 赛后读状态块（只读右上角/EVO 的小块）只在这两种画面上做：大厅、下一局的开局画面。
# 总结页、经验值页、淘汰画面、冠军横幅、成盒观战、认不出的画面都不读：那时候玩家在等结果/在看别人，
# 录屏里这几秒的右上角还会变，以前会在这些画面上抢 CPU、读进无意义的状态。
IDLE_SCREENS = frozenset({"lobby", "match_start"})


def _parse_time(text):
    """数据库里的时间（"2026-11-06 20:00:00"）→ datetime；空值或格式不对返回 None。"""
    try:
        return datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def thin_by_time(jobs, limit):
    """按时间均匀地减少状态块：从头到尾每隔「总时长 / (上限 - 1)」留一个，最新的那块一定留下。

    不能像以前那样隔一个丢一个（`jobs[::2]`）：那样每满一次就折半一次，越早的点被丢的次数越多，
    整局下来开局会空掉一大段。2026-11-07 实战就是这样：一条 20 分钟的路线，节点在快结束前全是 0，
    到结尾（最后被杀那一刻）才一次跳到总数。"""
    limit = max(2, int(limit))
    jobs = list(jobs)
    if len(jobs) <= limit:
        return jobs
    gap = max(1, (jobs[-1][0] - jobs[0][0]) // (limit - 1))
    kept = [jobs[-1]]
    for item in reversed(jobs[:-1]):
        if kept[-1][0] - item[0] >= gap:
            kept.append(item)
    kept.reverse()
    return kept


@lru_cache(maxsize=1)
def load_route_config():
    with open(CONFIG_DIR / CONFIG_NAME, encoding="utf-8") as file:
        return json.load(file)


@lru_cache(maxsize=1)
def load_evo_rules():
    with open(CONFIG_DIR / "evo_events.json", encoding="utf-8") as file:
        return json.load(file)


def infer_evo_event(previous, current, rules=None):
    """用获得的 EVO 扣掉伤害贡献后匹配世界事件；只返回“可能”，不把同分值当成确定事实。"""
    rules = rules or load_evo_rules()
    if previous.get("evo") is None or current.get("evo") is None:
        return None
    if rules.get("value_mode") == "remaining":
        evo_delta = previous["evo"] - current["evo"]
    else:
        evo_delta = current["evo"] - previous["evo"]
    # 剩余值在升级后会跳高；没有同时可靠读到等级时，不能拿这次跳变猜固定分值事件。
    if evo_delta <= 0:
        return None
    damage_delta = max(0, (current.get("damage") or 0) - (previous.get("damage") or 0))
    residual = evo_delta - damage_delta * float(rules.get("damage_to_evo", 1))
    tolerance = float(rules.get("tolerance", 10))
    candidates = [(abs(residual - event["value"]), event) for event in rules["events"]]
    distance, event = min(candidates, default=(float("inf"), None), key=lambda item: item[0])
    if event is None or distance > tolerance:
        return None
    return {"key": event["key"], "label": event["label"], "value": event["value"], "residual": residual,
            "confidence": max(0.0, 1.0 - distance / max(1.0, tolerance))}


def _distance_to_line(point, start, end):
    px, py = point["x"], point["y"]
    ax, ay, bx, by = start["x"], start["y"], end["x"], end["y"]
    dx, dy = bx - ax, by - ay
    if dx == dy == 0:
        return math.hypot(px - ax, py - ay)
    u = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + u * dx), py - (ay + u * dy))


def _segment(point):
    """定位点属于第几段（见 RouteWorker._accept）。旧数据没有这一列时当作第 0 段。"""
    return int(point["segment_id"]) if "segment_id" in point.keys() else 0


def simplify(points, tolerance=0.003):
    """Ramer–Douglas–Peucker 简化折线。**只在同一 segment 内简化**：重定位后的新点绝不和上一段连成一条线。
    时间和状态跟着保留下来的点走；每段首尾一定保留。"""
    if len(points) <= 2:
        return list(points)
    out, start = [], 0
    for i in range(1, len(points) + 1):
        if i == len(points) or _segment(points[i]) != _segment(points[start]):
            out.extend(_simplify_one(points[start:i], tolerance))
            start = i
    return out


def _simplify_one(points, tolerance):
    if len(points) <= 2:
        return list(points)
    start, end = points[0], points[-1]
    distances = [_distance_to_line(p, start, end) for p in points[1:-1]]
    farthest = max(range(len(distances)), key=distances.__getitem__)
    if distances[farthest] <= tolerance:
        return [start, end]
    split = farthest + 1
    return _simplify_one(points[:split + 1], tolerance)[:-1] + _simplify_one(points[split:], tolerance)


def nearest_on_route(points, x, y):
    """把地图上的点击位置吸附到最近线段，返回坐标、插值后的时间、置信度和前一点的状态。
    只吸附同一 segment 内的线段：断点两侧没有画出来的路线，不能把点击插到两段中间。
    只有一个点的 segment 也是候选：不能因为别处有线段，就把点击吸到很远的另一段。"""
    if not points:
        return None
    best = None

    def consider(distance, candidate):
        nonlocal best
        if best is None or distance < best[0]:
            best = (distance, candidate)

    for i, point in enumerate(points):
        before = points[i - 1] if i > 0 else None
        after = points[i + 1] if i + 1 < len(points) else None
        alone = (before is None or _segment(before) != _segment(point)) and \
                (after is None or _segment(after) != _segment(point))
        if not alone:
            continue
        # 这一段只有一个点（前后都不属于同一段）：按“点”参与全局比较。
        px, py = float(point["x"]), float(point["y"])
        consider(math.hypot(x - px, y - py), {
            **dict(point),
            "x": px,
            "y": py,
            "segment_id": _segment(point),
        })

    for a, b in zip(points, points[1:]):
        if _segment(a) != _segment(b):
            continue
        ax, ay = float(a["x"]), float(a["y"])
        bx, by = float(b["x"]), float(b["y"])
        dx, dy = bx - ax, by - ay
        u = 0.0 if dx == dy == 0 else max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)))
        px, py = ax + u * dx, ay + u * dy
        distance = math.hypot(x - px, y - py)
        state = {k: a[k] for k in storage.ROUTE_STATE_FIELDS if k in a.keys()}
        consider(distance, {
            "x": px,
            "y": py,
            "elapsed_ms": round(int(a["elapsed_ms"]) + u * (int(b["elapsed_ms"]) - int(a["elapsed_ms"]))),
            "confidence": min(float(a["confidence"]), float(b["confidence"])),
            "segment_id": _segment(a),
            **state,
        })
    return best[1] if best is not None else None


def point_at_time(points, elapsed_ms):
    """按时间在线段之间插值坐标；状态取这个时间之前最近一个点。

    只插值同一 segment 内的相邻点。时间落在两段之间的空档时，返回上一段最后一个点并标 gap=True：
    不假装知道玩家在空档里走到了哪里。正好落在下一段第一个点时返回那个点。
    晚于最后一个定位点时用最后已知位置（stale=True，position_age_ms 是距最后定位的毫秒数）：
    死亡、击杀常常发生在最后一次采样之后几秒，不能因此把图标藏掉。"""
    if not points:
        return None
    if elapsed_ms <= points[0]["elapsed_ms"]:
        return dict(points[0])
    for a, b in zip(points, points[1:]):
        if elapsed_ms <= b["elapsed_ms"]:
            if _segment(a) != _segment(b):
                if elapsed_ms == b["elapsed_ms"]:
                    return dict(b)
                return {**dict(a), "elapsed_ms": elapsed_ms, "gap": True,
                        "position_age_ms": elapsed_ms - int(a["elapsed_ms"])}
            span = max(1, int(b["elapsed_ms"]) - int(a["elapsed_ms"]))
            u = max(0.0, min(1.0, (elapsed_ms - int(a["elapsed_ms"])) / span))
            return {**dict(a), "x": float(a["x"]) + u * (float(b["x"]) - float(a["x"])),
                    "y": float(a["y"]) + u * (float(b["y"]) - float(a["y"])), "elapsed_ms": elapsed_ms,
                    "confidence": min(float(a["confidence"]), float(b["confidence"]))}
    last = points[-1]
    age = max(0, int(elapsed_ms) - int(last["elapsed_ms"]))
    return {**dict(last), "elapsed_ms": elapsed_ms, "gap": False,
            "stale": age > 0, "position_age_ms": age}


def _break_at_deaths(points, raw_points, deaths):
    """死亡（成盒）那一刻把路线断开：死亡之后的点另给一个段号，面板就不会画一条跨过死亡的直线。

    段号沿用原来的编号（配准器自己也会分段），只在死亡之后的点上顺延，两段之间不连线。"""
    deaths = sorted(d for d in deaths if d is not None)
    if not deaths:
        return points, raw_points
    highest = max([int(p.get("segment_id") or 0) for p in [*points, *raw_points]] or [0])
    for item in [*points, *raw_points]:
        crossed = sum(1 for when in deaths if item.get("elapsed_ms") is not None and item["elapsed_ms"] > when)
        if crossed:
            item["segment_id"] = highest + crossed
    return points, raw_points


class RouteWorker:
    """单线程持续配准。满队列不阻塞截屏线程；RouteRecorder 会自动降低采样频率。"""

    def __init__(self, cfg, log=print):
        self.cfg, self.log = cfg, log
        self.input = queue.Queue(maxsize=int(cfg["worker"]["queue"]))
        self.output = queue.Queue()
        self.tracker = RouteTracker(cfg)
        self.matchers = {}
        self.average_ms = 0.0
        self.running = True
        self.thread = threading.Thread(target=self._run, name="route-matcher", daemon=True)
        self.thread.start()

    # 兼容测试/旧调用：状态仍可按原名字读写，实际由共享 RouteTracker 持有。
    def _tracker(self):
        tracker = self.__dict__.get("tracker")
        if tracker is None:
            tracker = self.tracker = RouteTracker(self.cfg)
        return tracker

    @property
    def previous(self):
        return self._tracker().previous

    @previous.setter
    def previous(self, value):
        self._tracker().previous = value

    @property
    def tentative(self):
        return self._tracker().tentative

    @tentative.setter
    def tentative(self, value):
        self._tracker().tentative = value

    @property
    def rejects(self):
        return self._tracker().rejects

    @rejects.setter
    def rejects(self, value):
        self._tracker().rejects = value

    @property
    def segments(self):
        return self._tracker().segments

    @segments.setter
    def segments(self, value):
        self._tracker().segments = value

    def available(self, map_name):
        item = self.cfg["maps"].get(map_name)
        return bool(item and (ASSET_DIR / item["file"]).is_file())

    def submit(self, session, map_name, elapsed_ms, image):
        try:
            self.input.put_nowait((session, map_name, elapsed_ms, image))
            return True
        except queue.Full:
            return False

    def interval(self):
        pressure = self.input.qsize() / max(1, self.input.maxsize)
        return sample_interval(self.cfg, self.average_ms, pressure)

    def _matcher(self, map_name):
        if map_name not in self.matchers:
            from route_matcher import MapMatcher
            item = self.cfg["maps"][map_name]
            self.matchers[map_name] = MapMatcher(ASSET_DIR / item["file"], self.cfg["matcher"])
        return self.matchers[map_name]

    def _run(self):
        from route_matcher import configure_worker
        configure_worker()
        try:
            ctypes.windll.kernel32.SetThreadPriority(ctypes.windll.kernel32.GetCurrentThread(), -1)
        except (AttributeError, OSError):
            pass
        while self.running or not self.input.empty():
            try:
                session, map_name, elapsed_ms, image = self.input.get(timeout=0.2)
            except queue.Empty:
                continue
            started = perf_counter()
            try:
                key = (session, map_name)
                _result, result = self.tracker.process(self._matcher(map_name), image, key, elapsed_ms)
                self.output.put((session, elapsed_ms, result))
            except Exception as exc:
                self.output.put((session, elapsed_ms, None))
                self.log(f"⚠ 行进路线配准出错：{exc}")
            finally:
                took = (perf_counter() - started) * 1000
                self.average_ms = took if not self.average_ms else self.average_ms * 0.9 + took * 0.1
                self.input.task_done()

    def _accept(self, key, elapsed_ms, result):
        """兼容旧测试/调用：实际逻辑在共享 RouteTracker，生产与回放同一份。"""
        return self.tracker.accept(key, elapsed_ms, result)

    def close(self):
        self.running = False
        # 退出时不必把尚未开始的旧截图全算完；已经得到的点照样能形成部分路线。
        while True:
            try:
                session, _map_name, elapsed_ms, _image = self.input.get_nowait()
            except queue.Empty:
                break
            self.output.put((session, elapsed_ms, None))
            self.input.task_done()
        self.thread.join(timeout=3)
        return self.thread.is_alive()


class RouteRecorder:
    """主循环里的薄层：管理一局的采样、后台结果和最终数据库归属。"""

    def __init__(self, conn, log=print, cfg=None):
        self.conn, self.log = conn, log
        self.cfg = cfg or load_route_config()
        self.worker = RouteWorker(self.cfg, log)
        self.current = None
        self.completed = deque()
        # 已经存下、但路线还没结束时对局：{match_id, at}。不按先后取，配不上的到期就丢。
        self.unbound = deque()
        self.sessions = {}
        self.next_session = 1
        self.missing_warned = set()
        self.bind_warned = set()  # 配对失败的提示每种只说一次（不让日志每帧刷）

    def update(self, screen, frame, now, active, map_name):
        self._drain()
        new_start = (self.current is not None and screen == "match_start"
                     and (now - self.current["started"]).total_seconds() > 60)
        if self.current is not None and (screen in END_SCREENS or new_start):
            self._finish(now)
        # 结束画面（总结、经验值、淘汰、冠军横幅、回大厅）上不能重新开一局：以前这里会把刚结束的那局
        # 又开一段空路线，等下一次配对时挂到别的编号上。
        if not active or not map_name or screen in END_SCREENS:
            return
        if self.current is None:
            self._start(map_name, now)
        elif self.current["map_name"] != map_name:
            self._finish(now)
            self._start(map_name, now)
        session = self.current
        if session.get("dead"):
            # 自己成盒以后：小地图上的自己不动了，观战看到的是别人；这一段不再取位置、不读 EVO，
            # 也不再交右上角。死亡时间已经记下，复活（重新看到自己的界面）后另开一段。
            session["next_sample"] = 0.0
            return
        elapsed = (now - session["started"]).total_seconds()
        if elapsed < session["next_sample"]:
            return
        elapsed_ms = round(elapsed * 1000)
        evo = self.cfg.get("evo")
        if evo:
            crop = cut(frame, evo["roi"], self.cfg["base_resolution"], evo.get("anchor")).copy()
            self.record_evo(crop, now)
        if self.worker.available(map_name):
            r = self.cfg["minimap"]
            crop = cut(frame, r["roi"], self.cfg["base_resolution"], r.get("anchor")).copy()
            if self.worker.submit(session["id"], map_name, elapsed_ms, crop):
                session["pending"] += 1
        elif map_name not in self.missing_warned:
            self.log(f"⚠ 行进路线：{map_name} 没有基准地图；仍记录状态，但这局不能生成路线（assets/maps/）")
            self.missing_warned.add(map_name)
        session["next_sample"] = elapsed + self.worker.interval()

    def bind_match(self, match_id):
        """PostMatch 每记下一局调用：只把这一局配给它自己的路线段；说不清是哪一段就不配、不存。

        两个方向（这一局找路线段、路线段结束时找这一局）用同一套判定 `_evidence()`，候选必须唯一。
        以前这里拿"结束时间最接近的那一段"：同一局时间窗附近有两段路线（例如认错地图多开了一段）时，
        它会任选一段写进数据库，挂错对局。现在零个候选或多于一个候选都拒绝，选不靠"最近"、
        也不靠列表顺序或编号大小，日志每个编号只说一次。"""
        self._drain()
        window = self._match_window(match_id)
        if window is None:
            self._warn("no_match", f"⚠ 行进路线：数据库里找不到编号 {match_id}，这局不配路线")
            return
        candidates = [session for session in self.completed
                      if session["match_id"] is None and self._evidence(session, window)]
        current = self.current
        current_ok = (current is not None and current["match_id"] is None
                      and self._evidence(current, window, ended=False))
        count = len(candidates) + (1 if current_ok else 0)
        if count == 1:
            if candidates:
                candidates[0]["match_id"] = match_id
                self._save_if_ready(candidates[0])
            else:
                # 这一帧路线还没结束（比如经验值页补记的局，路线要等回大厅才结束）：先认下编号，结束时再存。
                current["match_id"] = match_id
            return
        if count > 1:
            # 不设编号、不写库、也不记下来等下一局：等着的编号会被下一段路线误配（R15B 阻断项 A）。
            self._warn(f"ambiguous_{match_id}",
                       f"⚠ 行进路线：编号 {match_id} 有 {count} 段路线都像这一局，分不清是哪一段，这局不配路线")
            return
        self.unbound.append({"match_id": match_id, "at": datetime.now()})
        while len(self.unbound) > 8:
            self.unbound.popleft()
        self._warn("no_route", f"⚠ 行进路线：编号 {match_id} 这局没有对应的路线段（没认出地图，或者路线先结束了）")

    def _match_window(self, match_id):
        """数据库里这一局的时间窗：开始、结束、地图名。读不到返回 None。

        开始时间常常没有（storage 里写着"等状态机做好才有"），这时只按结束时间判，
        不去猜这一局开了多久。"""
        try:
            row = storage.get_match(self.conn, match_id)
        except Exception:
            return None
        if row is None:
            return None
        ended = _parse_time(row["ended_at"])
        if ended is None:
            return None
        try:
            map_name = (row["map"] or "").strip()
        except (IndexError, KeyError):
            map_name = ""
        return {"match_id": match_id, "started": _parse_time(row["started_at"]), "ended": ended,
                "map": map_name}

    @staticmethod
    def _evidence(session, window, ended=True):
        """这段路线和这一局是不是同一局（唯一判定，两个方向都用它）。

        证据：路线段起止时间落在对局结束时间 ±BIND_GRACE 秒内、时长合理、地图名（双方都有时）一致。
        数据库缺少开始时间时只按结束时间判；信息不够就返回 False：宁可不存，也不挂到别的对局上。"""
        start, finish = window["started"], window["ended"]
        if start is not None and (finish - start).total_seconds() > MAX_MATCH_SECONDS:
            return False
        if ended:
            if session["ended"] is None:
                return False
            duration = (session["ended"] - session["started"]).total_seconds()
            if not MIN_ROUTE_SECONDS <= duration <= MAX_MATCH_SECONDS:
                return False
            if abs((session["ended"] - finish).total_seconds()) > BIND_GRACE:
                return False
            if session["started"] > finish + timedelta(seconds=BIND_GRACE):
                return False
        else:
            # 还没结束的路线段：开始时间要在这一局结束之前（之后开始的下一局，不能算成这一局）
            if session["started"] > finish + timedelta(seconds=30):
                return False
        if start is not None:
            if session["started"] < start - timedelta(seconds=BIND_GRACE):
                return False
        elif session["started"] < finish - timedelta(seconds=MAX_MATCH_SECONDS):
            return False
        if window.get("map") and session.get("map_name") and window["map"] != session["map_name"]:
            return False
        return True

    def _warn(self, key, message):
        if key not in self.bind_warned:
            self.bind_warned.add(key)
            self.log(message)

    def _start(self, map_name, now):
        item = self.cfg["maps"].get(map_name) or {}
        session = {"id": self.next_session, "map_name": map_name, "map_asset": item.get("file", ""),
                   "started": now, "ended": None, "next_sample": 0.0, "pending": 0, "points": [],
                   "match_id": None, "saved": False, "top_jobs": deque(), "evo_jobs": deque(),
                   "state_jobs": [], "last_evo_thumb": None, "states": [], "last_state": {},
                   "dead": False, "deaths": []}
        self.next_session += 1
        self.current = session
        self.sessions[session["id"]] = session

    def _finish(self, now):
        if self.current is None:
            return
        self.current["ended"] = now
        if self.current["match_id"] is None:
            self._bind_completed(self.current)
        self.completed.append(self.current)
        self._save_if_ready(self.current)
        self.current = None

    def _bind_completed(self, session):
        """路线段结束时，看有没有先存下、还等着配对的同一局：判定和 bind_match 一样，候选必须唯一。"""
        fits = []
        for item in list(self.unbound):
            if (datetime.now() - item["at"]).total_seconds() > BIND_KEEP:
                self.unbound.remove(item)  # 过期就丢：不留给下一局
                continue
            window = self._match_window(item["match_id"])
            if window is None:
                continue
            if self._evidence(session, window):
                fits.append(item)
        if len(fits) == 1:
            item = fits[0]
            self.unbound.remove(item)
            session["match_id"] = item["match_id"]
        elif len(fits) > 1:
            # 一个路线段同时像好几个等着的对局：分不清，全部丢掉，绝不留给下一段路线（R15B 阻断项 A）。
            for item in fits:
                self.unbound.remove(item)
            self._warn("ambiguous_pending",
                       f"⚠ 行进路线：这段路线有 {len(fits)} 个对局都像它，分不清是哪一个，不配路线")

    def _drain(self):
        while True:
            try:
                session_id, elapsed_ms, result = self.worker.output.get_nowait()
            except queue.Empty:
                break
            session = self.sessions.get(session_id)
            if session is not None:
                session["pending"] = max(0, session["pending"] - 1)
                if result is not None:
                    session["points"].append({"elapsed_ms": elapsed_ms, **result})
                self._save_if_ready(session)

    def record_top(self, snip, now):
        """右上角发生变化时只保留小块和时间；OCR 留到非战斗阶段做。"""
        if self.current is None or self.current.get("dead"):
            return
        elapsed_ms = max(0, round((now - self.current["started"]).total_seconds() * 1000))
        self.current["top_jobs"].append((elapsed_ms, snip))
        self._thin("top_jobs")

    def record_state(self, state, now):
        """存活 / 倒地 / 成盒 变了：只记时间和状态，位置赛后按时间从路线上取。

        对局中的状态判断不花 OCR，所以这一步几乎没有代价；成盒会变成路线图上的"死亡"标记。
        成盒以后停止取位置（观战时小地图不是自己的位置），复活后重新开始，并且换一段：
        路线图上不会有一条直线跨过死亡。"""
        if self.current is None:
            return
        session = self.current
        elapsed_ms = max(0, round((now - session["started"]).total_seconds() * 1000))
        jobs = session["state_jobs"]
        if jobs and jobs[-1][0] == elapsed_ms and jobs[-1][1] == state:
            return
        jobs.append((elapsed_ms, state))
        if state == DEATH_STATE:
            if not session.get("dead"):
                session["dead"] = True
                session.setdefault("deaths", []).append(elapsed_ms)
        elif session.get("dead"):
            # in_match 只有在重新看到自己的传奇时才把状态改回存活：这就是"确认复活"。
            session["dead"] = False
            session["next_sample"] = 0.0  # 复活后马上重新定位，不等下一个采样间隔

    def record_evo(self, crop, now):
        """低频保存发生变化的 EVO 小块到内存；不落盘，赛后 OCR 完就释放。"""
        if self.current is None or crop.size == 0:
            return
        thumb = crop[::4, ::4].astype("int16")
        previous = self.current["last_evo_thumb"]
        self.current["last_evo_thumb"] = thumb
        if previous is not None and previous.shape == thumb.shape:
            if float(abs(thumb - previous).mean()) < float(self.cfg["evo"].get("change", 3)):
                return
        elapsed_ms = max(0, round((now - self.current["started"]).total_seconds() * 1000))
        self.current["evo_jobs"].append((elapsed_ms, crop))
        self._thin("evo_jobs")

    def _thin(self, key):
        limit = int(self.cfg.get("max_state_samples", 60))
        jobs = self.current[key]
        if len(jobs) > max(2, limit):
            self.current[key] = deque(thin_by_time(jobs, limit))

    def idle_step(self, hud, screen=None):
        """非战斗画面每轮最多读一个状态块，避免和总结页争抢 CPU。

        只在白名单画面（大厅、开局画面）上做：总结页/经验值页/淘汰画面/冠军横幅/观战/认不出的画面都不做。"""
        if screen not in IDLE_SCREENS:
            return False
        self._drain()
        session = next((s for s in self.completed if not s["saved"] and (s["top_jobs"] or s["evo_jobs"])), None)
        if session is None:
            return False
        use_evo = bool(session["evo_jobs"] and
                       (not session["top_jobs"] or session["evo_jobs"][0][0] <= session["top_jobs"][0][0]))
        if use_evo:
            elapsed_ms, crop = session["evo_jobs"].popleft()
            value, score = hud.read_evo(crop, self.cfg["evo"])
            if value is not None and session["last_state"].get("evo") != value:
                state = {**session["last_state"], "evo": value}
                session["states"].append({"elapsed_ms": elapsed_ms, **state, "ocr_confidence": score,
                                          "changed": ("evo",)})
                session["last_state"] = state
        else:
            elapsed_ms, snip = session["top_jobs"].popleft()
            values, scores, shown = hud.read_top(snip)
            if values.get("squads_left") is not None or values.get("rp_delta") is not None:
                state = dict(session["last_state"])
                for name, value in values.items():
                    if value is not None:
                        state[name] = value
                    elif name in ZERO_STATE_FIELDS and name not in shown and name not in state:
                        state[name] = 0
                changed = {k: v for k, v in state.items() if session["last_state"].get(k) != v}
                if changed:
                    confidence = [scores.get(k) for k in changed if scores.get(k) is not None]
                    session["states"].append({"elapsed_ms": elapsed_ms, **state,
                                              "ocr_confidence": sum(confidence) / len(confidence) if confidence else None,
                                              "changed": tuple(changed)})
                    session["last_state"] = state
        self._save_if_ready(session)
        return True

    @staticmethod
    def _state_label(previous, state):
        labels = {"damage": "伤害", "evo": "距下一级 EVO", "kills": "击杀", "assists": "助攻",
                  "participation": "参与", "squads_left": "剩余小队", "rp_delta": "RP"}
        parts = []
        for name in state.get("changed", ()):
            value = state.get(name)
            old = previous.get(name)
            if name == "evo" and isinstance(value, int) and isinstance(old, int) and value > old:
                parts.append(f"EVO 等级提升，距下一级 {value}")
            elif name == "evo":
                parts.append(f"距下一级 EVO {value}")
            elif isinstance(value, int) and isinstance(old, int) and value > old:
                parts.append(f"{labels[name]} +{value - old}")
            else:
                parts.append(f"{labels[name]} {value}")
        inferred = infer_evo_event(previous, state)
        if inferred is not None:
            parts.insert(0, inferred["label"])
        return "、".join(parts) or "状态变化"

    def _with_states(self, points, states, events=()):
        """把每个定位点补上当时最近一次状态，并生成系统时间点（含成盒 = 死亡）和时间点。"""
        if not points:
            return points, []
        states = sorted(states, key=lambda s: s["elapsed_ms"])
        current, index = {}, 0
        enriched = []
        for point in points:
            while index < len(states) and states[index]["elapsed_ms"] <= point["elapsed_ms"]:
                current.update({k: states[index][k] for k in storage.ROUTE_STATE_FIELDS if k in states[index]})
                index += 1
            enriched.append({**point, **current})
        marks, previous = [], {}
        for state in states:
            changed = state.get("changed") or ()
            if changed and set(changed) <= {"damage"}:
                # 伤害一直在涨：每涨一点都记一个时间点，表格和地图上的圆点会被埋掉。
                # 伤害照样补在路线上（上面 enriched），只是不单独记时间点。
                previous.update({k: state[k] for k in storage.ROUTE_STATE_FIELDS if k in state})
                continue
            mark = point_at_time(enriched, state["elapsed_ms"])
            if mark is None:
                continue
            if mark.get("gap"):
                # 时间落在两段之间的空档：时间和状态照记，但不编造位置（地图上不画这个点）。
                mark["x"] = mark["y"] = None
            mark.update({k: state[k] for k in storage.ROUTE_STATE_FIELDS if k in state})
            mark.update({"elapsed_ms": state["elapsed_ms"], "kind": "auto", "label": self._state_label(previous, state),
                         "note": (f"OCR {state['ocr_confidence']:.2f}" if state.get("ocr_confidence") is not None else None),
                         "created_at": f"{datetime.now():%Y-%m-%d %H:%M:%S}"})
            marks.append(mark)
            previous.update({k: state[k] for k in storage.ROUTE_STATE_FIELDS if k in state})
        for elapsed_ms, state_name in sorted(events, key=lambda item: item[0]):
            if state_name != DEATH_STATE:
                continue  # 存活、倒地不单独记：只是标题上的状态跳动
            mark = point_at_time(enriched, elapsed_ms)
            if mark is None:
                continue
            if mark.get("gap"):
                mark["x"] = mark["y"] = None
            values = {}
            for state in states:
                if state["elapsed_ms"] <= elapsed_ms:
                    values.update({k: state[k] for k in storage.ROUTE_STATE_FIELDS if k in state})
            mark.update(values)
            mark.update({"elapsed_ms": int(elapsed_ms), "kind": "death", "label": "死亡", "note": None,
                         "created_at": f"{datetime.now():%Y-%m-%d %H:%M:%S}"})
            marks.append(mark)
        marks.sort(key=lambda mark: mark["elapsed_ms"])
        return enriched, marks

    def _save_if_ready(self, session):
        if (session["saved"] or session["ended"] is None or session["match_id"] is None
                or session["pending"] or session["top_jobs"] or session["evo_jobs"]):
            return
        # 最后一道闸：写数据库之前再核对一次。宁可这局没有路线，也不能覆盖/挂到别的对局上。
        window = self._match_window(session["match_id"])
        if window is None or not self._evidence(session, window):
            session["saved"] = True
            self._warn("mismatch", f"⚠ 行进路线：路线段和编号 {session['match_id']} 的时间对不上，不写入（免得挂错对局）")
            return
        others = [other for other in self.completed
                  if other is not session and other["match_id"] is None
                  and self._evidence(other, window)]
        if others:
            # 同一局还像别的路线段：分不清是哪一个，不写（宁可没有路线，也不挂错）。R15B 阻断项 A。
            session["saved"] = True
            self._warn("mismatch_ambiguous",
                       f"⚠ 行进路线：编号 {session['match_id']} 还有 {len(others)} 段路线也像这一局，分不清，不写入")
            return
        raw_points = sorted(session["points"], key=lambda p: p["elapsed_ms"])
        raw_count = len(raw_points)
        points = simplify(raw_points, self.cfg["simplify_tolerance"]) if raw_points else []
        if session.get("deaths"):
            points, raw_points = _break_at_deaths(points, raw_points, session["deaths"])
        uncertain_edges = 0
        map_info = self.cfg.get("maps", {}).get(session["map_name"], {})
        mask_name = map_info.get("mask")
        if points and mask_name:
            mask_path = ASSET_DIR / mask_name
            if mask_path.is_file():
                # OpenCV/NumPy 只在对局结束、确实有掩码时才加载。对局中的截图线程不承担 A*。
                import route_planner
                planner = self.cfg.get("planner", {})
                try:
                    mask = route_planner.load_mask(mask_path)
                    legs = route_planner.route_with_mask(
                        points, mask,
                        max_nodes=int(planner.get("max_nodes", 30000)),
                        max_seconds=float(planner.get("max_seconds_per_edge", 0.35)),
                        max_detour=float(planner.get("max_detour", 2.2)),
                        snap_px=int(planner.get("snap_px", 8)),
                        anchor_snap_px=int(planner.get("anchor_snap_px", 0)),
                    )
                    points, uncertain_edges = route_planner.flatten_legs(legs)
                except Exception as exc:
                    # 路线图宁可显示离散定位点，也不能因规划器或素材异常把整局丢掉，
                    # 更不能回退成会穿墙的直线。
                    points = route_planner.isolate_anchors(points)
                    uncertain_edges = max(1, len(points) - 1)
                    self.log(f"⚠ 行进路线规划失败，已保留离散定位点：{exc}")
        points, marks = self._with_states(points, session["states"], session["state_jobs"])
        coverage = raw_count / max(1, round((session["ended"] - session["started"]).total_seconds()
                                            / self.cfg["sample_seconds"]))
        status = ("ready" if len(points) >= self.cfg["min_route_points"] and not uncertain_edges
                  else ("partial" if points else "failed"))
        route = {
            "map_name": session["map_name"], "map_asset": session["map_asset"], "status": status,
            "started_at": f"{session['started']:%Y-%m-%d %H:%M:%S}",
            "ended_at": f"{session['ended']:%Y-%m-%d %H:%M:%S}",
            "coverage": min(1.0, coverage), "processed_at": f"{datetime.now():%Y-%m-%d %H:%M:%S}",
        }
        storage.save_route(self.conn, session["match_id"], route, points, marks, raw_points)
        session["saved"] = True
        gaps = f"，不确定连接断开 {uncertain_edges} 处" if uncertain_edges else ""
        self.log(f"           行进路线：{session['map_name']}，定位 {raw_count} 个点，赛后路线 {len(points)} 个"
                 f"{gaps}（编号 {session['match_id']}，{status}）")

    def stop(self, now, hud=None):
        self._finish(now)
        worker_left = self.worker.close()
        self._drain()
        if worker_left:
            for session in self.completed:
                session["pending"] = 0
            self.log("⚠ 行进路线后台仍在结束最后一张定位；已用现有点保存，不继续等待")
        dropped = 0
        for session in self.completed:
            dropped += len(session["top_jobs"]) + len(session["evo_jobs"])
            session["top_jobs"].clear()
            session["evo_jobs"].clear()
        if dropped:
            self.log(f"⚠ 行进路线：结束前还有 {dropped} 个状态块没读，这局只保存已经读到的（不在别的画面上做 OCR）")
        for session in list(self.completed):
            self._save_if_ready(session)


def mark_events(marks):
    """给每个时间点标上这一刻为什么记下它（kills、assists），以及这一刻 RP 涨了多少，面板据此在路线图上画不同的形状。

    只认系统时间点，和上一个系统时间点比大小：一局里第一次读到击杀不算"这一刻的击杀"
    （没有上一块可比）；手动的点带的是吸附位置那一刻的读数，没有先后可比，一律留空。

    RP 不在这里算：面板直接显示 mark["rp_delta"]，也就是游戏右下角那个数字（开局是负的入场费，
    打完整局是 +223 这种从开局算起的累计值）；用户要的就是"当时右上角写多少就写多少"。"""
    previous = {}
    for mark in marks:
        events = []
        if mark.get("kind") == "auto":
            events = [name for name in ROUTE_EVENT_FIELDS
                      if isinstance(mark.get(name), int) and isinstance(previous.get(name), int)
                      and mark[name] > previous[name]]
            previous.update({name: mark[name] for name in ROUTE_EVENT_FIELDS if isinstance(mark.get(name), int)})
        mark["events"] = events
    return marks


def route_view(conn, match_id):
    """面板需要的 JSON 友好结构。"""
    route = storage.route_of(conn, match_id)
    if route is None:
        return None
    points = [dict(r) for r in storage.route_points_of(conn, match_id)]
    marks = mark_events([dict(r) for r in storage.route_marks_of(conn, match_id)])
    meta = dict(route)
    meta["asset_available"] = bool(meta.get("map_asset") and (ASSET_DIR / meta["map_asset"]).is_file())
    return {"meta": meta, "points": points, "marks": marks}
