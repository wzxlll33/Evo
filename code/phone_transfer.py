"""在局域网用一次性二维码把 Evo 战绩 CSV 加密传给手机。"""

from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import secrets
import socket
import ssl
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread, Timer
from time import monotonic

import qr


MAX_BYTES = 16 * 1024 * 1024
TTL = 180
_LAN = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def interfaces():
    """优先列出系统默认出口，没接互联网时也能选本地地址。"""
    import psutil

    active = psutil.net_if_stats()
    addresses = {}
    for name, entries in psutil.net_if_addrs().items():
        if name not in active or not active[name].isup:
            continue
        for entry in entries:
            if entry.family == socket.AF_INET and entry.netmask:
                iface = ipaddress.IPv4Interface((entry.address, entry.netmask))
                if any(iface.ip in network for network in _LAN):
                    addresses[entry.address] = (name, iface.network)
    default = ""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # 只让系统选路，不发送数据包
            default = probe.getsockname()[0]
    except OSError:
        pass
    return dict(sorted(addresses.items(), key=lambda item: item[0] != default))


def _certificate(ip, private_key=None):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = (serialization.load_der_private_key(bytes.fromhex(private_key), password=None)
           if private_key else ec.generate_private_key(ec.SECP256R1()))
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Evo Phone Transfer")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(minutes=10))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address(ip))]), False)
            .sign(key, hashes.SHA256()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with TemporaryDirectory(prefix="evo-transfer-") as folder:
        cert_path = Path(folder) / "cert.pem"
        key_path = Path(folder) / "key.pem"
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                               serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        context.load_cert_chain(cert_path, key_path)
    return context, cert.fingerprint(hashes.SHA256()).hex()


class _Download(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        transfer = self.server.transfer
        if (self.path != "/records.csv" or self.headers.get("Origin")
                or not secrets.compare_digest(
                    self.headers.get("Authorization", "").encode("latin-1"), transfer.authorization)):
            self.send_error(404)
            return
        if transfer.state() != "waiting":
            self.send_error(410)
            return
        payload = transfer.payload
        self.send_response(200)
        self.send_header("Content-Type", "text/csv")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)
        transfer.stop("sent")


class _Server(HTTPServer):
    timeout = 0.25

    def get_request(self):
        connection, addr = super().get_request()
        if ipaddress.IPv4Address(addr[0]) not in self.transfer.network:
            connection.close()
            raise OSError("Not on the transfer subnet")
        connection.settimeout(4)
        with self.transfer.lock:
            if self.transfer.result != "waiting":
                connection.close()
                raise OSError("Transfer already closed")
            try:
                connection = self.transfer.context.wrap_socket(
                    connection, server_side=True, do_handshake_on_connect=False)
            except OSError:
                connection.close()
                raise
            self.transfer.connection = connection
        try:
            connection.do_handshake()
        except OSError:
            connection.close()
            raise
        return connection, addr

    def handle_error(self, _request, _addr):
        # 手机离开 Wi-Fi 或取消时，保留本次二维码供重试。
        pass


class Transfer:
    def __init__(self, ip, network, payload, ttl=TTL):
        self.context, fingerprint = _certificate(ip)
        self.network = network
        self.payload = payload
        self.lock = Lock()
        self.connection = None
        self.result = "waiting"
        token = secrets.token_urlsafe(24)
        self.authorization = b"Bearer " + token.encode("ascii")
        self.server = _Server((ip, 0), _Download)
        self.server.transfer = self
        self.code = f"evo-transfer:1:{ip}:{self.server.server_port}:{fingerprint}:{token}"
        self.deadline = monotonic() + ttl
        self.timer = Timer(ttl, self.stop, args=("expired",))
        self.timer.daemon = True
        self.timer.start()
        Thread(target=self._serve, daemon=True, name="Evo phone transfer").start()

    def svg(self):
        return qr.svg(self.code)

    def state(self):
        with self.lock:
            return self.result

    def stop(self, result="cancelled"):
        with self.lock:
            if self.result != "waiting":
                return
            self.result = result
            self.timer.cancel()
            if self.connection is not None and result != "sent":
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _serve(self):
        try:
            while self.state() == "waiting":
                self.server.handle_request()
        finally:
            # 先清掉战绩再关端口：端口一关，内存里的这份 CSV 一定已经清了
            self.payload = b""
            self.connection = None
            self.server.server_close()
