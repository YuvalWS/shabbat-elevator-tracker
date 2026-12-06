import logging

import pytest

from shabbat_elevator_tracker.config import config_from_dict
from shabbat_elevator_tracker.redact import LogRing, Scrubber, literals_from

HOSTILE = [
    "ffmpeg: Connection to rtsp://camuser:hunter2pass@camhost.example:8554/door failed",
    "stderr: [rtsp @ 0x55d] method DESCRIBE failed: 401 Unauthorized for 10.9.8.7:8554",
    "cannot save state: [Errno 13] Permission denied: '/var/lib/shabbat-elevator-tracker/state.json'",
    "bind to 2001:db8::1 failed; peer fe80::1ff:fe23:4567:890a",
    "device aa:bb:cc:dd:ee:ff left",
    "mail someone@example.com about it",
    "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789",
    "token=abcdef0123456789abcdef0123456789",
    "running ffmpeg version 6.1.1-3ubuntu5 with Python 3.11.9 and aiohttp/3.9.5",
    r"open C:\Users\someone\secrets.txt failed",
    "instance 3f2a9c1e5b7d4a6f8e0c2b4d6f8a0c1e started at commit d00a4c0",
    "host tracker.example.dev answered",
    "read /etc/shabbat-elevator-tracker/env",
]
DENY = ["hunter2", "camhost", "10.9.8", "8554", "/var/lib", "state.json", "2001:db8", "fe80", "aa:bb:cc", "someone@", "example.com",
        "abcdefghijklmnop", "abcdef0123456789", "6.1.1", "3.11.9", "3.9.5", "someone", "3f2a9c1e", "d00a4c0",
        "tracker.example", "/etc/", "camuser", "://"]


@pytest.mark.parametrize("text", HOSTILE)
def test_hostile_lines_lose_everything_identifying(text):
    s = Scrubber(["camhost", "camuser", "tracker.example.dev", "/var/lib/shabbat-elevator-tracker"])
    out = s.scrub(text)
    for bad in DENY:
        assert out is None or bad not in out, (text, out)


def test_the_services_own_sentences_survive():
    s = Scrubber()
    for line in ["sync: lock at 03:06:12 (audio)", "sync: stop expected 14:02:11 was not heard (3 in a row; warns at 3, pauses at 6)",
                 "slot 14:02:17: loudest sound 9.1 dB (threshold 25) 7.7 s from the expected time, 0 candidate(s) nearby",
                 "sync: paused after 1 missed stops (expected off hours); listening for the elevator to start again"]:
        assert s.scrub(line) == line


def test_literals_from_config_and_environment(monkeypatch):
    monkeypatch.setenv("SET_STREAM_PASSWORD", "s3cretvalue99")
    cfg = config_from_dict({"building": {"name": {"en": "Rose Tower", "he": "Tour Rose"}},
                            "audio": {"source": "rtsp://cam-host-one:8554/doorbell"},
                            "storage": {"data_dir": "/data/x"}})
    lits = literals_from(cfg)
    s = Scrubber(lits)
    out = s.scrub("Rose Tower: cannot reach cam-host-one with s3cretvalue99")
    assert out is not None and "Rose" not in out and "cam-host-one" not in out and "s3cretvalue99" not in out


def test_lines_that_still_look_unsafe_are_dropped_and_counted():
    s = Scrubber()
    assert s.scrub("password = something") is None
    assert s.dropped == 1


def test_ring_keeps_warnings_and_sync_lines_only_and_hides_exception_text():
    ring = LogRing(Scrubber())
    log = logging.getLogger("test_ring")
    log.setLevel(logging.INFO)
    log.addHandler(ring)
    try:
        log.info("sync: lock at 03:00:00 (audio)")
        log.info("listening on http://0.0.0.0:8080")
        log.info("something chatty")
        log.warning("stream lost")
        try:
            raise ValueError("/secret/path/inside/message")
        except ValueError:
            log.exception("tick failed")
        lines, dropped = ring.tail()
    finally:
        log.removeHandler(ring)
    msgs = [x["msg"] for x in lines]
    assert msgs[0].startswith("sync: lock") and "stream lost" in msgs[1]
    assert not any("chatty" in m or "8080" in m or "/secret" in m for m in msgs)
    assert any("ValueError" in m for m in msgs) and dropped == 0
