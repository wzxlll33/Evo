"""检查手机局域网同步的配对接口、变更游标、删除和重建快照。"""

from contextlib import closing
import http.client
import hashlib
import ipaddress
import json
import ssl
from tempfile import TemporaryDirectory
from pathlib import Path
from time import sleep
from unittest.mock import patch
from uuid import uuid4

import fake_game  # noqa: F401  添加 code/ 到搜索路径
import phone_sync
import storage


def main():
    journal = phone_sync.Journal()
    assert journal.update({"1": {"kills": 1}, "2": {"kills": 2}})
    first = journal.page(None)
    assert first["reset"] is True
    assert first["cursor"] == 2
    assert [change["id"] for change in first["changes"]] == [1, 2]

    assert journal.update({"1": {"kills": 3}})
    second = journal.page((first["epoch"], first["cursor"]))
    assert second["changes"] == [
        {"id": 1, "record": {"kills": 3, "match_id": 1}},
        {"id": 2, "record": None},
    ]
    assert journal.update({})
    deleted = journal.page((second["epoch"], second["cursor"]))
    assert deleted["changes"] == [{"id": 1, "record": None}]

    assert journal.update({"3": {"kills": 4}})
    rebuilt = journal.page(("0" * 32, 1))
    assert rebuilt["reset"] is True
    assert rebuilt["changes"] == [{"id": 3, "record": {"kills": 4, "match_id": 3}}]

    with TemporaryDirectory() as folder:
        database = Path(folder) / "evo.db"
        with closing(storage.connect(database)) as connection:
            match_id = storage.insert_match(connection, {"started_at": "2026-12-01 12:00:00",
                                                          "ended_at": "2026-12-01 12:15:00",
                                                          "player_name": "[DEUS] H3_", "kills": 3})
            connection.execute("INSERT INTO player_names (name_key, account_id, confirmed) VALUES (?, ?, 1)",
                               (storage.name_key("[DEUS] H3_"), 7))
            storage.save_teammates(connection, match_id, [{"slot": "left", "name": "队友A", "player_id": "001",
                                                           "legend": "寻血猎犬", "kills": 2, "assists": 1,
                                                           "knockdowns": 2, "damage": 220, "survival_time": 60,
                                                           "revives": 0, "respawns": 1}])
        interfaces = {"127.0.0.1": ("test", ipaddress.IPv4Network("127.0.0.0/8"))}
        with patch("phone_sync.phone_transfer.interfaces", return_value=interfaces), \
                patch("phone_sync.secret_store.save"):
            sync = phone_sync.Sync(database, port=0)
            sync.start()
            session = str(uuid4())
            code = sync.begin(session, "127.0.0.1")
            _, _, host, port, pin, bootstrap = code.split(":")
            device = "a" * 32
            credential = "b" * 32
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            try:
                with closing(http.client.HTTPSConnection(host, int(port), context=context, timeout=4)) as client:
                    client.connect()
                    certificate = client.sock.getpeercert(binary_form=True)
                    assert hashlib.sha256(certificate).hexdigest() == pin
                    client.request("GET", "/pair", headers={
                        "Authorization": "Bearer " + bootstrap,
                        "X-Evo-Device": device,
                        "X-Evo-Pair": credential,
                    })
                    assert client.getresponse().status == 200
                    client.request("GET", "/changes", headers={
                        "Authorization": "Bearer " + credential,
                        "X-Evo-Device": device,
                    })
                    response = client.getresponse()
                    status = response.status
                    page = json.loads(response.read()) if status == 200 else None
                    record = page["changes"][0]["record"]
                    assert status == 200 and record["kills"] == 3
                    assert record["account_key"] == "account:7"
                    assert record["account_name"] == "[DEUS] H3_"
                    assert record["mates"][0]["player_id"] == "001"
                    assert page["cursor"] > 0
                    assert sync.journal.page((page["epoch"], page["cursor"])) is None
                    client.request("GET", "/changes", headers={
                        "Authorization": "Bearer " + "c" * 32,
                        "X-Evo-Device": device,
                    })
                    assert client.getresponse().status == 410
            finally:
                sync.close()
    print("手机局域网同步游标、修正、删除和快照重建通过。")
    return True


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
