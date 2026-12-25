#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Real-board OLED mirror for the STC89C52RC dino game.

Data path (read-only mirror, board -> PC):
  SSD1306 update -> oled.c mirror tap -> mirror.c UART TX (115200 8N1)
   -> CH340 USB-serial -> this parser -> framebuffer cache -> localhost HTTP
   -> browser canvas.

The MCU streams framed GDDRAM block writes.  On start (and on every browser
page reload) this server sends one 'R' byte to ask the firmware to repaint and
resend the complete display, so joining late still gives a full picture.

The same serial stream also carries lightweight game events for optional
PC-hosted sound effects: A5 5A 03 code xor, where code 1 = score and code 2 =
death. The page synthesizes those sounds with Web Audio when it polls
/api/events. The final board also independently drives its physical buzzer.

PC -> MCU single-byte requests: 'R' (0x52) asks for a full repaint; 'K'
(0x4B) is a virtual K1 new-press edge; 'C' (0x43) is a virtual K2 crouch
pulse (~1 s auto-release in firmware); 'A' (0x41) is a virtual K4 tap
(toggles auto_mode like the physical K4); 'M' (0x4D) is a virtual MANUAL
command (forces auto_mode = 0).  All are written only by this process, the
sole owner of the configured serial port.

Endpoints:
  GET /               linked mirror page (dino_mirror.html in this directory)
  GET /api/frame      16-byte header + 1024-byte GDDRAM (page-major), binary
  GET /api/events     JSON game events; ?since=<seq> returns events after seq
                      (no ?since = current cursor only, no history replay)
  GET /api/status     JSON diagnostics
  GET /api/ports      JSON serial ports currently enumerated by Windows
  POST /api/connect   JSON {"port":"COM3"} (or {} to auto-detect) -> open board
  POST /api/disconnect                         -> close serial and stay HTTP-only
  POST /api/virtual-key/k1
                      one virtual K1 tap -> writes 'K' to the MCU UART
  POST /api/virtual-key/k2
                      one virtual K2 crouch pulse -> writes 'C' to the MCU UART
  POST /api/virtual-key/k4
                      one virtual K4 tap -> writes 'A' to the MCU UART
  POST /api/virtual-key/manual
                      force manual mode (auto_mode=0) -> writes 'M' to the MCU UART

Run with Python 3.12 (or newer) and pyserial installed:
  python -B mirror_server.py --port COM3
Or let the page own the connection:
  python -B mirror_server.py --no-auto-connect
"""
import argparse
import json
import struct
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import serial
from serial.tools import list_ports

BAUD = 115200
SYNC = b"\xA5\x5A"
CMD_BLOCK = 0x01
CMD_DISPLAY = 0x02
CMD_EVENT = 0x03
EVENT_NAMES = {0x01: "score", 0x02: "death"}
EVENT_BUFFER = 128              # burst cushion; the page polls every ~30 ms
REQ_FULL = b"R"
REQ_K1 = b"K"
REQ_K2 = b"C"
REQ_K4 = b"A"
REQ_MANUAL = b"M"
FB_SIZE = 1024
FRAME_MAGIC = b"DINO"
FRAME_HEADER = struct.Struct("<4sBBHII")  # magic, display, proto, reserved, version, blocks
PROTO_VERSION = 1


def pick_port(explicit=None):
    if explicit:
        return explicit
    ports = list(list_ports.comports())
    found = [p for p in ports if "CH340" in (p.description or "").upper()]
    if len(found) == 1:
        return found[0].device
    names = [p.device for p in ports]
    if len(names) == 1:
        return names[0]
    raise SystemExit("CH340 port not uniquely identified: %s; pass --port" % names)


def serial_port_records():
    """Available OS serial ports for the manual 'connect board' selector."""
    records = []
    for p in sorted(list(list_ports.comports()), key=lambda x: x.device):
        records.append({
            "device": p.device,
            "description": p.description or "",
            "name": p.name or "",
            "hwid": p.hwid or "",
        })
    return records


class FrameState:
    """Thread-safe shadow of the real SSD1306 GDDRAM."""

    def __init__(self):
        self.lock = threading.Lock()
        self.fb = bytearray(FB_SIZE)  # [page * 128 + column], bit0 = top row
        self.display = 0
        self.version = 0
        self.blocks = 0
        self.bad = 0
        self.bytes_rx = 0
        self.last_rx = 0.0
        self.started = time.monotonic()
        self.dirty_since_full_query = False
        self.events = deque(maxlen=EVENT_BUFFER)
        self.event_seq = 0
        self.event_total = 0
        self.event_counts = {"score": 0, "death": 0}
        self.last_event_at = 0.0
        self.last_event_name = None

    def add_bytes(self, n):
        with self.lock:
            self.bytes_rx += n
            self.last_rx = time.monotonic()

    def apply_block(self, page, col, data):
        base = page * 128 + col
        with self.lock:
            self.fb[base:base + len(data)] = data
            self.blocks += 1
            self.version += 1
            self.last_rx = time.monotonic()

    def apply_display(self, on):
        with self.lock:
            self.display = 1 if on else 0
            self.version += 1
            self.last_rx = time.monotonic()

    def begin_session(self):
        """A serial port was just opened and a full repaint requested.

        The board may already be running, so its original display-ON frame
        happened before we attached.  Clear the stale shadow, mark the OLED
        active and advance the version so a page connected in manual mode
        repaints as soon as the requested blocks arrive.
        """
        with self.lock:
            self.fb[:] = bytes(FB_SIZE)
            self.display = 1
            self.version += 1

    def apply_event(self, code):
        name = EVENT_NAMES[code]
        now = time.monotonic()
        with self.lock:
            self.event_seq += 1
            self.event_total += 1
            self.event_counts[name] += 1
            self.last_event_at = now
            self.last_event_name = name
            self.last_rx = now
            self.events.append({
                "seq": self.event_seq,
                "code": code,
                "type": name,
                "t_ms": int((now - self.started) * 1000.0),
            })

    def events_since(self, since):
        """Return events newer than a cursor, or only the cursor if since is None.

        Events are notification edges, not state: a freshly opened page asks
        without a cursor and never replays old sounds.  The small ring lets a
        briefly busy page catch up; a gap is reported rather than invented.
        """
        with self.lock:
            latest = self.event_seq
            now_ms = int((time.monotonic() - self.started) * 1000.0)
            if since is None:
                return {"seq": latest, "events": [], "dropped": 0, "reset": False, "now_ms": now_ms}
            if since > latest:
                # Server restarted (or a stale tab): rebase without replay.
                return {"seq": latest, "events": [], "dropped": 0, "reset": True, "now_ms": now_ms}
            pending = [dict(ev) for ev in self.events if ev["seq"] > since]
            first = self.events[0]["seq"] if self.events else latest + 1
            dropped = max(0, min(latest, first - 1) - since)
            return {"seq": latest, "events": pending, "dropped": dropped, "reset": False, "now_ms": now_ms}

    def note_bad(self):
        with self.lock:
            self.bad += 1

    def snapshot(self):
        with self.lock:
            header = FRAME_HEADER.pack(
                FRAME_MAGIC, self.display, PROTO_VERSION, 0,
                self.version & 0xFFFFFFFF, self.blocks & 0xFFFFFFFF,
            )
            return header + bytes(self.fb)

    def status(self):
        now = time.monotonic()
        with self.lock:
            last_event_at = self.last_event_at
            return {
                "display_on": bool(self.display),
                "version": self.version,
                "blocks": self.blocks,
                "bad_packets": self.bad,
                "bytes_rx": self.bytes_rx,
                "last_rx_age_ms": None if not self.last_rx else round((now - self.last_rx) * 1000.0, 1),
                "event_seq": self.event_seq,
                "events_total": self.event_total,
                "event_counts": dict(self.event_counts),
                "last_event": self.last_event_name,
                "last_event_age_ms": (None if not last_event_at
                                      else round((now - last_event_at) * 1000.0, 1)),
            }

    def counters(self):
        with self.lock:
            return self.blocks, self.bad, self.display, self.version


class StreamParser:
    """Incremental parser for [A5 5A cmd ... xor] packets from mirror.c."""

    def __init__(self, state):
        self.state = state
        self.buf = bytearray()

    def feed(self, data):
        self.state.add_bytes(len(data))
        self.buf.extend(data)
        buf = self.buf
        while True:
            start = buf.find(SYNC)
            if start < 0:
                # Keep a trailing 0xA5: its 0x5A may be in the next chunk.
                if buf and buf[-1] == 0xA5:
                    del buf[:-1]
                else:
                    buf.clear()
                return
            if start:
                del buf[:start]
            if len(buf) < 3:
                return
            cmd = buf[2]
            if cmd == CMD_BLOCK:
                if len(buf) < 6:
                    return
                page, col, length = buf[3], buf[4], buf[5]
                if page > 7 or col > 127 or length == 0 or col + length > 128:
                    self.state.note_bad()
                    del buf[0]
                    continue
                total = 6 + length + 1
                if len(buf) < total:
                    return
                payload = bytes(buf[6:6 + length])
                checksum = buf[6 + length]
                calc = cmd ^ page ^ col ^ length
                for value in payload:
                    calc ^= value
                if calc != checksum:
                    self.state.note_bad()
                    del buf[0]
                    continue
                # apply only after releasing the view into self.buf
                del buf[:total]
                self.state.apply_block(page, col, payload)
            elif cmd == CMD_DISPLAY:
                if len(buf) < 5:
                    return
                on, checksum = buf[3], buf[4]
                if on > 1 or (cmd ^ on) != checksum:
                    self.state.note_bad()
                    del buf[0]
                    continue
                del buf[:5]
                self.state.apply_display(on)
            elif cmd == CMD_EVENT:
                if len(buf) < 5:
                    return
                code, checksum = buf[3], buf[4]
                if code not in EVENT_NAMES or (cmd ^ code) != checksum:
                    self.state.note_bad()
                    del buf[0]
                    continue
                del buf[:5]
                self.state.apply_event(code)
            else:
                self.state.note_bad()
                del buf[0]


class SerialReader(threading.Thread):
    """Sole serial-port owner, with explicit connect/disconnect/reconnect.

    The HTTP thread only asks for a new generation (a port name or None); this
    one worker serially closes any previous handle before opening the next,
    so two threads can never own COM3 at once.  Virtual-key counters and the
    original polling reader are kept per server lifetime.
    """

    def __init__(self, port_name, state):
        super().__init__(name="oled-serial-reader", daemon=True)
        self.state = state
        self.stop_event = threading.Event()
        self.ser = None
        self.error = None
        self.connected = False
        self.write_lock = threading.RLock()
        self._cond = threading.Condition()
        self._generation = 0
        self._active_generation = None
        self._failed_generation = None
        self._desired_port = port_name
        self.port_name = port_name or ""
        self.virtual_k1_requests = 0
        self.virtual_k1_sent = 0
        self.virtual_k1_failed = 0
        self.virtual_k2_requests = 0
        self.virtual_k2_sent = 0
        self.virtual_k2_failed = 0
        self.virtual_k4_requests = 0
        self.virtual_k4_sent = 0
        self.virtual_k4_failed = 0
        self.virtual_manual_requests = 0
        self.virtual_manual_sent = 0
        self.virtual_manual_failed = 0

    def request_connect(self, port_name):
        """Queue a fresh open attempt; returns its generation token."""
        with self._cond:
            self._generation += 1
            gen = self._generation
            self._desired_port = port_name
            self.port_name = port_name
            self.error = None
            self.connected = False
            self._active_generation = None
            self._failed_generation = None
            self._cond.notify_all()
            return gen

    def request_disconnect(self):
        """Queue closing the current port and stay idle until next request."""
        with self._cond:
            self._generation += 1
            self._desired_port = None
            self.port_name = ""
            self.error = None
            self.connected = False
            self._active_generation = None
            self._failed_generation = None
            self._cond.notify_all()

    def is_connecting(self):
        with self._cond:
            return (self._desired_port is not None
                    and self._active_generation != self._generation
                    and self._failed_generation != self._generation)

    def wait_connect(self, generation, timeout=3.0):
        """Wait for this connect request to succeed or fail."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                if self.connected and self._active_generation == generation:
                    return True
                if self._failed_generation == generation or self.stop_event.is_set():
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(min(remaining, 0.05))

    def run(self):
        parser = StreamParser(self.state)
        while not self.stop_event.is_set():
            with self._cond:
                while not self.stop_event.is_set() and self._desired_port is None:
                    self.connected = False
                    self._cond.wait(timeout=0.5)
                if self.stop_event.is_set():
                    break
                port = self._desired_port
                gen = self._generation
            try:
                ser = serial.Serial(
                    port=port, baudrate=BAUD, bytesize=serial.EIGHTBITS,
                    parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE,
                    timeout=0.05, write_timeout=0.3, xonxoff=False, rtscts=False, dsrdtr=False,
                )
            except Exception as exc:
                with self._cond:
                    if self._generation == gen:
                        self.connected = False
                        self.error = str(exc)
                        self._failed_generation = gen
                        self._active_generation = None
                        self._desired_port = None
                        self._cond.notify_all()
                print("[ERROR] open %s failed: %s" % (port, exc), flush=True)
                continue
            with self.write_lock:
                self.ser = ser
            with self._cond:
                superseded = (self.stop_event.is_set() or self._generation != gen
                              or self._desired_port != port)
                if not superseded:
                    self.connected = True
                    self.error = None
                    self._active_generation = gen
                    self._failed_generation = None
                    self._cond.notify_all()
            if superseded:
                with self.write_lock:
                    if self.ser is ser:
                        self.ser = None
                    try:
                        ser.close()
                    except Exception:
                        pass
                continue
            try:
                ser.dtr = False
                ser.rts = False
                ser.reset_input_buffer()
                # Joining late / manual connect: ask the firmware for a full repaint.
                with self.write_lock:
                    ser.write(REQ_FULL)
                    ser.flush()
                self.state.begin_session()
                print("[SERIAL] %s open, %d 8N1, snapshot request sent" % (port, BAUD), flush=True)
                last_report = time.monotonic()
                last_blocks = -1
                last_display = None
                while not self.stop_event.is_set():
                    with self._cond:
                        if self._generation != gen or self._desired_port != port:
                            break
                    waiting = ser.in_waiting
                    chunk = ser.read(waiting if waiting else 1)
                    if chunk:
                        parser.feed(chunk)
                    now = time.monotonic()
                    if now - last_report >= 2.0:
                        blocks, bad, display, version = self.state.counters()
                        if blocks != last_blocks or display != last_display:
                            print("[RX] blocks=%d version=%d display=%s bad=%d bytes=%d"
                                  % (blocks, version, "ON" if display else "OFF", bad,
                                     self.state.status()["bytes_rx"]), flush=True)
                        last_report = now
                        last_blocks = blocks
                        last_display = display
            except Exception as exc:  # serial read/write failure: stay available to retry
                with self._cond:
                    if self._generation == gen:
                        self.error = str(exc)
                print("[ERROR] serial reader stopped: %s" % exc, flush=True)
            finally:
                with self.write_lock:
                    if self.ser is ser:
                        self.ser = None
                    try:
                        ser.close()
                    except Exception:
                        pass
                with self._cond:
                    if self._active_generation == gen:
                        self.connected = False
                        self._active_generation = None
                    if self._generation == gen and self._desired_port == port:
                        self._desired_port = None
                        if self.error is None and not self.stop_event.is_set():
                            self.error = "串口读取已停止"
                        self._failed_generation = gen
                    self._cond.notify_all()

    def _write_command(self, payload):
        with self.write_lock:
            ser = self.ser
            if ser is not None and self.connected:
                try:
                    ser.write(payload)
                    ser.flush()
                    return True
                except Exception as exc:
                    self.error = str(exc)
            return False

    def request_full(self):
        return self._write_command(REQ_FULL)

    def send_virtual_k1(self):
        """Send exactly one 'K' byte; never retried here (one tap per call)."""
        with self.write_lock:
            self.virtual_k1_requests += 1
            ok = self._write_command(REQ_K1)
            if ok:
                self.virtual_k1_sent += 1
            else:
                self.virtual_k1_failed += 1
            return ok

    def send_virtual_k2(self):
        """Send exactly one 'C' byte; firmware owns the ~1 s hold/auto-release."""
        with self.write_lock:
            self.virtual_k2_requests += 1
            ok = self._write_command(REQ_K2)
            if ok:
                self.virtual_k2_sent += 1
            else:
                self.virtual_k2_failed += 1
            return ok

    def send_virtual_k4(self):
        """Send exactly one 'A' byte; firmware toggles auto_mode like physical K4."""
        with self.write_lock:
            self.virtual_k4_requests += 1
            ok = self._write_command(REQ_K4)
            if ok:
                self.virtual_k4_sent += 1
            else:
                self.virtual_k4_failed += 1
            return ok

    def send_virtual_manual(self):
        """Send exactly one 'M' byte; firmware forces auto_mode=0 (not a toggle)."""
        with self.write_lock:
            self.virtual_manual_requests += 1
            ok = self._write_command(REQ_MANUAL)
            if ok:
                self.virtual_manual_sent += 1
            else:
                self.virtual_manual_failed += 1
            return ok

    def stop(self):
        with self._cond:
            self.stop_event.set()
            self._desired_port = None
            self._generation += 1
            self._cond.notify_all()
        self.join(timeout=2.5)


class MirrorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(state, reader, page_bytes):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, status, content_type, body):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            split = urlsplit(self.path)
            route = split.path
            if route in ("/", "/index.html", "/51_oled.html"):
                self._send(200, "text/html; charset=utf-8", page_bytes)
            elif route == "/api/frame":
                self._send(200, "application/octet-stream", state.snapshot())
            elif route == "/api/events":
                raw = parse_qs(split.query).get("since", [None])[0]
                if raw is None:
                    payload = state.events_since(None)
                elif raw.isascii() and raw.isdigit() and int(raw) <= 0xFFFFFFFF:
                    payload = state.events_since(int(raw))
                else:
                    self._send(400, "application/json; charset=utf-8",
                               b'{"error":"since must be a non-negative integer"}')
                    return
                self._send(200, "application/json; charset=utf-8",
                           json.dumps(payload, ensure_ascii=False,
                                      separators=(",", ":")).encode("utf-8"))
            elif route == "/api/status":
                status = state.status()
                status.update({"connected": bool(reader.connected),
                               "port": reader.port_name or None,
                               "connecting": bool(reader.is_connecting()),
                               "baud": BAUD, "error": reader.error,
                               "virtual_k1_requests": getattr(reader, "virtual_k1_requests", 0),
                               "virtual_k1_sent": getattr(reader, "virtual_k1_sent", 0),
                               "virtual_k1_failed": getattr(reader, "virtual_k1_failed", 0),
                               "virtual_k2_requests": getattr(reader, "virtual_k2_requests", 0),
                               "virtual_k2_sent": getattr(reader, "virtual_k2_sent", 0),
                               "virtual_k2_failed": getattr(reader, "virtual_k2_failed", 0),
                               "virtual_k4_requests": getattr(reader, "virtual_k4_requests", 0),
                               "virtual_k4_sent": getattr(reader, "virtual_k4_sent", 0),
                               "virtual_k4_failed": getattr(reader, "virtual_k4_failed", 0),
                               "virtual_manual_requests": getattr(reader, "virtual_manual_requests", 0),
                               "virtual_manual_sent": getattr(reader, "virtual_manual_sent", 0),
                               "virtual_manual_failed": getattr(reader, "virtual_manual_failed", 0)})
                self._send(200, "application/json; charset=utf-8",
                           json.dumps(status, ensure_ascii=False).encode("utf-8"))
            elif route == "/api/ports":
                payload = {"ports": serial_port_records(),
                           "connected": bool(reader.connected),
                           "port": reader.port_name or None,
                           "connecting": bool(reader.is_connecting())}
                self._send(200, "application/json; charset=utf-8",
                           json.dumps(payload, ensure_ascii=False,
                                      separators=(",", ":")).encode("utf-8"))
            elif route == "/api/request-full":
                ok = reader.request_full()
                self._send(200, "application/json", json.dumps({"requested": ok}).encode("ascii"))
            elif route == "/favicon.ico":
                self._send(204, "image/x-icon", b"")
            else:
                self._send(404, "text/plain; charset=utf-8", b"not found")

        def do_POST(self):
            route = urlsplit(self.path).path
            # The voice bridge sends an empty POST body; the connect buttons send JSON.
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            raw_body = b""
            if 0 < length <= 4096:
                raw_body = self.rfile.read(length)
            if route in ("/api/virtual-key/k1", "/api/virtual-key/k2", "/api/virtual-key/k4", "/api/virtual-key/manual"):
                if route.endswith("/k2"):
                    ok = bool(reader.send_virtual_k2())
                    command = "K2_PULSE"
                elif route.endswith("/k4"):
                    ok = bool(reader.send_virtual_k4())
                    command = "K4_TOGGLE"
                elif route.endswith("/manual"):
                    ok = bool(reader.send_virtual_manual())
                    command = "AUTO_OFF"
                else:
                    ok = bool(reader.send_virtual_k1())
                    command = "K1_TAP"
                payload = {"sent": ok, "command": command, "bytes": 1}
                self._send(200 if ok else 503, "application/json; charset=utf-8",
                           json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            elif route == "/api/connect":
                requested = None
                if raw_body.strip():
                    try:
                        body = json.loads(raw_body.decode("utf-8"))
                        if not isinstance(body, dict):
                            raise ValueError("JSON object required")
                        raw_port = body.get("port")
                        if raw_port not in (None, ""):
                            if not isinstance(raw_port, str):
                                raise ValueError("port must be a string")
                            raw_port = raw_port.strip()
                            if (not raw_port or len(raw_port) > 64
                                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_port)):
                                raise ValueError("invalid port name")
                            requested = raw_port
                    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
                        payload = {"connected": False, "error": "请求格式错误: %s" % exc}
                        self._send(400, "application/json; charset=utf-8",
                                   json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                        return
                if requested is None:
                    try:
                        requested = pick_port()
                    except SystemExit as exc:
                        payload = {"connected": False, "error": str(exc)}
                        self._send(400, "application/json; charset=utf-8",
                                   json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                        return
                gen = reader.request_connect(requested)
                if reader.wait_connect(gen, 3.0):
                    payload = {"connected": True, "port": reader.port_name, "baud": BAUD}
                    self._send(200, "application/json; charset=utf-8",
                               json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                else:
                    error = reader.error or "连接超时，请检查串口是否被占用/开发板供电"
                    if reader.is_connecting():
                        reader.request_disconnect()
                    payload = {"connected": False, "port": requested, "error": error}
                    self._send(503, "application/json; charset=utf-8",
                               json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            elif route == "/api/disconnect":
                reader.request_disconnect()
                payload = {"connected": False, "requested": True}
                self._send(200, "application/json; charset=utf-8",
                           json.dumps(payload).encode("ascii"))
            else:
                self._send(404, "application/json; charset=utf-8",
                           b'{"error":"not found"}')

        def log_message(self, fmt, *args):
            # Polling /api/frame every 25 ms would flood the visible terminal.
            pass

    return Handler


def main():
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="STC89C52 dino OLED -> Edge real-time mirror server")
    ap.add_argument("--port", help="serial port, e.g. COM3 (default: auto-detect CH340)")
    ap.add_argument("--no-auto-connect", action="store_true",
                    help="start HTTP only; click '连接开发板' on the page to open the serial port")
    ap.add_argument("--http-port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--page", default=str(here / "dino_mirror.html"))
    args = ap.parse_args()
    page_path = Path(args.page)
    if not page_path.is_file():
        raise SystemExit("mirror page missing: %s" % page_path)
    page_bytes = page_path.read_bytes()
    port_name = None
    if not args.no_auto_connect:
        try:
            port_name = pick_port(args.port)
        except SystemExit as exc:
            if args.port:
                # Explicit port may be temporarily absent/busy; keep HTTP up for manual retry.
                port_name = args.port
            else:
                print("[WARN] %s; HTTP continues, connect from the page" % exc, flush=True)
    state = FrameState()
    reader = SerialReader(port_name, state)
    try:
        server = MirrorHTTPServer((args.host, args.http_port), make_handler(state, reader, page_bytes))
    except OSError as exc:
        raise SystemExit("HTTP bind %s:%d failed: %s" % (args.host, args.http_port, exc))
    url = "http://%s:%d/" % (args.host, args.http_port)
    reader.start()
    print("[HTTP] OLED mirror ready: %s  (Ctrl+C to stop)" % url, flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\n[STOP] Ctrl+C received", flush=True)
    finally:
        reader.stop()
        server.server_close()
        print("[EXIT] serial closed, HTTP server stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
