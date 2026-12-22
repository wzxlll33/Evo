"""战绩同步：从当前数据库提取安卓战绩字段，只上传新增、修改和删除的对局。"""

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

import account
import app_settings
import storage
from paths import DB_PATH

SETTING = "match_sync_account"
BATCH = 100
EVERY = 15
TEXT = {
    "started_at": 19, "ended_at": 19, "player_name": 128, "mode": 32, "map": 80, "legend": 80,
    "rp_source": 64, "rank_tier": 32, "rank_division": 16, "review_note": 256,
}
NUMBERS = (
    "placement", "squad_kills", "kills", "assists", "knockdowns", "participation",
    "damage", "survival_time", "revives", "respawns", "rp_delta", "rank_progress", "needs_review",
)
FIELDS = ("match_id", *TEXT, *NUMBERS)
MATE_FIELDS = ("slot", "name", "player_id", "legend", "kills", "assists", "knockdowns", "damage",
               "survival_time", "revives", "respawns")
TIME = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")


def enabled(account_id):
    return app_settings.get(SETTING) == account_id and bool(account_id)


def state_path(account_id, db_path=DB_PATH):
    return db_path.with_name(f"match-sync-{account_id}.json")


def status(account_id):
    try:
        state = json.loads(state_path(account_id).read_text(encoding="utf-8"))
        return state.get("at") if isinstance(state, dict) else None
    except (OSError, ValueError):
        return None


def _record(row, mates=(), account_key=None, account_name=None):
    if not isinstance(row["ended_at"], str) or not TIME.fullmatch(row["ended_at"]):
        return None
    result = {key: str(row[key])[:limit] if row[key] is not None else None for key, limit in TEXT.items()}
    result.update({key: row[key] if isinstance(row[key], int) and abs(row[key]) < 2**53 else None for key in NUMBERS})
    result["mates"] = [dict(mate) for mate in mates]
    result["account_key"] = account_key
    result["account_name"] = account_name
    return result


def _account_info(connection):
    """返回原始名字对应的手机账号键和显示名。

    player_names 是 Evo 桌面端处理改名、空格和 OCR 易混字符后的对照表。
    手机不能读取这张表，因此把已经确认的账号关系随每局一起带过去。
    """
    known = {row["name_key"]: str(row["account_id"])
             for row in connection.execute("SELECT name_key, account_id FROM player_names")}
    latest = {}
    for row in connection.execute("SELECT player_name, MAX(ended_at) AS ended_at FROM matches "
                                  "WHERE player_name IS NOT NULL GROUP BY player_name"):
        raw = row["player_name"]
        key = storage.name_key(raw)
        if key:
            latest[key] = (row["ended_at"] or "", raw)
    names = {}
    for key, (ended_at, raw) in latest.items():
        account_id = known.get(key)
        account_key = f"account:{account_id}" if account_id is not None else f"name:{key}"
        previous = names.get(account_key)
        if previous is None or ended_at >= previous[0]:
            names[account_key] = (ended_at, raw)
    result = {}
    for key, (_, raw) in latest.items():
        account_id = known.get(key)
        account_key = f"account:{account_id}" if account_id is not None else f"name:{key}"
        result[key] = account_key, names[account_key][1]
    return result


def _digest(record):
    return hashlib.sha256(json.dumps(record, ensure_ascii=False).encode("utf-8")).hexdigest()


class Sender:
    def __init__(self, db_path=DB_PATH):
        self.path = Path(db_path)
        self.connection = None
        self.file = None
        self.done = None

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        self.done = None

    def _snapshot(self, identity):
        info = self.path.stat()
        file = (info.st_dev, info.st_ino)
        if self.connection is None or self.file != file:
            self.close()
            self.connection = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
            self.connection.row_factory = sqlite3.Row
            self.file = file
        version = self.connection.execute("PRAGMA data_version").fetchone()[0]
        stamp = (*identity, version)
        if self.done == stamp:
            return stamp, None
        cursor = self.connection.execute(f"SELECT {', '.join(FIELDS)} FROM matches ORDER BY match_id")
        rows = list(cursor)
        account_info = _account_info(self.connection)
        mates = {}
        for mate in self.connection.execute(f"SELECT match_id, {', '.join(MATE_FIELDS)} FROM teammates "
                                            "ORDER BY match_id, slot"):
            mates.setdefault(str(mate["match_id"]), []).append({key: mate[key] for key in MATE_FIELDS})
        records = {}
        for row in rows:
            player_key = storage.name_key(row["player_name"]) if row["player_name"] else None
            info = account_info.get(player_key) if player_key else None
            record = _record(row, mates.get(str(row["match_id"]), ()), *(info or (None, None)))
            if record is not None:
                records[str(row["match_id"])] = record
        return stamp, records

    def run(self, account_id, device, stop):
        if stop.is_set() or not enabled(account_id):
            return 0
        stamp, current = self._snapshot((account_id, device))
        if current is None:
            return 0
        path = state_path(account_id, self.path)
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {}
        if state.get("device") != device:
            state = {"device": device, "ack": {}, "pending": []}
        ack = state["ack"]

        def persist():
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(temporary, path)

        digests = {key: _digest(record) for key, record in current.items()}
        sent = 0
        for _ in range(8):
            if stop.is_set() or not enabled(account_id):
                return sent
            if not state["pending"]:
                pending = [{"id": int(key), "record": None} for key in ack.keys() - current.keys()]
                pending.extend({"id": int(key), "record": current[key]} for key, digest in digests.items()
                               if ack.get(key) != digest)
                if not pending:
                    self.done = stamp
                    return sent
                state["pending"] = pending[:BATCH]
                state["generation"] = max(time.time_ns() // 1000, state.get("generation", 0) + 1)
                persist()
            account.call("PUT", "/v1/matches", {"changes": state["pending"], "generation": state["generation"]},
                         account_id=account_id)
            for entry in state["pending"]:
                key = str(entry["id"])
                if entry["record"] is None:
                    ack.pop(key, None)
                else:
                    ack[key] = _digest(entry["record"])
            sent += len(state["pending"])
            state["pending"] = []
            state["at"] = datetime.now().isoformat(timespec="seconds")
            persist()
        return sent


def start(log, stop):
    def loop():
        sender = Sender()
        delay = EVERY
        last_error = None
        try:
            while not stop.wait(delay):
                identity = account.state()
                if not identity or not enabled(identity["id"]):
                    sender.close()
                    delay = EVERY
                    continue
                try:
                    sent = sender.run(identity["id"], account.device_id(), stop)
                    if sent:
                        log(f"手机战绩同步：已发送 {sent} 条变更")
                    last_error = None
                    delay = EVERY
                except (account.AccountError, OSError, sqlite3.Error, ValueError) as error:
                    code = getattr(error, "code", None) or type(error).__name__
                    if code != last_error:
                        log(f"手机战绩同步：暂未完成（{code}），稍后重试")
                    last_error = code
                    delay = min(delay * 2, 300)
        finally:
            sender.close()

    threading.Thread(target=loop, name="match-sync", daemon=True).start()
