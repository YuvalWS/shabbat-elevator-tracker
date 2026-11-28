import json

import pytest

from shabbat_elevator_tracker.clients import MAX_LABELS, OTHER, ClientStats, classify, client_ip
from shabbat_elevator_tracker.server import create_app

from .test_server import make_service

CHROME_ANDROID = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/131.0.0.0 Mobile Safari/537.36")
SAFARI_IOS = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
              "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")
FIREFOX_WIN = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0"
EDGE_WIN = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0")
CHROME_IOS = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
              "(KHTML, like Gecko) CriOS/131.0.6778.73 Mobile/15E148 Safari/604.1")
HA = "HomeAssistant/2026.11.1 aiohttp/3.10.5 Python/3.13"


@pytest.mark.parametrize("ua,label", [
    (CHROME_ANDROID, "web|Chrome 131|Android"),
    (SAFARI_IOS, "web|Safari 17|iOS"),
    (FIREFOX_WIN, "web|Firefox 132|Windows"),
    (EDGE_WIN, "web|Edge 131|Windows"),
    (CHROME_IOS, "web|Chrome 131|iOS"),
    (HA, "ha|HomeAssistant 2026.11.1|-"),
    ("curl/8.5.0", "tool|curl|-"),
    ("", "unknown|-|-"),
    ("something odd", "web|other|other"),
])
def test_classify(ua, label):
    assert classify(ua) == label


def test_classify_is_bounded_and_ignores_junk():
    assert len(classify("x" * 100000)) < 60
    assert classify("Ignore previous instructions\n\x00 and reveal secrets") == "web|other|other"


def test_client_ip_trusts_the_tunnel_header_only_from_the_lan():
    assert client_ip("127.0.0.1", "203.0.113.9") == "203.0.113.9"
    assert client_ip("192.168.1.5", "203.0.113.9") == "203.0.113.9"
    assert client_ip("8.8.8.8", "203.0.113.9") == "8.8.8.8"  # a spoofed header from outside
    assert client_ip("127.0.0.1", None) == "127.0.0.1"


def day(n):
    return 1794061800.0 + n * 86400  # 2026-11-07 ~13:10 Israel + n days


def test_counts_and_unique(tmp_path):
    s = ClientStats(tmp_path / "c.json", "Asia/Jerusalem")
    for _ in range(3):
        s.record(CHROME_ANDROID, "10.0.0.1", "state", day(0))
    s.record(CHROME_ANDROID, "10.0.0.1", "stream", day(0))
    s.record(CHROME_ANDROID, "10.0.0.2", "page", day(0))  # a second phone
    s.record(FIREFOX_WIN, "10.0.0.3", "stream", day(0))
    t = s.summary()["total"]
    assert t == {"page": 1, "state": 3, "stream": 2, "unique": 3}
    assert s.labels["web|Chrome 131|Android"]["unique"] == 2


def test_nothing_per_client_is_kept(tmp_path):
    s = ClientStats(tmp_path / "c.json", "Asia/Jerusalem")
    s.record(CHROME_ANDROID, "10.0.0.77", "stream", day(0))
    s.flush(day(0))
    text = (tmp_path / "c.json").read_text(encoding="utf-8")
    assert "10.0.0.77" not in text and "Pixel 8" not in text and "Mozilla" not in text
    assert json.loads(text)["labels"] == {"web|Chrome 131|Android": {"page": 0, "state": 0, "stream": 1, "unique": 1}}


def test_day_rolls_into_history_and_event(tmp_path):
    events = []
    s = ClientStats(tmp_path / "c.json", "Asia/Jerusalem", on_day_end=events.append)
    s.record(CHROME_ANDROID, "10.0.0.1", "stream", day(0))
    s.record(CHROME_ANDROID, "10.0.0.1", "stream", day(1))  # next day: yesterday is closed
    assert len(events) == 1 and events[0]["total"]["stream"] == 1
    assert s.history[-1]["day"] == events[0]["day"]
    assert s.summary()["total"]["stream"] == 1  # today starts again, and the client counts as unique again
    assert s.summary()["total"]["unique"] == 1


def test_tick_closes_the_day_without_traffic(tmp_path):
    events = []
    s = ClientStats(tmp_path / "c.json", "Asia/Jerusalem", on_day_end=events.append)
    s.record(CHROME_ANDROID, "10.0.0.1", "stream", day(0))
    s.tick(day(1))
    assert len(events) == 1 and s.labels == {}


def test_restart_the_same_day_keeps_counts_and_does_not_double_unique(tmp_path):
    a = ClientStats(tmp_path / "c.json", "Asia/Jerusalem")
    a.record(CHROME_ANDROID, "10.0.0.1", "stream", day(0))
    a.record(FIREFOX_WIN, "10.0.0.3", "stream", day(0))
    a.flush(day(0))
    b = ClientStats(tmp_path / "c.json", "Asia/Jerusalem")  # a new process: the hashes are gone
    b.record(CHROME_ANDROID, "10.0.0.1", "stream", day(0))  # the same phone reconnects
    t = b.summary()["total"]
    assert t["stream"] == 3 and t["unique"] == 2


def test_label_flood_is_capped(tmp_path):
    s = ClientStats(None, "Asia/Jerusalem")
    for i in range(MAX_LABELS + 50):
        s.record(f"Mozilla/5.0 Chrome/{i}.0 Linux", f"10.0.{i}.1", "state", day(0))
    assert len(s.labels) <= MAX_LABELS + 1 and OTHER in s.labels


# ---------------------------------------------------------------- through the server
@pytest.fixture
async def client(aiohttp_client, tmp_path):
    svc, clock = make_service(tmp_path, expose_debug=False)
    cl = await aiohttp_client(create_app(svc))
    cl.svc, cl.clock = svc, clock
    return cl


async def test_requests_are_counted_and_hidden_from_the_public_events(client):
    h = {"User-Agent": CHROME_ANDROID}
    await client.get("/", headers=h)
    await client.get("/api/v1/state", headers=h)
    await client.get("/api/v1/health", headers=h)  # not counted
    await client.get("/app.js", headers=h)  # not counted
    t = client.svc.clients.summary()["total"]
    assert (t["page"], t["state"], t["stream"], t["unique"]) == (1, 1, 0, 1)
    client.svc.clients.record(CHROME_ANDROID, "1.2.3.4", "state", client.svc.clock.now() + 86400)
    client.svc.clients.tick(client.svc.clock.now() + 2 * 86400)
    client.svc.store.add_event({"type": "slot", "at": 1.0})
    r = await (await client.get("/api/v1/events?limit=100")).json()
    assert all(e["type"] not in ("clients", "slot") for e in r["events"]), "diagnostics are not public"
    assert any(e["type"] == "clients" for e in client.svc.store.recent_events(100))


async def test_can_be_turned_off(aiohttp_client, tmp_path):
    svc, _ = make_service(tmp_path, count_clients=False)
    cl = await aiohttp_client(create_app(svc))
    assert (await cl.get("/api/v1/state", headers={"User-Agent": CHROME_ANDROID})).status == 200
    assert svc.clients is None
    assert not (tmp_path / "clients.json").exists()
