"""录入历史赛季数据：新表 season_stats（storage.py）、录入模式的开关（season_import.py）、记录程序里读数据页
（live_collect.SeasonWatcher）。

- 新表（不用截图）：读到的存成待核对，同一项再读到就换掉；保存时换掉原来保存的那一行、记下改过哪几项；删除；
  旧数据库（版本 8）打开时自动加上这张表；Evo 认识的名字 = 对局里出现过的
- 录入模式：按一次开 10 分钟，还剩几秒，到时间、点"结束"就关
- 记录程序（用假游戏喂用户 2026-11-01 截的数据页，游戏是 16:10 拉伸，和实际打游戏一样按 16:10 换算，见 test_season_stats.py）：
  - 录入模式开着：S30 全部、S30 排位、S29 全部、生涯合计存成待核对，数字和答案一样；下拉菜单开着的不读；
    被鼠标弹出的说明框挡住的（S27）不存、日志里提醒；0 局的（S13）不存；同一项再点回来、数字没变不再存；
    存一个赛季响一声（生涯合计不响）；停在数据页时每 0.3 秒一张
  - 录入模式关着：一张都不读，数据页上一次识别都不跑
  - 设置页选了繁体（测试员 2026-11-13 的繁体截图，游戏 16:10 拉伸）：按繁体的规则认、读，排位的赛季名存"排位"
  - 页面上的名字不是 Evo 认识的：不读，日志说一次；Evo 认识的名字带战队标签（"[DOGE]ImperialHzd"）、数据页上不带：照样读
  找不到截图时这部分跳过

运行：python tests/test_season_import.py
"""

import csv
import sqlite3
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import fake_game
import numpy as np
from fake_game import SOUNDS_PLAYED, SHOTS, load, report, run_collect  # 要在项目代码之前导入（设置临时数据文件夹）

import app_settings

import game_lang

import game_aspect
import layout


import live_collect
import ocr
import season_import
import season_stats
import storage

FOLDER = SHOTS / "frames" / "20261101_161135"
ANSWERS = Path(__file__).with_name("season_stats_20261101.csv")
TW_FOLDER = SHOTS / "testers" / "20261113_seasons_zhTW_16x10" / "pages"  # 繁体，游戏 16:10 拉伸（见 test_season_stats.py）
TEMP = Path(tempfile.mkdtemp(prefix="evo-seasons-", dir=storage.DB_PATH.parent.parent))  # 在测试的临时数据文件夹里


def row(season, kind, games, name="ImperialHzd", **more):
    return {"player_name": name, "season": season, "kind": kind, "season_name": "排位" if kind == "ranked" else "X",
            "games": games, "read_at": "2026-11-01 16:12:32", **more}


def table_checks():
    out = {}
    conn = storage.connect(TEMP / "seasons.db")
    first = storage.save_season_pending(conn, row(30, "ranked", 800))
    again = storage.save_season_pending(conn, row(30, "ranked", 821, name="Imperial Hzd"))  # 同一项：名字空格不同也算
    other = storage.save_season_pending(conn, row(30, "all", 821))
    career = storage.save_season_pending(conn, row(None, "career", 10146, approx=["top5"]))
    pending = storage.season_rows(conn, "pending")
    out["同一项再读到：换掉原来待核对的那一行（不管名字里的空格）"] = (
        [r["stat_id"] for r in pending] == [other, again, career] and first not in [r["stat_id"] for r in pending])
    out["排序：赛季从新到旧，全部在排位前面，生涯合计在最后；约数的项记下来"] = (
        [(r["season"], r["kind"]) for r in pending] == [(30, "all"), (30, "ranked"), (None, "career")]
        and pending[2]["approx"] == "top5")
    storage.save_season(conn, again)
    newer = storage.save_season_pending(conn, row(30, "ranked", 830))
    storage.save_season(conn, newer, {"games": 831, "wins": None, "season_name": "不能改"})
    saved = storage.season_rows(conn, "saved")
    out["保存：换掉原来保存的那一行，记下改过哪几项（只记 15 个数）"] = (
        [(r["stat_id"], r["games"], r["edited"], r["season_name"]) for r in saved] == [(newer, 831, "games", "排位")]
        and not storage.save_season(conn, 9999))
    storage.delete_season(conn, other)
    out["删除一行"] = [r["stat_id"] for r in storage.season_rows(conn)] == [newer, career]
    storage.insert_match(conn, {"player_name": "Imperial Hzd", "ended_at": "2026-11-01 16:00:00"})
    out["Evo 认识的名字：对局里出现过的（去掉空格）"] = storage.known_names(conn) == {"ImperialHzd"}
    conn.close()
    tags = {"[ABCD]小明同学": "小明同学", "[ABCD] 小明同学": "小明同学", "【DOGE】Dogga": "Dogga",
            "(AB)Cd": "Cd", "小明同学": "小明同学", "[ABCD]": "[ABCD]", "Ab[CD]": "Ab[CD]"}
    got = {name: storage.untagged_key(name) for name in tags}
    out[f"比数据页上的名字时去掉开头的战队标签（数据页不带标签；只有标签、标签不在开头的不动）：{got}"] = got == tags

    old = TEMP / "old.db"
    raw = sqlite3.connect(old)
    raw.execute("CREATE TABLE matches (match_id INTEGER PRIMARY KEY)")
    raw.execute("PRAGMA user_version = 8")
    raw.commit()
    raw.close()
    conn = storage.connect(old)
    out["旧数据库（版本 8）打开时加上历史赛季表"] = (
        conn.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        and storage.season_rows(conn) == [])
    conn.close()
    return out


def mode_checks():
    now = datetime(2026, 11, 1, 16, 0, 0)
    until = season_import.start(now)
    out = {
        "按一次：开 10 分钟": until == now + timedelta(minutes=10) and season_import.until() == until,
        "还剩几秒；到时间就关": season_import.remaining(now + timedelta(minutes=3)) == 420
        and season_import.active(now + timedelta(minutes=9)) and not season_import.active(now + timedelta(minutes=10)),
    }
    season_import.stop()
    out["点\"结束\"：马上关"] = not season_import.active(now) and season_import.until() is None
    return out


def aspect_checks():
    """4:3：自动检测（读视频设置文件）、设置页手动选、界面坐标换算。不用截图。"""
    out = {}
    path = TEMP / "videoconfig-4x3.txt"
    path.write_text('"VideoConfig"\n{\n'
                    '\t"setting.fullscreen"\t\t"1"\n\t"setting.nowindowborder"\t\t"1"\n'
                    '\t"setting.defaultres"\t\t"1920"\n\t"setting.defaultresheight"\t\t"1440"\n}\n',
                    encoding="utf-16")
    found, why = game_aspect.from_video_config(path)
    out[f"自动检测：全屏 1920×1440 → 4:3（{game_aspect.name(found)}，{why}）"] = (
        found == 4 / 3 and game_aspect.name(found) == "4:3" and "1920×1440" in why)

    box = layout.Mapping((1080, 1920), (1920, 1080), "top", aspect=4 / 3).box([1335, 264, 90, 46])
    name_box = layout.Mapping((1080, 1920), (1920, 1080), "top", aspect=4 / 3).box([440, 96, 1040, 76])
    out[f"1920×1080 截图、游戏 4:3：数据页 ROI 从 y=264 换到 y=198（{box}），玩家名从 96 换到 72（{name_box}）"] = (
        box == (1335, 198, 1425, 232) and name_box == (440, 72, 1480, 129))

    log = []
    clock = [0.0]
    watcher = game_aspect.AspectWatcher(log.append, clock=lambda: clock[0], path=path)
    watcher.check(np.zeros((1080, 1920, 3), np.uint8))
    out[f"记录程序：自动检测出 4:3，日志写出截图尺寸（{log[0] if log else '没有日志'}）"] = (
        layout.game_aspect() == 4 / 3 and bool(log) and "4:3" in log[0] and "1920×1080" in log[0])
    watcher.reset()

    app_settings.set_value(game_aspect.SETTING_KEY, "4:3")
    manual, why = game_aspect.current(path=TEMP / "not-there.txt")
    out[f"设置页手动选 4:3：不看视频设置文件，直接用 4:3（{why}）"] = (
        manual == 4 / 3 and "手动选的 4:3" in why)
    app_settings.set_value(game_aspect.SETTING_KEY, "auto")
    path.unlink()
    return out


SEASON_VALUES = {"games": 100, "wins": 5, "top5": 20, "damage": 2000, "damage_max": 800, "damage_avg": 20.0,
                 "kills": 200, "deaths": 100, "kd": 2.0, "kills_max": 8, "knockdowns": 150, "assists": 50,
                 "win_streak": 3, "revives": 10, "respawns": 5}


class FakeSeasonPage:
    """替身：不跑 OCR，只验证 4:3 下从录入模式到待核对的整条路。"""

    def __init__(self, engine, values=None, on=True, player="ImperialHzd", lang=None):
        self.values = dict(SEASON_VALUES if values is None else values)
        self.on, self.player, self.reads = on, player, 0
        self.lang = lang  # 0.6.2 起 SeasonPage 接受游戏语言（繁体），替身也要收

    def on_page(self, frame):
        return self.on

    def name(self, frame):
        return self.player

    def label(self, frame, memo=None):
        return 30, "all", "诸神烙印", "第30赛季：诸神烙印"

    def read(self, frame, panel="season", memo=None):
        self.reads += 1
        return {"panel": panel, "values": dict(self.values), "approx": {}, "obscured": False}


def feedback_checks():
    """录入模式开着、一直没认出数据页：日志要说清比例、截图尺寸、卡在哪一步；认出后数字稳定两帧才存。"""
    out = {}
    now = datetime(2026, 11, 1, 16, 0, 0)
    frame = np.zeros((1080, 1920, 3), np.uint8)
    conn = storage.connect(TEMP / "feedback.db")
    page = FakeSeasonPage(None, values={})
    log = []
    watcher = live_collect.SeasonWatcher(None, conn, SimpleNamespace(player_name="ImperialHzd"), log.append, page=page)
    season_import.start(now)
    watcher.check_mode(now)
    layout.set_game_aspect(4 / 3)
    watcher.update(None, frame, now, False)  # 认出一次数据页（空数据），之后用不上的画面
    page.on = False
    for i in range(1, 5):
        watcher.update(None, frame, now + timedelta(seconds=i), False)
    lines = [line for line in log if "录入历史赛季数据：" in line]
    out[f"连续几帧没认出：日志说“未识别页面”、4:3、截图 1920×1080（{lines[-1] if lines else '没有'}）"] = (
        any("未识别页面" in line and "4:3" in line and "1920×1080" in line for line in lines)
        and sum("未识别页面" in line for line in lines) == 1)

    page.on, page.player, watcher.owner = True, None, None
    watcher.update(None, frame, now + timedelta(seconds=6), False)
    out["页面上的名字读不出来：日志说“玩家名不匹配”，带上比例和截图尺寸"] = any(
        "玩家名不匹配" in line and "4:3" in line and "1920×1080" in line for line in log)

    page.player, page.values, watcher.owner = "ImperialHzd", dict(SEASON_VALUES), None
    watcher.update(None, frame, now + timedelta(seconds=7), False)
    first = any("数字稳定中" in line for line in log)
    watcher.update(None, frame, now + timedelta(seconds=8), False)
    rows = storage.season_rows(conn)
    out[f"4:3 连续两帧数字一样：存成待核对，日志说“已存为待核对”（{len(rows)} 行）"] = (
        first and any("已存为待核对" in line for line in log)
        and {(r["season"], r["kind"]) for r in rows} == {(30, "all"), (None, "career")})

    season_import.stop()
    watcher.check_mode(now + timedelta(seconds=9))
    page.on, page.reads = True, 0
    watcher.update(None, frame, now + timedelta(seconds=9), False)
    out["录入关掉后：不再跑数据页 OCR（read 一次都没调）"] = page.reads == 0

    season_import.start(now + timedelta(seconds=10))
    watcher.check_mode(now + timedelta(seconds=10))
    layout.set_game_aspect(None)  # 1920×1080 截图 = 16:9
    page.on, page.player = False, "ImperialHzd"
    watcher.seen_page, watcher.misses, watcher.feedback_key = False, 0, None
    for i in range(3, 6):
        watcher.update(None, frame, now + timedelta(seconds=10 + i), False)
    out["16:9 下没认出：日志写“等待数据页”、16:9（不会当成 4:3），也给出截图尺寸"] = any(
        "等待数据页" in line and "游戏画面比例 16:9" in line and "1920×1080" in line for line in log)
    conn.close()
    layout.set_game_aspect(None)
    season_import.stop()
    return out


def write_rate_checks():
    """状态写盘：同一帧只报一个最终状态；普通状态至少隔 2 秒；几百帧不能线性写文件。"""
    out = {}
    frame = np.zeros((1080, 1920, 3), np.uint8)
    conn = storage.connect(TEMP / "write-rate.db")
    log = []
    watcher = live_collect.SeasonWatcher(None, conn, SimpleNamespace(player_name="ImperialHzd"), log.append,
                                         page=FakeSeasonPage(None, values={}))
    watcher.on = True
    now = datetime(2026, 11, 1, 17, 0, 0)

    writes = []
    with mock.patch.object(season_import.app_settings, "set_value", side_effect=lambda k, v: writes.append((k, v))):
        season_import._last_report, season_import._pending = None, None
        watcher.status_candidates = {}
        watcher._feedback("等待数据页", frame, now)
        watcher._feedback("已存为待核对（第 30 赛季 全部）", frame, now, force=True)
        watcher._flush_status(now)
    out["同一帧有等待和已存：只写已存，不先写等待"] = (
        len(writes) == 1 and writes[0][1]["stage"] == "stored")

    writes = []
    with mock.patch.object(season_import.app_settings, "set_value", side_effect=lambda k, v: writes.append((k, v))):
        season_import._last_report, season_import._pending = None, None
        season_import.report("waiting_page", "等待数据页", "4:3", 1920, 1080, now)
        season_import.report("page_not_recognized", "未识别到数据页", "4:3", 1920, 1080,
                             now + timedelta(milliseconds=500))
        season_import.report("owner_mismatch", "数据页上的玩家名不是你", "4:3", 1920, 1080,
                             now + timedelta(milliseconds=1200))
        season_import.report("page_not_recognized", "未识别到数据页", "4:3", 1920, 1080,
                             now + timedelta(seconds=2, milliseconds=100))
    out[f"普通状态至少隔 2 秒：2.1 秒时写的是当前状态（{[(v['stage'], v['updated_at']) for _, v in writes]}）"] = (
        len(writes) == 2 and writes[1][1]["stage"] == "page_not_recognized")

    # R04：A@0 → B@0.5 → A@2.1 → A@10.1。回到 A 以后不能把中间过期的 B 补写出去。
    writes = []
    with mock.patch.object(season_import.app_settings, "set_value", side_effect=lambda k, v: writes.append((k, v))):
        season_import._last_report, season_import._pending = None, None
        season_import.report("waiting_page", "等待数据页", "4:3", 1920, 1080, now)
        season_import.report("page_not_recognized", "未识别到数据页", "4:3", 1920, 1080,
                             now + timedelta(milliseconds=500))
        season_import.report("waiting_page", "等待数据页", "4:3", 1920, 1080,
                             now + timedelta(seconds=2, milliseconds=100))
        season_import.report("waiting_page", "等待数据页", "4:3", 1920, 1080,
                             now + timedelta(seconds=10, milliseconds=100))
    out[f"状态回到上一次的值：不补写中间过期的 B（{[(v['stage'], v['updated_at']) for _, v in writes]}）"] = (
        [v["stage"] for _, v in writes] == ["waiting_page", "waiting_page"]
        and writes[-1][1]["updated_at"] == (now + timedelta(seconds=10, milliseconds=100)).isoformat(timespec="seconds"))

    def run(seconds):
        writes = []
        log.clear()
        with mock.patch.object(season_import.app_settings, "set_value", side_effect=lambda k, v: writes.append((k, v))):
            season_import._last_report, season_import._pending = None, None
            watcher.status_candidates = {}
            watcher.feedback_key, watcher.feedback_at = None, None
            frames = seconds * 60
            for i in range(frames):
                at = now + timedelta(seconds=i / 60)
                watcher._feedback("数字稳定中（第 30 赛季 全部）", frame, at)
                watcher._feedback("数字稳定中（生涯合计）", frame, at)
                watcher._flush_status(at)
        logs = len([line for line in log if "录入历史赛季数据：" in line])
        return len(writes), logs, frames

    short, short_logs, short_frames = run(2)
    long, long_logs, long_frames = run(10)
    out[f"10 秒 600 帧来回切换：只写 {long} 次、只打 {long_logs} 行（不是各 {long_frames} 次），2 秒写 {short} 次、{short_logs} 行"] = (
        long <= 6 and long <= short + 4 and long < long_frames / 50)
    out[f"日志也限频：10 秒 {long_logs} 行，不随 {long_frames} 帧线性增长"] = (
        long_logs <= 6 and long_logs < long_frames / 50)
    out["写盘次数不随帧数线性增长：帧数 5 倍，写盘不到 4 倍"] = long < short * 4

    # 同一帧 season/career 都存下：日志合成一条，设置文件也只写一次。
    log.clear()
    writes = []
    with mock.patch.object(season_import.app_settings, "set_value", side_effect=lambda k, v: writes.append((k, v))):
        season_import._last_report, season_import._pending = None, None
        watcher.status_candidates = {}
        watcher._feedback("已存为待核对（第 30 赛季 全部）", frame, now, force=True)
        watcher._feedback("已存为待核对（生涯合计）", frame, now, force=True)
        watcher._flush_status(now)
    lines = [line for line in log if "录入历史赛季数据：" in line]
    out[f"同一帧两个已存：状态日志合成一条、设置只写一次（{len(lines)} 行，{len(writes)} 次）"] = (
        len(lines) == 1 and "第 30 赛季 全部" in lines[0] and "生涯合计" in lines[0] and len(writes) == 1)

    conn.close()
    season_import._last_report, season_import._pending = None, None
    return out


def write_failure_checks():
    """R15 §3.6 + R15B 阻断项 B：report() 写不进设置文件（磁盘满、settings.json 被占）不能抛进记录主循环，
    日志有界；面板只有"需要记录程序持续更新"的阶段超过 30 秒才说"等待记录程序响应"，"已存"是终态，
    停 30 秒、10 分钟都照常显示存下的结果。"""
    import contextlib
    import io as _io

    import panel_seasons

    season_import._last_report = None
    season_import._pending = None
    season_import._write_error = None
    now = datetime(2026, 11, 21, 20, 0, 0)
    calls = []

    def broken(key, value):
        calls.append((key, value))
        raise OSError("磁盘满了")

    bag = _io.StringIO()
    crashed = False
    with mock.patch.object(season_import.app_settings, "set_value", side_effect=broken), \
            contextlib.redirect_stderr(bag):
        for _ in range(30):
            try:
                season_import.report("stabilizing", "数字稳定中", "4:3", 1920, 1080, now)
            except Exception:  # noqa: BLE001
                crashed = True
        season_import.clear_status()  # 也走写盘：不能抛
    lines = [line for line in bag.getvalue().splitlines() if line.strip()]
    out = {
        "写不进设置文件：report() 不抛异常，记录主循环照常": not crashed,
        f"写不进设置文件：30 帧只写盘有限次（{len(calls)} 次）": 0 < len(calls) <= 2,
        f"写不进设置文件：日志有界，只打一行（{len(lines)} 行）": len(lines) == 1,
        "写不进设置文件：日志里写出原因": bool(lines) and "磁盘满了" in lines[0],
        "写不进设置文件：clear_status() 不抛": True,
    }

    def panel(state):
        with mock.patch.object(season_import, "status", return_value=state):
            return panel_seasons.import_state(True)

    def state(stage, message, when):
        return {"stage": stage, "message": message, "game_aspect": "16:9", "screenshot_size": "1920×1080",
                "updated_at": when.isoformat(timespec="seconds")}

    writes = []
    season_import._last_report, season_import._pending = None, None
    stamp = datetime(2026, 11, 21, 20, 0, 0)
    with mock.patch.object(season_import.app_settings, "set_value",
                           side_effect=lambda k, v: writes.append((k, v))):
        season_import.report("stored", "已存为待核对（第 30 赛季 全部）", "16:9", 1920, 1080, stamp, force=True)
        season_import.report("page_not_recognized", "未识别到数据页", "16:9", 1920, 1080,
                             stamp + timedelta(seconds=3))
    out["stored 之后的新报告会替换终态（写盘 2 次，第二次是新状态）"] = (
        len(writes) == 2 and writes[0][1]["stage"] == "stored" and writes[1][1]["stage"] == "page_not_recognized")
    stored = {**writes[0][1]}

    for label, seconds in (("31 秒", 31), ("10 分钟", 600)):
        old = {**stored, "updated_at": (datetime.now() - timedelta(seconds=seconds)).isoformat(timespec="seconds")}
        got = panel(old)
        out[f"面板：stored 过了 {label} 仍是 stored，不误报没响应（{got['stage']}）"] = got["stage"] == "stored"

    limit = season_import.STATUS_STALE_SECONDS + 1
    for stage, message in (("waiting_page", "等待数据页"), ("stabilizing", "数字稳定中")):
        got = panel(state(stage, message, datetime.now() - timedelta(seconds=limit)))
        out[f"面板：{stage} 超过 {limit} 秒变 stale（{got['stage']}）"] = got["stage"] == "stale"

    fresh = state("page_not_recognized", "未识别到数据页", datetime.now())
    out["面板：stored 被新的非终态报告替换后按新状态显示"] = panel(fresh)["stage"] == "page_not_recognized"
    out["面板：30 秒内照常显示报告的状态"] = panel({**stored, "updated_at": datetime.now().isoformat(
        timespec="seconds")})["stage"] == "stored"
    with mock.patch.object(season_import, "status", return_value=None):
        out["面板：状态清掉后不再显示旧的 stored"] = panel_seasons.import_state(True)["stage"] == "waiting_page"
    out["面板：录入模式没开时不显示状态"] = panel_seasons.import_state(False) is None
    season_import._write_error = None
    return out


def replay_checks():
    """离线复现工具：显式 4:3 时 1920×1080 的拉伸截图仍按 4:3 换算，不退回 16:9。"""
    out = {}
    from ocr import load_config
    import season_replay

    frame = np.zeros((1080, 1920, 3), np.uint8)
    cfg = load_config("season_stats.json")
    aspect, why = season_replay.resolve_aspect("4:3", frame, 16 / 9)
    boxes = season_replay.roi_boxes(cfg, frame.shape, aspect)
    out[f"复现工具：显式 4:3 不被 1920×1080 截图改成 16:9（{why}）"] = (
        abs(aspect - 4 / 3) < 1e-6 and "显式" in why)
    out[f"复现工具：4:3 的数据页 ROI 从 y=264 换到 y=198（{boxes['detect'][1]}）"] = (
        boxes["detect"][1] == (1335, 198, 1425, 232) and boxes["name"][1] == (440, 72, 1480, 129))
    auto, why_auto = season_replay.resolve_aspect("auto", frame, None)
    out[f"复现工具：auto 读不到视频设置时按截图比例，不瞎猜 4:3（{why_auto}）"] = (
        abs(auto - 16 / 9) < 1e-6)
    return out


def import_checks():
    """4:3 整条录入：自动检测、设置页手动选，各喂两张数据页，应该各存一项待核对、响一声。"""
    out = {}
    frame = np.zeros((1080, 1920, 3), np.uint8)

    def picture(key):
        return frame

    def rows_of(db):
        conn = storage.connect(db)
        rows = storage.season_rows(conn)
        conn.close()
        return rows

    def run(label, prepare):
        season_import.stop()
        prepare()
        season_import.start()
        SOUNDS_PLAYED.clear()
        with mock.patch.object(season_stats, "SeasonPage", FakeSeasonPage):
            _, _, log = run_collect(["A1", "A2"], picture, game_aspect=None)
        rows = rows_of(fake_game.last_db)
        seasons = [r for r in rows if r["kind"] != "career"]
        out[f"{label}：连续两帧稳定后存下 1 个赛季 + 生涯，待核对（{[(r['season'], r['kind'], r['games']) for r in rows]}）"] = (
            len(seasons) == 1 and seasons[0]["season"] == 30 and seasons[0]["games"] == 100
            and any(r["kind"] == "career" for r in rows) and all(r["status"] == "pending" for r in rows))
        out[f"{label}：成功读取时响一声（{list(SOUNDS_PLAYED)}）"] = list(SOUNDS_PLAYED) == ["summary"]
        out[f"{label}：日志写出 4:3、截图 1920×1080（{[l for l in log if '游戏画面比例' in l]}）"] = any(
            "游戏画面比例：4:3" in line and "1920×1080" in line for line in log)

    config = game_aspect.VIDEO_CONFIG
    config.write_text('"VideoConfig"\n{\n'
                      '\t"setting.fullscreen"\t\t"1"\n\t"setting.nowindowborder"\t\t"1"\n'
                      '\t"setting.defaultres"\t\t"1920"\n\t"setting.defaultresheight"\t\t"1440"\n}\n',
                      encoding="utf-16")
    app_settings.set_value(game_aspect.SETTING_KEY, "auto")
    run("自动检测 4:3", lambda: None)

    config.write_text('"VideoConfig"\n{\n'
                      '\t"setting.fullscreen"\t\t"1"\n\t"setting.nowindowborder"\t\t"1"\n'
                      '\t"setting.defaultres"\t\t"2560"\n\t"setting.defaultresheight"\t\t"1440"\n}\n',
                      encoding="utf-16")
    app_settings.set_value(game_aspect.SETTING_KEY, "4:3")
    run("设置页手动 4:3", lambda: None)

    app_settings.set_value(game_aspect.SETTING_KEY, "auto")
    config.unlink()
    season_import.stop()
    layout.set_game_aspect(None)
    return out


def collect_checks():
    """返回检查结果；没有截图返回 None。"""
    if not FOLDER.is_dir():
        return None
    names = {f.name[:4]: f for f in FOLDER.glob("*.jpg")}
    images = {}

    def picture(key):
        if key not in images:
            images[key] = load(names[key])
        return images[key]

    with ANSWERS.open(encoding="utf-8-sig") as f:
        answers = {r["frame"][:4]: r for r in csv.DictReader(f)}
    # S30 全部 → 下拉菜单开着 → S30 排位 → S27 全部（被说明框挡住）→ S13（0 局）→ S29 全部 → 又点回 S30 全部
    frames = ["0036", "0036", "0037", "0038", "0038", "0049", "0049", "0103", "0103", "0040", "0040", "0039",
              "0036", "0036"]
    ran_on = []
    real_create = ocr.create_engine

    def counting_engine(params=None):
        engine = real_create(params)

        def run(img, **kwargs):
            ran_on.append(fake_game.FakeCamera.showing)
            return engine(img, **kwargs)
        return run

    def rows_of(db):
        conn = storage.connect(db)
        out = storage.season_rows(conn)
        conn.close()
        return out

    out = {}
    season_import.start()
    SOUNDS_PLAYED.clear()
    with mock.patch.object(ocr, "create_engine", counting_engine):
        _, sleeps, log = run_collect(frames, picture, game_aspect="16:10")
    got = rows_of(fake_game.last_db)
    sounds = list(SOUNDS_PLAYED)
    want = {(30, "all"): "0036", (30, "ranked"): "0038", (29, "all"): "0040"}
    wrong = []
    for r in got:
        if r["kind"] == "career":
            if (r["games"], r["damage"], r["approx"]) != (10146, 4678720, "top5"):
                wrong.append(f"生涯合计 {r['games']} 局")
            continue
        answer = answers[want.pop((r["season"], r["kind"]), "????")] if (r["season"], r["kind"]) in want else None
        if answer is None:
            wrong.append(f"多存了第 {r['season']} 赛季 {r['kind']}")
            continue
        bad = [k for k in storage.SEASON_FIELDS if str(r[k]) != answer[k]]
        if bad or r["status"] != "pending" or r["player_name"] != "ImperialHzd" or r["review_note"]:
            wrong.append(f"第 {r['season']} 赛季 {r['kind']}：{bad or r['review_note']}")
    out[f"录入模式开着：S30 全部、S30 排位、S29 全部、生涯合计存成待核对，数字都对（{len(got)} 行；错的：{wrong or want or '无'}）"] = (
        len(got) == 4 and not wrong and not want)
    out["  被说明框挡住的 S27 不存，日志里提醒移开鼠标；0 局的 S13 不存，日志里说一句"] = (
        any("被鼠标弹出的说明框挡住" in line and "第 27 赛季" in line for line in log)
        and any("第 13 赛季 全部 0 局，不记" in line for line in log))
    out[f"  存一个赛季响一声，生涯合计不响，点回 S30 不再响（{sounds}）"] = sounds == ["summary"] * 3
    out["  日志写了开始、存了几项"] = (any("录入历史赛季数据：开始" in line for line in log)
                                and any("这次存了 4 项待核对" in line for line in log))
    stats_sleeps = [s for frame, s in sleeps if frame in ("0036", "0038", "0040")]
    out[f"  停在数据页时每 0.3 秒一张（{sorted(set(stats_sleeps))}）"] = stats_sleeps and max(stats_sleeps) <= 0.3

    season_import.stop()
    ran_on.clear()
    with mock.patch.object(ocr, "create_engine", counting_engine):
        run_collect(frames, picture, game_aspect="16:10")
    out[f"录入模式关着：一项都不存，数据页上一次识别都不跑（{len(ran_on)} 次）"] = (
        rows_of(fake_game.last_db) == [] and not ran_on)

    season_import.start()
    with mock.patch.object(live_collect.storage, "known_names", lambda conn: {"SomeoneElse"}):
        _, _, log = run_collect(frames[:5], picture, game_aspect="16:10")
    season_import.stop()
    told = [line for line in log if "不是 Evo 认识的你的名字" in line]
    out[f"页面上的名字不是 Evo 认识的（好友资料页）：不读，日志只说一次（{len(told)} 次）"] = (
        rows_of(fake_game.last_db) == [] and len(told) == 1)

    # 2026-11-13 测试员：对局里记的名字带战队标签，数据页上不带，以前当成别人的、一项不存
    season_import.start()
    with mock.patch.object(live_collect.storage, "known_names", lambda conn: {"[DOGE]ImperialHzd"}):
        _, _, log = run_collect(frames[:5], picture, game_aspect="16:10")
    season_import.stop()
    got = rows_of(fake_game.last_db)
    out[f"Evo 认识的名字带战队标签、数据页上不带：照样读（{len(got)} 行）"] = (
        len(got) == 3 and not any("不是 Evo 认识的你的名字" in line for line in log))
    out.update(traditional_checks())
    return out


def traditional_checks():
    """设置页选了繁体：录入模式按繁体的规则认数据页（2026-11-13 以前一直按简体，繁体一张都认不出）。"""
    if not TW_FOLDER.is_dir():
        return {}
    files = {f.name[:4]: f for f in TW_FOLDER.glob("*.jpg")}
    # 加载画面 → S31 全部 → S31 排位 → S30 全部
    frames = ["0001", "0003", "0003", "0004", "0004", "0005", "0005"]
    app_settings.set_value(game_lang.SETTING_KEY, "zh-TW")
    season_import.start()
    try:
        _, _, log = run_collect(frames, lambda key: load(files[key]), game_aspect="16:10")
    finally:
        season_import.stop()
        app_settings.set_value(game_lang.SETTING_KEY, game_lang.AUTO)
    conn = storage.connect(fake_game.last_db)
    got = [(r["season"], r["kind"], r["season_name"], r["games"], r["assists"], r["respawns"])
           for r in storage.season_rows(conn)]
    conn.close()
    want = [(31, "all", "破譯天機", 54, 76, 9), (31, "ranked", "排位", 54, 76, 9), (30, "all", "諸神烙印", 280, 317, 26),
            (None, "career", "大逃杀", 1671, 3437, 74)]
    return {f"设置页选了繁体：S31 全部、S31 排位、S30 全部、生涯合计存成待核对（{got}）": got == want}


def main():
    print("录入历史赛季数据（新表、录入模式、记录程序读数据页）")
    checks = {**table_checks(), **mode_checks(), **aspect_checks(), **feedback_checks(), **write_rate_checks(),
              **write_failure_checks(), **replay_checks(), **import_checks()}
    shots = collect_checks()
    if shots is None:
        print(f"  ⏭ 截图部分跳过：找不到 {FOLDER}（截图只在开发者电脑上，不在仓库里）")
    else:
        checks.update(shots)
    return report(checks)


if __name__ == "__main__":
    raise SystemExit(0 if main() is not False else 1)
