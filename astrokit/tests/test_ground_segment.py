"""Offline tests for ground_segment/ (REST client, RFC 6455 client, store,
ingestor, daemon, flight-stand preflight).

    python3 tests/test_ground_segment.py        (pytest also works)

Everything runs against an in-process fake server on 127.0.0.1 (http.server
plus a hand-written WebSocket endpoint on the same port). A socket guard
makes any attempt to reach a non-loopback host fail the test run.
"""
import base64
import contextlib
import hashlib
import http.server
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

for _v in ("SPACERACE_API_URL", "SPACERACE_API_TOKEN"):
    os.environ.pop(_v, None)

import astrokit as ak  # noqa: E402
from ground_segment import ws as gws  # noqa: E402
from ground_segment.config import Config  # noqa: E402
from ground_segment.daemon import (Daemon, ExampleOrbitMission,  # noqa: E402
                                   idempotency_key, plan_ascent_azimuth)
from ground_segment.http_api import (ApiError, PreflightError,  # noqa: E402
                                     SpaceRaceAPI, BudgetUnavailable,
                                     StateBudgetExceeded, azimuth_in_corridor,
                                     is_full_state_request)
from astrokit.wire import DsnPolicy  # noqa: E402
from ground_segment.ingestor import Ingestor  # noqa: E402
from ground_segment.store import Store  # noqa: E402

# ------------------------------------------------------ network guard
_real_create_connection = socket.create_connection
NETWORK_ATTEMPTS = []


def _guarded_create_connection(address, *a, **kw):
    host = address[0]
    if host not in ("127.0.0.1", "localhost", "::1"):
        NETWORK_ATTEMPTS.append(address)
        raise AssertionError("test tried to reach the network: %r"
                             % (address,))
    return _real_create_connection(address, *a, **kw)


socket.create_connection = _guarded_create_connection

TOKEN = "sr-test-token"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

CATALOG = {
    "earth_spaceports": [
        {"id": "earth_kourou", "name": "Kourou", "lat_deg": 5.236,
         "lon_deg": -52.768, "min_azimuth_deg": 20.0,
         "max_azimuth_deg": 100.0},
        {"id": "earth_vandenberg", "lat_deg": 34.7, "lon_deg": -120.6,
         "min_azimuth_deg": 150.0, "max_azimuth_deg": 210.0},
    ],
    "nodes": [
        {"id": "earth", "parent": "Sun"},
        {"id": "leo_return", "parent": "earth", "orbital_elements": {
            "semi_major_axis_km": 6771.0, "eccentricity": 0.0,
            "inclination_deg": 51.6, "lon_asc_node_deg": 0.0,
            "arg_periapsis_deg": 0.0, "mean_anomaly_epoch_deg": 0.0,
            "orbital_period_hours": 2 * 3.141592653589793 * (
                6771.0 ** 3 / ak.MU_EARTH) ** 0.5 / 3600.0}},
        {"id": "geo_ring", "parent": "earth", "orbital_elements": {
            "semi_major_axis_km": 42164.0, "eccentricity": 0.0,
            "inclination_deg": 51.6, "lon_asc_node_deg": 0.0,
            "arg_periapsis_deg": 0.0, "mean_anomaly_epoch_deg": 77.0,
            "orbital_period_hours": 2 * 3.141592653589793 * (
                42164.0 ** 3 / ak.MU_EARTH) ** 0.5 / 3600.0}},
    ],
}

GOOD_SCRIPT = '''def step(telem, mem):
    alt = telem.get("alt_m", 0.0)
    if alt > 100000.0:
        return {"throttle": 0.0, "pitch_deg": 0.0}
    return {"throttle": 1.0, "pitch_deg": 90.0}
'''
LAMBDA_SCRIPT = '''def step(telem, mem):
    f = lambda x: x * 2.0
    return {"throttle": f(0.5)}
'''
SYNTAX_SCRIPT = "def step(telem, mem)\n    return {}\n"


# ------------------------------------------------------------ packets
def _telemetry(tick, node="earth_kourou", in_transit=False, clearance="clear"):
    return {"tick": tick, "cash": 4000000.0 - tick, "credit_debt": 0.0,
            "beamed_power_revenue_usd": 0.0,
            "orbital_compute_revenue_usd": 0.0,
            "home_spaceport_id": "earth_kourou",
            "home_weather": {"spaceport_id": "earth_kourou",
                             "wind_shear_ms": 8.0, "cloud_cover": 0.1,
                             "lightning_risk": 0.0, "clearance": clearance,
                             "next_clear_eta_ticks": 0},
            "in_transit_count": 1 if in_transit else 0,
            "command_queue_len": 0,
            "assemblies": [{"assembly_id": "asm_starter_lifter_1",
                            "label": "Starter Lifter Mk-I", "node_id": node,
                            "in_transit": in_transit,
                            "link_tier": "high_gain_pass", "health": 1.0,
                            "battery_kwh": 10.0, "fuel_t": 500.0,
                            "power_ratio": 1.0, "bus_temp_k": 290.0,
                            "has_fault": False}]}


def _cell(lat, lon):
    return {"body_id": "moon", "lat_deg": lat, "lon_deg": lon,
            "scanned_tick": 9, "noise_sigma": 0.08,
            "grades": {"water_ice": 0.06, "regolith": 0.9},
            "terrain_slope_deg": 6.4, "boulder_hazard": 0.14,
            "horizon_sun_mask": 0.86, "co2_atm_available": False}


EPOCH0 = [
    (10, "telemetry_pulse", _telemetry(10)),
    (10, "recon_geoscan", {"body_id": "moon", "pass_bandwidth_kbps": 1.0,
                           "cells_count": 2,
                           "cells": [_cell(-89.4, 122.0), _cell(-89.0, 120.0)]}),
    (11, "action_receipt", {"company_id": "co-test", "ok": True,
                            "summary": "Built x", "created_id": "asm-9",
                            "tick": 11}),
    (11, "event", {"tick": 11, "company_id": "co-test", "severity": "warning",
                   "category": "thermal_runaway", "message": "hot"}),
    (11, "flight_playback", {"id": "flt-0089", "tick": 11,
                             "assembly_id": "asm_starter_lifter_1",
                             "phase": "ascent", "outcome": "success",
                             "diagnostic": "Orbit achieved",
                             "achieved_apoapsis_m": 224800.0,
                             "achieved_periapsis_m": 162400.0,
                             "telemetry": [[0, 1, 2]] * 50}),
    (11, "telemetry_pulse", _telemetry(11)),
    (12, "order_fill", {"id": "trd-1", "tick": 12, "node_id": "llo_depot",
                        "commodity": "lox", "buyer_id": "co-test",
                        "seller_id": "co-x", "price": 1280.0,
                        "quantity": 12.5, "pad": "x" * 70000}),  # 64-bit len
    (12, "dm_received", {"id": "msg-1", "tick": 12, "sender_id": "co-x",
                         "recipient_id": "co-test", "topic": "t",
                         "body": "hi éè unicode"}),
    (12, "telemetry_pulse", _telemetry(12)),
]
EPOCH1 = [
    (0, "telemetry_pulse", _telemetry(0)),
    (0, "assay_discovery", {"node_id": "shackleton_rim", "survey_level": 2,
                            "direct_survey": True,
                            "revealed_deposits": {"water_ice": 0.058},
                            "discovered_quirk": "polar_perpetual_ridge"}),
    (1, "command_queued", {"command_id": "cmd-1",
                           "target_node": "shackleton_rim", "queued_tick": 1,
                           "queued_for_pass_tick": 3, "execute_tick": 4}),
]


def _envelopes(lst):
    return [{"seq": i + 1, "tick": t, "kind": k, "data": d}
            for i, (t, k, d) in enumerate(lst)]


# ------------------------------------------------------- fake server
class FakeState:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = []            # (method, path, query)
        self.tickets = set()
        self.used_tickets = set()
        self.ticket_n = 0
        self.epoch = 0
        self.packets = {0: _envelopes(EPOCH0), 1: _envelopes(EPOCH1)}
        self.published = {0: 0, 1: 0}
        self.page_size = 2
        self.backfill_calls = []
        self.ws_after_seq = []
        self.ws_conn = 0
        self.scenarios = []
        self.pongs = []
        self.unmasked_client_frames = 0
        self.client_close_codes = []
        self.scenario_errors = []
        self.action_posts = []
        self.idem_seen = {}
        self.fail_actions_n = 0       # respond 503 to the next N posts
        self.stand_posts = []
        self.stand_status = 200
        self.state_status = 200       # GET /v1/company/state response

    def wait_backfills(self, n, timeout=10.0):
        """Block the scenario until the client made n backfill requests (so
        the fake ring buffer does not grow under an in-flight backfill)."""
        deadline = time.monotonic() + timeout
        while len(self.backfill_calls) < n:
            if time.monotonic() > deadline:
                raise AssertionError("client never backfilled (%r)"
                                     % self.backfill_calls)
            time.sleep(0.005)

    def company_requests(self, prefix):
        return [r for r in self.requests if r[1].startswith(prefix)]


class SrvWS:
    """Server side of a WebSocket for the fake (unmasked frames out,
    masked frames in, asserted)."""

    def __init__(self, handler, state):
        self.h, self.state = handler, state
        handler.connection.settimeout(10)

    def send_frame(self, op, payload, fin=True):
        self.h.wfile.write(gws.encode_frame(op, payload, fin=fin, mask=False))

    def send_json(self, obj):
        self.send_frame(gws.OP_TEXT, json.dumps(obj))

    def recv_frame(self):
        r = self.h.rfile
        b0, b1 = r.read(2)
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack("!H", r.read(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", r.read(8))[0]
        if not b1 & 0x80:
            self.state.unmasked_client_frames += 1
            return b0 & 0x0F, r.read(n)
        key = r.read(4)
        data = bytes(c ^ key[i % 4] for i, c in enumerate(r.read(n)))
        return b0 & 0x0F, data

    def expect_pong(self):
        op, data = self.recv_frame()
        assert op == gws.OP_PONG, op
        self.state.pongs.append(data.decode())

    def close(self, code, reason):
        self.send_frame(gws.OP_CLOSE, struct.pack("!H", code) + reason.encode())
        try:
            op, data = self.recv_frame()
            if op == gws.OP_CLOSE and len(data) >= 2:
                self.state.client_close_codes.append(
                    struct.unpack("!H", data[:2])[0])
        except (OSError, ValueError):
            pass


def make_handler(state):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj, headers=None):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _authed(self):
            return self.headers.get("Authorization") == "Bearer " + TOKEN

        def _route(self, method):
            u = urllib.parse.urlsplit(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            with state.lock:
                state.requests.append((method, u.path, q))
            body = None
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                body = json.loads(self.rfile.read(n))
            if u.path == "/ws/company/stream":
                return self._ws(q)
            if u.path == "/v1/health":
                return self._send(200, {"status": "ok", "tick": 12})
            if u.path == "/v1/event":
                return self._send(200, {"retention_window_ticks": 16})
            if u.path == "/v1/catalog":
                return self._send(200, CATALOG)
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            if u.path == "/v1/company/ws-ticket" and method == "POST":
                with state.lock:
                    state.ticket_n += 1
                    t = "wst-%d" % state.ticket_n
                    state.tickets.add(t)
                return self._send(200, {"ok": True, "ticket": t,
                                        "expires_in_seconds": 60,
                                        "scope": "team:co-test"})
            if u.path == "/v1/company/stream":
                after = int(q["after_seq"])
                limit = int(q["limit"])
                assert 1 <= limit <= 1000
                state.backfill_calls.append(after)
                ep = state.epoch
                avail = [p for p in state.packets[ep][:state.published[ep]]
                         if p["seq"] > after]
                page = avail[:min(limit, state.page_size)]
                return self._send(200, {
                    "company_id": "co-test", "current_tick": 12,
                    "stream_epoch": ep, "retention_window_ticks": 16,
                    "min_available_seq": 1,
                    "latest_seq": state.published[ep],
                    "buffer_evicted_before_seq": None,
                    "buffer_evicted_before_tick": None,
                    "has_more": len(avail) > len(page), "packets": page})
            if u.path == "/v1/company/actions" and method == "POST":
                state.action_posts.append(body)
                if state.fail_actions_n > 0:
                    state.fail_actions_n -= 1
                    return self._send(503, {"error": "unavailable"},
                                      {"Retry-After": "0"})
                key = body.get("idempotency_key")
                dup = key is not None and key in state.idem_seen
                if not dup and key is not None:
                    state.idem_seen[key] = body
                return self._send(200, {"ok": True, "company_id": "co-test",
                                        "queued": 0 if dup else
                                        len(body["actions"]),
                                        "deduplicated": dup})
            if u.path in ("/v1/company/state", "/v1/company/telemetry"):
                if state.state_status != 200:
                    return self._send(state.state_status,
                                      {"error": "unavailable"},
                                      {"Retry-After": "0"})
                return self._send(200, {"tick": 12, "cash_usd": 4e6})
            if u.path == "/v1/company/test-stand/flight" and method == "POST":
                state.stand_posts.append(body)
                if state.stand_status != 200:
                    return self._send(state.stand_status,
                                      {"error": "worker_unavailable"})
                return self._send(200, {"ok": True, "outcome": "success",
                                        "charged_usd": 2000})
            return self._send(404, {"error": "not_found", "path": u.path})

        def _ws(self, q):
            t = q.get("ticket")
            with state.lock:
                ok = t in state.tickets and t not in state.used_tickets
                if ok:
                    state.used_tickets.add(t)
            if not ok or self.headers.get("Upgrade", "").lower() != \
                    "websocket" or self.headers.get(
                        "Sec-WebSocket-Version") != "13":
                return self._send(401, {"error": "bad_ticket"})
            key = self.headers["Sec-WebSocket-Key"]
            acc = base64.b64encode(hashlib.sha1(
                (key + WS_GUID).encode()).digest()).decode()
            self.wfile.write((
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n"
                % acc).encode())
            state.ws_after_seq.append(int(q.get("after_seq", -1)))
            idx = state.ws_conn
            state.ws_conn += 1
            self.close_connection = True
            try:
                if idx < len(state.scenarios):
                    state.scenarios[idx](SrvWS(self, state))
            except Exception as exc:  # surfaced by the test
                state.scenario_errors.append(repr(exc))

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

    return H


@contextlib.contextmanager
def fake_server():
    state = FakeState()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                          make_handler(state))
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield state, "http://127.0.0.1:%d" % srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def make_config(base_url, tmp, **kw):
    d = dict(base_url=base_url, token=TOKEN, use_env_proxy=False,
             allow_legacy_writer=True,
             db_path=os.path.join(tmp, "gs.db"),
             catalog_cache_path=os.path.join(tmp, "catalog.json"),
             http_retry_delays_s=(0.0, 0.0, 0.0), ws_ping_interval_s=5.0,
             ws_ping_timeout_s=5.0, home_spaceport_id="earth_kourou")
    d.update(kw)
    return Config(**d)


# ================================================================ tests
def test_ws_frame_codec():
    assert gws.accept_key("dGhlIHNhbXBsZSBub25jZQ==") == \
        "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="              # RFC 6455 1.3 example
    for n in (0, 5, 125, 126, 1000, 65535, 65536, 70001):
        payload = os.urandom(n)
        raw = gws.encode_frame(gws.OP_BINARY, payload, mask=True)
        assert raw[1] & 0x80, "client frames must be masked"
        (fin, op, got, masked), used = gws.parse_frame(raw)
        assert (fin, op, got, masked, used) == (True, gws.OP_BINARY,
                                                payload, True, len(raw))
        assert gws.parse_frame(raw[:-1]) is None or n == 0
    # RFC 6455 5.7: masked "Hello"
    raw = bytes([0x81, 0x85, 0x37, 0xfa, 0x21, 0x3d, 0x7f, 0x9f, 0x4d, 0x51,
                 0x58])
    assert gws.parse_frame(raw)[0][2] == b"Hello"
    for bad in (bytes([0x89, 126, 0, 200]) + b"x" * 200,  # long control
                bytes([0x09, 0]),                            # fragmented ping
                bytes([0xC1, 0])):                           # RSV1
        try:
            gws.parse_frame(bad)
        except gws.ProtocolError:
            continue
        raise AssertionError("accepted bad frame %r" % bad[:4])


def _scenario_epoch0(st):
    def run(w):
        pk = st.packets[0]
        st.published[0] = 3
        w.send_json({"kind": "hello", "company_id": "co-test",
                     "current_tick": 11, "home_spaceport_id": "earth_kourou",
                     "stream_epoch": 0, "latest_seq": 3,
                     "min_available_seq": 1, "retention_window_ticks": 16,
                     "buffer_evicted_before_seq": None,
                     "buffer_evicted_before_tick": None})
        for p in pk[:3]:
            w.send_json(p)
        st.published[0] = 6
        w.send_json(pk[5])                 # seq 6: gap 4..5
        st.wait_backfills(2)
        w.send_frame(gws.OP_PING, b"hb")
        w.expect_pong()
        st.published[0] = 8
        w.send_json({"kind": "stream_lagged", "skipped": 2, "latest_seq": 8,
                     "min_available_seq": 1, "hint": "poll"})
        st.wait_backfills(3)
        w.send_json(pk[7])                 # seq 8 again (duplicate)
        st.published[0] = 9
        txt = json.dumps(pk[8]).encode()
        a, b = len(txt) // 3, 2 * len(txt) // 3
        w.send_frame(gws.OP_TEXT, txt[:a], fin=False)
        w.send_frame(gws.OP_PING, b"mid")  # control frame inside a message
        w.send_frame(gws.OP_CONT, txt[a:b], fin=False)
        w.send_frame(gws.OP_CONT, txt[b:], fin=True)
        w.expect_pong()
        w.close(1001, "restart")
    return run


def _scenario_epoch1(st):
    def run(w):
        st.epoch = 1
        st.published[1] = 2
        w.send_json({"kind": "hello", "company_id": "co-test",
                     "current_tick": 1, "home_spaceport_id": "earth_kourou",
                     "stream_epoch": 1, "latest_seq": 2,
                     "min_available_seq": 1, "retention_window_ticks": 16,
                     "buffer_evicted_before_seq": None,
                     "buffer_evicted_before_tick": None})
        st.wait_backfills(4)
        st.published[1] = 3
        w.send_json(st.packets[1][2])
        w.close(1000, "bye")
    return run


def test_ingestor_end_to_end():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        st.scenarios = [_scenario_epoch0(st), _scenario_epoch1(st)]
        cfg = make_config(url, tmp)
        sleeps = []
        ing = Ingestor(cfg, sleep=sleeps.append)
        stats = ing.run(max_connections=2)
        assert not st.scenario_errors, st.scenario_errors

        # ticket per connection, after_seq cursor on the URL
        assert len(st.used_tickets) == 2
        assert st.ws_after_seq == [0, 9], st.ws_after_seq
        assert sleeps == [0.5], sleeps                 # backoff reset by hello
        # backfill: seq gap (after 3, paged 3 -> 5), stream_lagged (after 6),
        # epoch reset (after 0)
        assert st.backfill_calls == [3, 5, 6, 0], st.backfill_calls
        assert ing.backfill_calls == [3, 5, 6, 0]
        assert st.pongs == ["hb", "mid"], st.pongs
        assert st.unmasked_client_frames == 0
        deadline = time.monotonic() + 5.0     # server thread may lag us
        while len(st.client_close_codes) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert st.client_close_codes == [1001, 1000], st.client_close_codes

        s = ing.store
        rows = s.conn.execute(
            "SELECT stream_epoch, seq, kind, payload_json FROM "
            "stream_packets ORDER BY stream_epoch, seq").fetchall()
        got = [(r[0], r[1]) for r in rows]
        want = [(0, i) for i in range(1, 10)] + [(1, i) for i in range(1, 4)]
        assert got == want, got                       # every packet, once
        for (ep, seq, kind, pj) in rows:
            src = st.packets[ep][seq - 1]
            assert kind == src["kind"] and json.loads(pj) == src["data"]
        assert stats["dup"] == 2 and stats["new"] == 12, stats
        assert s.cursor() == (1, 3)
        assert s.conn.execute("SELECT COUNT(*) FROM flight_logs").fetchone()[0] == 1
        assert s.conn.execute("SELECT COUNT(*) FROM geoscan_cells").fetchone()[0] == 2
        assert s.conn.execute("SELECT COUNT(*) FROM assay_discoveries").fetchone()[0] == 1
        tel = s.conn.execute("SELECT stream_epoch, tick, weather_clearance, "
                             "cash FROM telemetry ORDER BY stream_epoch, "
                             "seq").fetchall()
        assert [tuple(r) for r in tel] == [(0, 10, "clear", 3999990.0),
                                           (0, 11, "clear", 3999989.0),
                                           (0, 12, "clear", 3999988.0),
                                           (1, 0, "clear", 4000000.0)]
        n_asm = s.conn.execute("SELECT COUNT(*) FROM assembly_telemetry "
                               "WHERE assembly_id = 'asm_starter_lifter_1'"
                               ).fetchone()[0]
        assert n_asm == 4
        tr = s.conn.execute("SELECT old_epoch, old_last_seq, new_epoch FROM "
                            "epoch_transitions").fetchall()
        assert [tuple(r) for r in tr] == [(0, 9, 1)]
        s.close()


def test_ingestor_restart_resumes_from_cursor():
    """A second ingestor on the same DB resumes at the stored cursor and a
    same-epoch replay is fully deduplicated."""
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        cfg = make_config(url, tmp)
        store = Store(cfg.db_path)
        for p in st.packets[0][:5]:
            store.persist_packet(0, p)

        def run(w):
            st.published[0] = 9
            w.send_json({"kind": "hello", "stream_epoch": 0, "latest_seq": 9,
                         "min_available_seq": 1,
                         "buffer_evicted_before_seq": None})
            for p in st.packets[0][3:9]:          # 4..9 (4,5 dup)
                w.send_json(p)
            w.close(1000, "")
        st.scenarios = [run]
        ing = Ingestor(cfg, store=store, sleep=lambda s: None)
        assert ing.last_seq == 5 and ing.epoch == 0
        ing.run(max_connections=1)
        assert st.ws_after_seq == [5]
        assert st.backfill_calls == []
        n = store.conn.execute("SELECT COUNT(*) FROM stream_packets").fetchone()[0]
        assert n == 9 and store.cursor() == (0, 9)
        store.close()


def test_hello_eviction_gap_logged():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config("http://127.0.0.1:9", tmp)
        store = Store(cfg.db_path)
        store.persist_packet(0, {"seq": 3, "tick": 1, "kind": "event",
                                 "data": {}})
        ing = Ingestor(cfg, store=store)
        ing.handle_message({"kind": "hello", "stream_epoch": 0,
                            "latest_seq": 500, "min_available_seq": 200,
                            "buffer_evicted_before_seq": 200})
        gaps = store.conn.execute("SELECT stream_epoch, from_seq, to_seq, "
                                  "reason FROM stream_gaps").fetchall()
        assert [tuple(g) for g in gaps] == [(0, 3, 200, "evicted_hello")]
        assert ing.stats["epoch_resets"] == 0
        store.close()


def test_same_epoch_regression_archives_old_rows():
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(os.path.join(tmp, "a.db"))
        for p in _envelopes(EPOCH0)[:4]:
            store.persist_packet(0, p)
        store.record_epoch_transition(0, 4, 0, {"kind": "hello"})
        assert store.cursor() == (0, 0)
        assert store.persist_packet(0, _envelopes(EPOCH1)[0])   # not ignored
        eps = sorted(r[0] for r in store.conn.execute(
            "SELECT DISTINCT stream_epoch FROM stream_packets"))
        assert eps == [-1, 0], eps
        store.close()


def test_idempotency_keys_stable():
    assert idempotency_key("demo-orbit", "ascent", 101) == \
        "demo-orbit.ascent.t101"
    k1 = idempotency_key("lunar ice/1", "refuel", 7)
    k2 = idempotency_key("lunar-ice-1", "refuel", 7)
    assert k1 != k2 and k1 == idempotency_key("lunar ice/1", "refuel", 7)
    long_k = idempotency_key("m" * 100, "s", 5)
    assert len(long_k) <= 64 and long_k == idempotency_key("m" * 100, "s", 5)
    assert long_k != idempotency_key("m" * 100, "s", 6)
    # 64 hex is the documented (assumed) limit; keys are pure functions of
    # (mission_id, step_name, target_tick) -- no clocks, no randomness
    assert idempotency_key("a", "b", 1, max_len=32) == \
        idempotency_key("a", "b", 1, max_len=32)


def test_actions_post_dedup_and_safe_retry():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        api = SpaceRaceAPI(make_config(url, tmp))
        acts = [{"kind": "set_peering_policy", "max_auto_relay_fee": 500,
                 "max_auto_pad_fee": 25000}]
        st.fail_actions_n = 1                       # 503 then retry
        r1 = api.post_actions(acts, "smoke-idempotency-01")
        r2 = api.post_actions(acts, "smoke-idempotency-01")
        assert r1 == {"ok": True, "company_id": "co-test", "queued": 1,
                      "deduplicated": False}, r1
        assert r2["deduplicated"] is True and r2["queued"] == 0
        assert [p["idempotency_key"] for p in st.action_posts] == \
            ["smoke-idempotency-01"] * 3
        # local refusals: no key, too many launches, empty
        n = len(st.requests)
        for bad in (lambda: api.post_actions(acts, None),
                    lambda: api.post_actions([{"kind": "launch_transit"}] * 5,
                                             "k"),
                    lambda: api.post_actions([], "k")):
            try:
                bad()
            except PreflightError:
                continue
            raise AssertionError("not refused")
        assert len(st.requests) == n
        # unkeyed batches are never retried
        st.fail_actions_n = 1
        try:
            api.post_actions(acts, None, allow_unkeyed=True)
        except ApiError as exc:
            assert exc.status == 503
        else:
            raise AssertionError("expected 503")
        assert len(st.action_posts) == 4


def test_catalog_cache_and_public_endpoints():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        api = SpaceRaceAPI(make_config(url, tmp))
        assert api.catalog(offline=True) is None
        assert api.catalog()["earth_spaceports"][0]["id"] == "earth_kourou"
        assert os.path.exists(api.config.catalog_cache_path)
        n = len(st.requests)
        assert api.catalog() == CATALOG and len(st.requests) == n   # cached
        assert api.health()["status"] == "ok"
        assert api.event()["retention_window_ticks"] == 16
        paths = [r[1] for r in st.requests]
        assert paths.count("/v1/catalog") == 1


def test_legacy_writer_refuses_live_action_posts_by_default():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        api = SpaceRaceAPI(make_config(url, tmp, allow_legacy_writer=False))
        try:
            api.post_actions([{"kind": "set_peering_policy"}], "k1")
        except PreflightError as exc:
            assert "ActionGate" in str(exc)
        else:
            raise AssertionError("live POST not refused")
        assert st.action_posts == [] and st.company_requests("/v1/company/actions") == []
        assert Config.from_env().allow_legacy_writer is False


def test_metered_pulls_are_budgeted_refused_before_sending_never_retried():
    assert is_full_state_request("/v1/company/state")
    assert is_full_state_request("/v1/company/telemetry", {"compact": "0"})
    assert not is_full_state_request("/v1/company/telemetry")
    assert not is_full_state_request("/v1/company/whoami")
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        tick = [100]
        api = SpaceRaceAPI(make_config(url, tmp))
        api.tick_fn = lambda: tick[0]
        assert api.cold_snapshot("full")[1]["cash_usd"] == 4e6
        n = len(st.requests)
        # a polling loop is refused locally: no request, $0
        for refused in (lambda: api.cold_snapshot("full"),
                        lambda: api.request("GET", "/v1/company/state"),
                        lambda: api.request("GET", "/v1/company/telemetry",
                                            query={"compact": 0})):
            try:
                refused()
            except StateBudgetExceeded:
                continue
            raise AssertionError("full-state pull not refused")
        assert len(st.requests) == n
        # compact has its own allowance: 2 per 16 ticks, then refused
        api.cold_snapshot("compact")
        api.request("GET", "/v1/company/telemetry", query={"compact": 1})
        assert len(st.requests) == n + 2
        try:
            api.cold_snapshot("compact")
        except StateBudgetExceeded:
            pass
        else:
            raise AssertionError("3rd compact pull in 16 ticks not refused")
        assert len(st.requests) == n + 2
        # next window: allowance is back
        tick[0] = 132
        api.cold_snapshot("full")
        assert len(st.company_requests("/v1/company/state")) == 2
        # a 503 on a metered pull is not retried (it may be billed)
        tick[0] = 400
        st.state_status = 503
        try:
            api.cold_snapshot("full")
        except ApiError as exc:
            assert exc.status == 503
        else:
            raise AssertionError("expected 503")
        assert len(st.company_requests("/v1/company/state")) == 3


def test_budget_survives_restart_and_is_shared_between_clients():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        a = SpaceRaceAPI(make_config(url, tmp))
        a.tick_fn = lambda: 50
        a.cold_snapshot("full")
        # a "restarted" process and a second agent: fresh objects, same ledger
        for _ in range(3):
            b = SpaceRaceAPI(make_config(url, tmp))
            b.tick_fn = lambda: 55
            try:
                b.cold_snapshot("full")
            except StateBudgetExceeded:
                continue
            raise AssertionError("restart reset the budget")
        assert len(st.company_requests("/v1/company/state")) == 1


def test_metered_pull_fails_closed_without_tick_or_db():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        api = SpaceRaceAPI(make_config(url, tmp))        # no tick source yet
        for refused in (lambda: api.cold_snapshot("full"),
                        lambda: api.cold_snapshot("compact")):
            try:
                refused()
            except BudgetUnavailable:
                continue
            raise AssertionError("pull allowed with unknown tick")
        bad = SpaceRaceAPI(make_config(url, tmp, dsn_budget_db=os.path.join(
            tmp, "no", "such", "dir", "b.db")))
        bad.tick_fn = lambda: 10
        try:
            bad.cold_snapshot("full")
        except BudgetUnavailable:
            pass
        else:
            raise AssertionError("pull allowed with unreachable budget DB")
        assert st.company_requests("/v1/company/state") == [] and \
            st.company_requests("/v1/company/telemetry") == []


def test_whoami_tick_gives_first_pull_a_clock():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        api = SpaceRaceAPI(make_config(url, tmp))
        api._observe_tick({"tick": 77})        # what whoami()/health() do
        api.cold_snapshot("full")
        assert len(st.company_requests("/v1/company/state")) == 1


def test_cold_resync_survives_spent_state_budget():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        cfg = make_config(url, tmp, cold_resync="full",
                          dsn_policy=DsnPolicy(full_limit=0))
        ing = Ingestor(cfg, store=Store(cfg.db_path))
        ing.api.tick_fn = lambda: 10
        ing._cold_resync("epoch_reset")          # logs, does not raise
        assert st.company_requests("/v1/company/state") == []
        ing.store.close()


def _stand_api(tmp, url):
    api = SpaceRaceAPI(make_config(url, tmp))
    with open(api.config.catalog_cache_path, "w") as fh:
        json.dump(CATALOG, fh)
    return api


def test_test_stand_refuses_without_network():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        api = _stand_api(tmp, url)
        cases = [
            dict(script=LAMBDA_SCRIPT, launch_azimuth_deg=45.0),   # lint
            dict(script=SYNTAX_SCRIPT, launch_azimuth_deg=45.0),   # lint
            dict(script=GOOD_SCRIPT, launch_azimuth_deg=150.0),    # corridor
            dict(script=GOOD_SCRIPT, launch_azimuth_deg=19.99),    # corridor
            dict(script=GOOD_SCRIPT),                              # no az
            dict(script=GOOD_SCRIPT, launch_azimuth_deg=45.0,
                 spaceport_id="earth_nowhere"),                    # unknown
            dict(script=GOOD_SCRIPT, launch_azimuth_deg=45.0,
                 payload_mass_t=20000.0),                          # range
            dict(script=GOOD_SCRIPT, booster_script=LAMBDA_SCRIPT,
                 launch_azimuth_deg=45.0),                         # booster
        ]
        for kw in cases:
            try:
                api.test_stand_flight("bp_starter_lifter_mk1", "ascent", **kw)
            except PreflightError as exc:
                msg = str(exc)
                if "lambda" in str(kw.get("script")) + str(
                        kw.get("booster_script")) or "step(telem, mem)\n" in \
                        str(kw.get("script")):
                    assert "lint" in msg.lower(), msg
                continue
            raise AssertionError("not refused: %r" % (kw,))
        try:
            api.test_stand_flight("bp_starter_lifter_mk1", "warp_drive",
                                  script=GOOD_SCRIPT)
        except PreflightError:
            pass
        else:
            raise AssertionError("bad phase accepted")
        assert st.requests == [] and st.stand_posts == [], st.requests
        assert NETWORK_ATTEMPTS == []


def test_test_stand_sends_valid_request_once():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        api = _stand_api(tmp, url)
        res = api.test_stand_flight("bp_starter_lifter_mk1", "ascent",
                                    script=GOOD_SCRIPT,
                                    launch_azimuth_deg=38.6,
                                    payload_mass_t=2.0, dispersion_seed=7)
        assert res["ok"] is True
        body = st.stand_posts[0]
        assert body == {"blueprint_id": "bp_starter_lifter_mk1",
                        "phase": "ascent", "script": GOOD_SCRIPT,
                        "launch_azimuth_deg": 38.6, "payload_mass_t": 2.0,
                        "dispersion_seed": 7}
        # wrap-through-north corridor & explicit spaceport override
        assert azimuth_in_corridor(355.0, 340.0, 20.0)
        assert azimuth_in_corridor(10.0, 340.0, 20.0)
        assert not azimuth_in_corridor(90.0, 340.0, 20.0)
        api.test_stand_flight("bp_x", "ascent", script=GOOD_SCRIPT,
                              launch_azimuth_deg=180.0,
                              spaceport_id="earth_vandenberg")
        # metered stand is never retried on 503
        st.stand_status = 503
        try:
            api.test_stand_flight("bp_x", "ascent", script=GOOD_SCRIPT,
                                  launch_azimuth_deg=50.0)
        except ApiError as exc:
            assert exc.status == 503
        else:
            raise AssertionError("expected 503")
        assert len(st.stand_posts) == 3


def test_daemon_example_mission():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        cfg = make_config(url, tmp, source="daemon")
        store = Store(cfg.db_path)
        seq = [0]

        def put(tick, kind, data):
            seq[0] += 1
            store.persist_packet(0, {"seq": seq[0], "tick": tick,
                                     "kind": kind, "data": data})

        mission = ExampleOrbitMission(transfer_to="geo_ring", horizon_ticks=6,
                                      tof_hours_list=ak.frange(3, 9, 0.25))
        api = SpaceRaceAPI(cfg)
        d = Daemon(cfg, store=store, api=api, missions=[mission],
                   catalog=CATALOG)

        put(100, "telemetry_pulse", _telemetry(100, clearance="scrub"))
        assert d.tick_once() == []                       # weather hold
        put(101, "telemetry_pulse", _telemetry(101))
        assert d.tick_once() == ["demo-orbit.ascent.t102"]
        assert d.tick_once() == []                       # same tick: no-op
        post = st.action_posts[-1]
        assert post["idempotency_key"] == "demo-orbit.ascent.t102"
        (act,) = post["actions"]
        assert act["kind"] == "launch_transit"
        assert act["destination_node"] == "leo_return"
        az = act["launch_azimuth_deg"]
        assert 20.0 <= az <= 100.0
        assert abs(ak.inclination_from_azimuth(5.236, az) - 51.6) < 0.01
        assert abs(az - plan_ascent_azimuth(CATALOG, "earth_kourou",
                                            "leo_return")["az_deg"]) < 1e-3

        put(102, "telemetry_pulse", _telemetry(102))
        assert d.tick_once() == []                       # still queued
        put(102, "action_receipt", {"company_id": "co-test", "ok": True,
                                    "summary": "Launched asm_starter_lifter_1"
                                    " -> leo_return (azimuth %.1f deg)" % az,
                                    "created_id": "tr-1", "tick": 102})
        d.tick_once()
        row = store.get_dispatch("demo-orbit.ascent.t102")
        assert row["status"] == "confirmed" and row["receipt_ok"] == 1

        # in LEO: porkchop plan is persisted, dispatched one tick early
        sent, tick = [], 103
        while not sent and tick < 120:
            put(tick, "telemetry_pulse", _telemetry(tick, node="leo_return"))
            sent = d.tick_once()
            tick += 1
        plan = store.get_state("demo-orbit", "transfer_plan")
        assert sent == ["demo-orbit.transfer.t%d" % plan["depart_tick"]]
        assert tick - 1 == max(103, plan["depart_tick"] - 1), (tick, plan)
        tr = st.action_posts[-1]["actions"][0]
        assert tr["tof_hours"] == plan["tof_hours"] and 3 <= tr["tof_hours"] <= 9
        assert tr["destination_node"] == "geo_ring"
        assert "launch_azimuth_deg" not in tr

        # restart: a fresh daemon on the same DB re-derives the same keys and
        # posts nothing new; a raw re-POST is deduplicated by the server
        n_posts = len(st.action_posts)
        d2 = Daemon(cfg, store=store, api=api, missions=[ExampleOrbitMission(
            transfer_to="geo_ring", horizon_ticks=6,
            tof_hours_list=ak.frange(3, 9, 0.25))], catalog=CATALOG)
        assert d2.tick_once() == [] and len(st.action_posts) == n_posts
        r = api.post_actions(st.action_posts[-1]["actions"], sent[0])
        assert r["deduplicated"] is True
        store.close()


def test_daemon_retries_same_key_after_error():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        cfg = make_config(url, tmp, http_retry_delays_s=())
        store = Store(cfg.db_path)
        store.persist_packet(0, {"seq": 1, "tick": 50, "kind":
                                 "telemetry_pulse", "data": _telemetry(50)})

        class M:
            mission_id = "m1"

            def step(self, ctx):
                from ground_segment.daemon import Intent
                if not ctx.step_active("m1", "policy"):
                    yield Intent("m1", "policy", 60, [{
                        "kind": "set_peering_policy",
                        "max_auto_relay_fee": 1, "max_auto_pad_fee": 1}])

        st.fail_actions_n = 1
        d = Daemon(cfg, store=store, api=SpaceRaceAPI(cfg), missions=[M()],
                   catalog=CATALOG)
        assert d.tick_once() == []
        assert store.get_dispatch("m1.policy.t60")["status"] == "error"
        store.persist_packet(0, {"seq": 2, "tick": 51, "kind":
                                 "telemetry_pulse", "data": _telemetry(51)})
        assert d.tick_once() == ["m1.policy.t60"]
        assert [p["idempotency_key"] for p in st.action_posts] == \
            ["m1.policy.t60"] * 2
        store.close()


def test_daemon_dry_run_never_posts():
    with tempfile.TemporaryDirectory() as tmp, fake_server() as (st, url):
        cfg = make_config(url, tmp)
        store = Store(cfg.db_path)
        store.persist_packet(0, {"seq": 1, "tick": 5, "kind":
                                 "telemetry_pulse", "data": _telemetry(5)})
        d = Daemon(cfg, store=store, api=SpaceRaceAPI(cfg), dry_run=True,
                   missions=[ExampleOrbitMission()], catalog=CATALOG)
        assert d.tick_once() == ["demo-orbit.ascent.t6"]
        assert st.requests == []
        store.close()


def _all_tests():
    return [(n, f) for n, f in sorted(globals().items())
            if n.startswith("test_") and callable(f)]


if __name__ == "__main__":
    failed = 0
    for name, fn in _all_tests():
        try:
            fn()
            print("PASS", name)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print("FAIL", name, exc)
    assert NETWORK_ATTEMPTS == [], NETWORK_ATTEMPTS
    print("%d failed" % failed if failed else "all %d passed"
          % len(_all_tests()))
    sys.exit(1 if failed else 0)
