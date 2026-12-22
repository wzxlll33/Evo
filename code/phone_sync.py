"""手机配对和局域网战绩同步。桌面发现变更后立即唤醒手机的等待请求。"""

from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
import re
import secrets
import sqlite3
from threading import BoundedSemaphore, Condition, Event, Lock, Thread
from time import monotonic

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

import data_move
import match_sync
from paths import DB_PATH
import phone_transfer
import secret_store


PORT = 37641
POLL_SECONDS = 2
WAIT_SECONDS = 25
TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
log = logging.getLogger(__name__)


class Journal:
    """保留每局最新的变更和删除标记，游标失效时重发当前快照。"""

    SCHEMA = 2  # 2 带队友和桌面端账号对照键，客户端升级时需重拉完整快照

    def __init__(self):
        self.epoch = secrets.token_hex(16)
        self.revision = 0
        self.entries = OrderedDict()
        self.records = {}

    def update(self, records):
        if records == self.records:
            return False
        changed = [key for key, record in records.items() if self.records.get(key) != record]
        changed.extend(self.records.keys() - records.keys())
        if len(self.entries) > len(records) + 4096:
            self.__init__()
            changed = list(records)
        for key in changed:
            self.revision += 1
            self.entries.pop(key, None)
            self.entries[key] = (self.revision, records.get(key))
        self.records = records
        return True

    def page(self, cursor):
        reset = not cursor or cursor[0] != self.epoch or cursor[1] > self.revision
        after = 0 if reset else cursor[1]
        if not reset and after == self.revision:
            return None
        if reset:
            pending = sorted(((key, self.entries[key][0], record) for key, record in self.records.items()),
                             key=lambda item: item[1])
        else:
            pending = sorted(((key, seq, record) for key, (seq, record) in self.entries.items()
                              if seq > after), key=lambda item: item[1])
        page = pending[:match_sync.BATCH + 1]
        batch = page[:match_sync.BATCH]
        return {"schema": self.SCHEMA, "epoch": self.epoch, "cursor": batch[-1][1] if batch else self.revision, "reset": reset,
                "more": len(page) > len(batch), "changes": [
                    {"id": int(key), "record": None if record is None else dict(record, match_id=int(key))}
                    for key, _, record in batch
                ]}


class _Server(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, sync, port):
        self.sync = sync
        self.slots = BoundedSemaphore(8)
        super().__init__(("0.0.0.0", port), _Handler)

    def verify_request(self, request, address):
        return self.sync.local_peer(address[0])

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            request.settimeout(4)
            with self.sync.tls.wrap_socket(request, server_side=True) as encrypted:
                self.finish_request(encrypted, address)
        except OSError:
            pass  # 手机锁屏或离开局域网会中断连接。
        finally:
            self.shutdown_request(request)
            self.slots.release()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def send(self, status, result=None):
        body = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode() if result is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Origin") or self.headers.get("Transfer-Encoding"):
            self.send(404)
            return
        credential = self.headers.get("Authorization", "").removeprefix("Bearer ")
        if not TOKEN.fullmatch(credential):
            self.send(404)
            return
        sync = self.server.sync
        if self.path == "/pair":
            device = self.headers.get("X-Evo-Device", "")
            try:
                pair_secret = self.headers.get("X-Evo-Pair", "")
                ok = (TOKEN.fullmatch(device) and TOKEN.fullmatch(pair_secret)
                      and sync.claim(credential, device, pair_secret))
            except OSError:
                log.exception("无法保存手机配对")
                self.send(503)
                return
            self.send(200 if ok else 410, {} if ok else None)
            return
        if self.path != "/changes":
            self.send(404)
            return
        if not secrets.compare_digest(credential, sync.config.get("paired", "")):
            self.send(410)
            return
        device = self.headers.get("X-Evo-Device", "")
        if (not TOKEN.fullmatch(device)
                or not secrets.compare_digest(device, sync.config.get("device", ""))):
            self.send(404)
            return
        cursor = self.headers.get("X-Evo-Cursor", "")
        parsed = re.fullmatch(r"([0-9a-f]{32}):([0-9]{1,15})", cursor)
        if cursor and not parsed:
            self.send(400)
            return
        cursor = (parsed[1], int(parsed[2])) if parsed else None
        self.send(*sync.wait(credential, cursor))


class Sync:
    def __init__(self, db_path, port=PORT):
        self.path = db_path.with_name("phone-lan-sync.bin")
        self.db_path = db_path
        self.port = port
        self.changed = Condition()
        self.stopped = Event()
        self.journal = Journal()
        self.config = secret_store.load(self.path) or {}
        self.offer = None
        self.ready = False
        self.networks = ()
        self.server = None

    def _refresh_networks(self):
        self.networks = tuple(network for _, network in phone_transfer.interfaces().values())

    def local_peer(self, address):
        ip = ipaddress.IPv4Address(address)
        return any(ip in subnet for subnet in self.networks)

    def start(self):
        if self.server is not None:
            return
        config = self.config
        if "key" not in config:
            key = ec.generate_private_key(ec.SECP256R1())
            config = {**config, "key": key.private_bytes(
                serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()).hex()}
        self.tls, self.pin = phone_transfer._certificate("0.0.0.0", config["key"])
        self._refresh_networks()
        server = _Server(self, self.port)
        self.server = server
        self.config = config
        Thread(target=server.serve_forever, daemon=True, name="phone-sync-https").start()
        Thread(target=self._watch, daemon=True, name="phone-sync-watch").start()

    def close(self):
        self.stopped.set()
        with self.changed:
            self.changed.notify_all()
        if self.server:
            self.server.shutdown()
            self.server.server_close()

    def _watch(self):
        sender = match_sync.Sender(self.db_path)
        last_error = None
        try:
            while not self.stopped.is_set():
                try:
                    self._refresh_networks()
                    if not self.config.get("device") or data_move.busy():
                        sender.close()
                    else:
                        stamp, records = sender._snapshot(())
                        if records is not None:
                            with self.changed:
                                changed = self.journal.update(records)
                                if changed or not self.ready:
                                    self.ready = True
                                    self.changed.notify_all()
                            sender.done = stamp
                    last_error = None
                except (OSError, sqlite3.Error) as error:
                    if type(error) is not last_error:
                        log.warning("手机同步：暂时无法读取战绩（%s）", type(error).__name__)
                        last_error = type(error)
                self.stopped.wait(POLL_SECONDS)
        finally:
            sender.close()

    def begin(self, session, ip):
        with self.changed:
            if self.config.get("device"):
                raise ValueError("已配对一部手机。更换设备前请先解除配对。")
            bootstrap = secrets.token_urlsafe(24)
            self.offer = (session, bootstrap, monotonic() + phone_transfer.TTL)
            self.offer_pair = secrets.token_urlsafe(24)
            return f"evo-sync:2:{ip}:{self.server.server_port}:{self.pin}:{bootstrap}"

    def state(self, session, cancel=False):
        with self.changed:
            if self.config.get("device"):
                return "paired"
            if self.offer and self.offer[0] == session:
                if cancel or self.offer[2] <= monotonic():
                    self.offer = None
                else:
                    return "waiting"
            return "cancelled"

    def claim(self, bootstrap, device, pair_secret):
        with self.changed:
            offer = self.offer
            if (not offer or offer[2] <= monotonic()
                    or not secrets.compare_digest(offer[1], bootstrap)):
                return False
            if self.config.get("device"):
                return secrets.compare_digest(device, self.config["device"])
            config = {**self.config, "device": device, "paired": pair_secret}
            secret_store.save(self.path, config)
            self.config = config
            return True

    def revoke(self):
        with self.changed:
            if self.config.get("device"):
                config = {key: value for key, value in self.config.items() if key != "device"}
                secret_store.save(self.path, config)
                self.config = config
            self.offer = None
            self.changed.notify_all()

    def wait(self, credential, cursor):
        deadline = monotonic() + WAIT_SECONDS
        with self.changed:
            while not self.stopped.is_set():
                if self.ready:
                    page = self.journal.page(cursor)
                    if page is not None:
                        return 200, page
                left = deadline - monotonic()
                if left <= 0:
                    return (204 if self.ready else 503), None
                self.changed.wait(left)
        return 503, None


_lock = Lock()
_service = None


def service(db_path=DB_PATH, *, create=False):
    global _service
    with _lock:
        if _service is None:
            _service = Sync(db_path)
        if create or _service.config.get("device"):
            _service.start()
        return _service


def start(log_message, stop):
    if not DB_PATH.with_name("phone-lan-sync.bin").is_file():
        return

    def run():
        try:
            while not stop.is_set():
                try:
                    sync = service()
                except OSError:
                    log_message("手机同步：暂时无法打开局域网端口，稍后重试")
                    stop.wait(30)
                    continue
                stop.wait()
                sync.close()
                return
        except ValueError:
            log_message("手机同步：配对信息已损坏，请在设置中重新配对")

    Thread(target=run, daemon=True, name="phone-sync-start").start()
