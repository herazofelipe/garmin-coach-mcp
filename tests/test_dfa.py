"""DFA α1 from the FIT file's RR intervals. Garmin is never contacted."""
import io
import random
import struct
import zipfile


def _fit(rr_ms, chunk=8):
    """Minimal FIT: a record message with a developer field (to skip) and hrv messages."""
    body = bytearray()
    # local 1: record (20) with timestamp (253, uint32) + 1 developer field of 2 bytes
    body += bytes([0x61, 0, 0]) + struct.pack("<H", 20) + bytes([1, 253, 4, 0x86])
    body += bytes([1, 0, 2, 0])
    body += bytes([0x01]) + struct.pack("<I", 1000) + b"\x00\x00"
    # local 0: hrv (78), field 0 = uint16[chunk]
    body += bytes([0x40, 0, 0]) + struct.pack("<H", 78) + bytes([1, 0, 2 * chunk, 0x84])
    for i in range(0, len(rr_ms), chunk):
        vals = list(rr_ms[i:i + chunk]) + [0xFFFF] * (chunk - len(rr_ms[i:i + chunk]))
        body += bytes([0x00]) + struct.pack("<" + "H" * chunk, *vals)
    head = bytes([14, 0x20]) + struct.pack("<H", 2132) + struct.pack("<I", len(body))
    head += b".FIT" + b"\x00\x00"
    return head + bytes(body) + b"\x00\x00"


def test_fit_reader_reads_rr_and_skips_others(m):
    rr = [800, 810, 790, 805, 799, 801, 820, 780, 800, 795, 805]
    assert m._fit_rr_ms(_fit(rr)) == [float(v) for v in rr]


def test_alpha1_white_noise_vs_random_walk(m):
    rnd = random.Random(1)
    white = [600 + rnd.gauss(0, 20) for _ in range(300)]
    assert 0.35 < m._dfa_alpha1(white) < 0.65
    walk, v = [], 600.0
    for _ in range(300):
        v += rnd.gauss(0, 5)
        walk.append(v)
    assert m._dfa_alpha1(walk) > 1.2


def test_artifacts_are_flagged(m):
    rr = [800.0] * 20 + [400.0] + [800.0] * 20 + [3000.0]
    beats = m._clean_rr(rr)
    assert [i for i, (_, _, ok) in enumerate(beats) if not ok] == [20, 41]


def test_threshold_from_a_ramp(m):
    windows = [{"t_min": i, "hr": 120 + i, "alpha1": round(1.2 - 0.02 * i, 3),
                "artifacts_pct": 0} for i in range(50)]
    s = m._dfa_summary(windows)
    t1 = s["thresholds"]["hrvt1_hr_at_alpha1_0_75"]
    t2 = s["thresholds"]["hrvt2_hr_at_alpha1_0_5"]
    assert abs(t1["hr"] - 142) <= 1 and abs(t2["hr"] - 155) <= 1
    flat = [{"t_min": i, "hr": 140, "alpha1": 0.9, "artifacts_pct": 0} for i in range(40)]
    s = m._dfa_summary(flat)
    assert s["thresholds"]["hrvt1_hr_at_alpha1_0_75"] is None and s["thresholds"]["note"]
    assert s["time_min"]["alpha1_above_0_75"] > 0


def test_tool_end_to_end_and_missing_rr(m, fake_garmin):
    rnd = random.Random(2)
    rr = [int(700 + rnd.gauss(0, 25)) for _ in range(1200)]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("123_ACTIVITY.fit", _fit(rr))
    fake_garmin({"download_activity": lambda aid, fmt: buf.getvalue()})
    r = m.garmin_hrv_dfa("123", include_series=True)
    assert r["beats"] == 1200 and r["windows_used"] > 0 and r["series_per_min"]
    assert r["artifacts_pct"] < 5
    fake_garmin({"download_activity": lambda aid, fmt: _fit([800] * 10)})
    r = m.garmin_hrv_dfa("124")
    assert "error" in r and "Registrar VFC" in r["how_to"]
