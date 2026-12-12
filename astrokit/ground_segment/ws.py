"""Minimal RFC 6455 WebSocket client over socket/ssl (standard library only).

Supports: ws:// and wss:// (TLS with SNI and certificate verification),
the opening handshake with Sec-WebSocket-Accept verification, client-side
masking of every frame (RFC 6455 5.3), 7/16/64-bit payload lengths,
fragmented messages (continuation frames, with control frames interleaved),
automatic Pong replies to Ping, client Pings, and the closing handshake.
No extensions (permessage-deflate is not offered) and no subprotocols.

    ws = connect("wss://host/ws/company/stream?ticket=wst-...&after_seq=0")
    while True:
        msg = ws.recv(timeout=20)     # str (text), bytes (binary) or None
        ...
    ws.close()

recv() raises ConnectionClosed when the peer closes or the socket drops.
A recv() timeout never loses partial frame data: bytes are buffered and the
next call continues where the previous one stopped.
"""
import base64
import hashlib
import os
import socket
import ssl
import struct
import time
import urllib.parse

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT, OP_TEXT, OP_BINARY = 0x0, 0x1, 0x2
OP_CLOSE, OP_PING, OP_PONG = 0x8, 0x9, 0xA
DATA_OPS = (OP_CONT, OP_TEXT, OP_BINARY)
CONTROL_OPS = (OP_CLOSE, OP_PING, OP_PONG)


class WebSocketError(Exception):
    pass


class HandshakeError(WebSocketError):
    def __init__(self, status, reason, body=b""):
        super().__init__("WebSocket handshake failed: HTTP %s %s %r"
                         % (status, reason, body[:200]))
        self.status = status
        self.body = body


class ProtocolError(WebSocketError):
    pass


class ConnectionClosed(WebSocketError):
    def __init__(self, code=None, reason=""):
        super().__init__("WebSocket closed (code=%s reason=%r)"
                         % (code, reason))
        self.code = code
        self.reason = reason


def accept_key(key):
    """Sec-WebSocket-Accept for a Sec-WebSocket-Key (RFC 6455 4.2.2)."""
    return base64.b64encode(
        hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")


def _mask(payload, key):
    if not payload:
        return b""
    n = len(payload)
    # XOR via big ints: fast and stdlib-only
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, "big")
            ^ int.from_bytes(k, "big")).to_bytes(n, "big")


def encode_frame(opcode, payload=b"", fin=True, mask=True, mask_key=None):
    """Serialize one frame. Clients MUST mask (mask=True); servers must not."""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    b0 = (0x80 if fin else 0) | (opcode & 0x0F)
    n = len(payload)
    mbit = 0x80 if mask else 0
    if n < 126:
        head = struct.pack("!BB", b0, mbit | n)
    elif n < 65536:
        head = struct.pack("!BBH", b0, mbit | 126, n)
    else:
        head = struct.pack("!BBQ", b0, mbit | 127, n)
    if mask:
        mk = mask_key if mask_key is not None else os.urandom(4)
        return head + mk + _mask(payload, mk)
    return head + payload


def parse_frame(buf, max_payload=None):
    """Parse one frame from the front of `buf` (bytes/bytearray).

    Returns ((fin, opcode, payload, masked), consumed) or None when `buf`
    does not yet hold a complete frame. Masked payloads are unmasked."""
    if len(buf) < 2:
        return None
    b0, b1 = buf[0], buf[1]
    fin = bool(b0 & 0x80)
    if b0 & 0x70:
        raise ProtocolError("RSV bits set without a negotiated extension")
    opcode = b0 & 0x0F
    if opcode not in DATA_OPS + CONTROL_OPS:
        raise ProtocolError("unknown opcode 0x%x" % opcode)
    masked = bool(b1 & 0x80)
    n = b1 & 0x7F
    pos = 2
    if n == 126:
        if len(buf) < 4:
            return None
        n = struct.unpack_from("!H", buf, 2)[0]
        pos = 4
    elif n == 127:
        if len(buf) < 10:
            return None
        n = struct.unpack_from("!Q", buf, 2)[0]
        if n >> 63:
            raise ProtocolError("64-bit length has MSB set")
        pos = 10
    if opcode in CONTROL_OPS and (n > 125 or not fin):
        raise ProtocolError("control frame too long or fragmented")
    if max_payload is not None and n > max_payload:
        raise ProtocolError("frame payload %d exceeds limit %d"
                            % (n, max_payload))
    mk = b""
    if masked:
        if len(buf) < pos + 4:
            return None
        mk = bytes(buf[pos:pos + 4])
        pos += 4
    if len(buf) < pos + n:
        return None
    payload = bytes(buf[pos:pos + n])
    if masked:
        payload = _mask(payload, mk)
    return (fin, opcode, payload, masked), pos + n


def close_payload(code=1000, reason=""):
    if code is None:
        return b""
    return struct.pack("!H", code) + reason.encode("utf-8")[:123]


def parse_close_payload(payload):
    if len(payload) >= 2:
        code = struct.unpack("!H", payload[:2])[0]
        return code, payload[2:].decode("utf-8", "replace")
    return None, ""


class WebSocket:
    """A connected client WebSocket. Use connect() to create one."""

    def __init__(self, sock, leftover=b"", max_message_bytes=64 << 20):
        self.sock = sock
        self._buf = bytearray(leftover)
        self._frag_op = None
        self._frag_parts = []
        self._frag_len = 0
        self.max_message_bytes = max_message_bytes
        self.closed = False
        self.close_sent = False
        self.close_code = None
        self.close_reason = ""
        self.last_rx = time.monotonic()
        self.last_pong = None
        self.pings_answered = 0

    # ----------------------------------------------------------- sending
    def _send_raw(self, data):
        if self.closed:
            raise ConnectionClosed(self.close_code, self.close_reason)
        try:
            self.sock.sendall(data)
        except OSError as exc:
            self._teardown()
            raise ConnectionClosed(None, "send failed: %s" % exc) from exc

    def send(self, data):
        op = OP_TEXT if isinstance(data, str) else OP_BINARY
        self._send_raw(encode_frame(op, data, mask=True))

    def send_fragmented(self, data, chunk):
        """Send one message split into frames of `chunk` bytes."""
        op = OP_TEXT if isinstance(data, str) else OP_BINARY
        raw = data.encode("utf-8") if isinstance(data, str) else data
        parts = [raw[i:i + chunk] for i in range(0, len(raw), chunk)] or [b""]
        for i, p in enumerate(parts):
            self._send_raw(encode_frame(op if i == 0 else OP_CONT, p,
                                        fin=(i == len(parts) - 1)))

    def ping(self, payload=b""):
        self._send_raw(encode_frame(OP_PING, payload))

    def close(self, code=1000, reason="", wait_s=2.0):
        """Closing handshake: send Close, wait briefly for the peer's Close,
        then close the TCP connection."""
        if self.closed:
            return
        try:
            if not self.close_sent:
                self.close_sent = True
                self.sock.sendall(encode_frame(OP_CLOSE,
                                               close_payload(code, reason)))
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                try:
                    self.recv(timeout=max(0.01, deadline - time.monotonic()))
                except ConnectionClosed:
                    break
        except OSError:
            pass
        finally:
            self._teardown()

    def _teardown(self):
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    # --------------------------------------------------------- receiving
    def _next_frame(self, deadline):
        while True:
            got = parse_frame(self._buf, self.max_message_bytes)
            if got is not None:
                frame, used = got
                del self._buf[:used]
                return frame
            if deadline is None:
                self.sock.settimeout(None)
            else:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise socket.timeout("recv timed out")
                self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(65536)
            except (socket.timeout, TimeoutError):
                raise socket.timeout("recv timed out")
            except OSError as exc:
                self._teardown()
                raise ConnectionClosed(None, "recv failed: %s" % exc) from exc
            if not chunk:
                self._teardown()
                raise ConnectionClosed(self.close_code or 1006,
                                       "connection dropped")
            self.last_rx = time.monotonic()
            self._buf += chunk

    def recv(self, timeout=None):
        """Next complete data message: str for text, bytes for binary.
        Returns None if `timeout` (seconds) expires first. Control frames
        are handled inline (Ping -> Pong, Close -> echo + ConnectionClosed)."""
        if self.closed:
            raise ConnectionClosed(self.close_code, self.close_reason)
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                fin, op, payload, masked = self._next_frame(deadline)
            except socket.timeout:
                return None
            except ProtocolError:
                self._fail(1002)
                raise
            if masked:
                self._fail(1002)
                raise ProtocolError("server frames must not be masked")
            if op == OP_PING:
                self._send_raw(encode_frame(OP_PONG, payload))
                self.pings_answered += 1
                continue
            if op == OP_PONG:
                self.last_pong = time.monotonic()
                continue
            if op == OP_CLOSE:
                code, reason = parse_close_payload(payload)
                self.close_code, self.close_reason = code, reason
                if not self.close_sent:
                    self.close_sent = True
                    try:
                        self.sock.sendall(encode_frame(OP_CLOSE, payload[:2]))
                    except OSError:
                        pass
                self._teardown()
                raise ConnectionClosed(code, reason)
            # data frames
            if op in (OP_TEXT, OP_BINARY):
                if self._frag_op is not None:
                    self._fail(1002)
                    raise ProtocolError("new message inside fragmented one")
                if fin:
                    return self._finish(op, payload)
                self._frag_op = op
                self._frag_parts = [payload]
                self._frag_len = len(payload)
                continue
            # continuation
            if self._frag_op is None:
                self._fail(1002)
                raise ProtocolError("continuation frame without a start")
            self._frag_parts.append(payload)
            self._frag_len += len(payload)
            if self._frag_len > self.max_message_bytes:
                self._fail(1009)
                raise ProtocolError("message too big")
            if fin:
                op0, data = self._frag_op, b"".join(self._frag_parts)
                self._frag_op, self._frag_parts, self._frag_len = None, [], 0
                return self._finish(op0, data)

    def _finish(self, op, data):
        if op == OP_TEXT:
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError:
                self._fail(1007)
                raise ProtocolError("invalid UTF-8 in text message")
        return data

    def _fail(self, code):
        try:
            if not self.close_sent:
                self.close_sent = True
                self.sock.sendall(encode_frame(OP_CLOSE, close_payload(code)))
        except OSError:
            pass
        self._teardown()


def _read_http_head(sock, deadline, limit=65536):
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        left = deadline - time.monotonic()
        if left <= 0:
            raise WebSocketError("handshake timed out")
        sock.settimeout(left)
        chunk = sock.recv(4096)
        if not chunk:
            raise WebSocketError("connection closed during handshake")
        buf += chunk
        if len(buf) > limit:
            raise WebSocketError("handshake response too large")
    head, _, rest = bytes(buf).partition(b"\r\n\r\n")
    return head, rest


def connect(url, headers=None, timeout=15.0, ssl_context=None,
            max_message_bytes=64 << 20):
    """Open a client WebSocket to ws:// or wss:// `url`."""
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("ws", "wss"):
        raise ValueError("WebSocket URL must be ws:// or wss://, got %r" % url)
    host = u.hostname
    port = u.port or (443 if u.scheme == "wss" else 80)
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    deadline = time.monotonic() + timeout
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if u.scheme == "wss":
            ctx = ssl_context or ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        default_port = (u.scheme == "wss" and port == 443) or \
            (u.scheme == "ws" and port == 80)
        host_hdr = host if default_port else "%s:%d" % (host, port)
        if ":" in host and not host.startswith("["):
            host_hdr = "[%s]" % host if default_port else "[%s]:%d" % (host,
                                                                         port)
        lines = ["GET %s HTTP/1.1" % path, "Host: " + host_hdr,
                 "Upgrade: websocket", "Connection: Upgrade",
                 "Sec-WebSocket-Key: " + key, "Sec-WebSocket-Version: 13",
                 "User-Agent: ground-segment/1.0"]
        for k, v in (headers or {}).items():
            lines.append("%s: %s" % (k, v))
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        head, rest = _read_http_head(sock, deadline)
        status_line, *hdr_lines = head.decode("latin-1").split("\r\n")
        parts = status_line.split(" ", 2)
        status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        hdrs = {}
        for ln in hdr_lines:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        if status != 101:
            body = rest
            try:
                sock.settimeout(0.5)
                body += sock.recv(4096)
            except OSError:
                pass
            raise HandshakeError(status, parts[2] if len(parts) > 2 else "",
                                 body)
        if hdrs.get("upgrade", "").lower() != "websocket" or \
                "upgrade" not in hdrs.get("connection", "").lower():
            raise HandshakeError(status, "missing Upgrade/Connection headers")
        if hdrs.get("sec-websocket-accept") != accept_key(key):
            raise HandshakeError(status, "bad Sec-WebSocket-Accept")
        if hdrs.get("sec-websocket-extensions"):
            raise HandshakeError(status, "server forced an extension")
        sock.settimeout(None)
        return WebSocket(sock, rest, max_message_bytes)
    except BaseException:
        try:
            sock.close()
        except OSError:
            pass
        raise
