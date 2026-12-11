# mqtt_lite.py - 零第三方依赖轻量级 MQTT 3.1.1 客户端（仅使用 Python 标准库）

import socket
import struct
import threading
import time


def _encode_remaining_length(length):
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length > 0:
            byte |= 0x80
        out.append(byte)
        if length == 0:
            break
    return bytes(out)


def _decode_remaining_length(read_fn):
    multiplier = 1
    value = 0
    for _ in range(4):
        b = read_fn(1)
        if not b:
            raise EOFError("MQTT stream closed while reading remaining length")
        encoded = b[0]
        value += (encoded & 0x7F) * multiplier
        if (encoded & 0x80) == 0:
            return value
        multiplier *= 128
    raise ValueError("Malformed MQTT remaining length")


def _encode_str(s):
    raw = s.encode("utf-8") if isinstance(s, str) else s
    return struct.pack("!H", len(raw)) + raw


def encode_connect(client_id, keepalive=60, clean_session=True, username=None, password=None):
    flags = 0x02 if clean_session else 0x00
    payload = _encode_str(client_id)
    if username is not None:
        flags |= 0x80
        payload += _encode_str(username)
    if password is not None:
        flags |= 0x40
        payload += _encode_str(password)
    var_header = _encode_str("MQTT") + bytes([0x04, flags]) + struct.pack("!H", keepalive)
    body = var_header + payload
    return b"\x10" + _encode_remaining_length(len(body)) + body


def encode_subscribe(packet_id, topics):
    payload = bytearray()
    for topic, qos in topics:
        payload += _encode_str(topic) + bytes([qos & 0x03])
    var_header = struct.pack("!H", packet_id)
    body = var_header + bytes(payload)
    return b"\x82" + _encode_remaining_length(len(body)) + body


def encode_publish(topic, payload, qos=0, retain=False, packet_id=1):
    topic_bytes = _encode_str(topic)
    body_bytes = payload.encode("utf-8") if isinstance(payload, str) else payload
    flags = ((qos & 0x03) << 1) | (0x01 if retain else 0x00)
    header_byte = 0x30 | flags
    var_header = topic_bytes
    if qos > 0:
        var_header += struct.pack("!H", packet_id)
    body = var_header + body_bytes
    return bytes([header_byte]) + _encode_remaining_length(len(body)) + body


def decode_publish_body(header_byte, body):
    qos = (header_byte >> 1) & 0x03
    if len(body) < 2:
        raise ValueError("Truncated PUBLISH packet")
    topic_len = struct.unpack("!H", body[:2])[0]
    idx = 2 + topic_len
    if idx > len(body):
        raise ValueError("Invalid PUBLISH topic length")
    topic = body[2:idx].decode("utf-8", errors="replace")
    packet_id = None
    if qos > 0:
        if idx + 2 > len(body):
            raise ValueError("Missing packet_id in QoS>0 PUBLISH")
        packet_id = struct.unpack("!H", body[idx:idx + 2])[0]
        idx += 2
    payload = body[idx:]
    return topic, payload, qos, packet_id


class MQTTLiteClient:
    """支持后台自动重连与心跳保活的纯标准库 MQTT 3.1.1 客户端。"""

    def __init__(self, client_id, host, port=1883, username=None, password=None, keepalive=45):
        self.client_id = client_id
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.keepalive = keepalive
        self._sock = None
        self._send_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None
        self._packet_id = 1
        self._subscriptions = []
        self.on_message = None
        self.on_status = None
        self.connected = False

    def _next_pid(self):
        pid = self._packet_id
        self._packet_id = 1 if pid >= 65535 else pid + 1
        return pid

    def _recv_exact(self, sock, n):
        chunks = bytearray()
        while len(chunks) < n:
            chunk = sock.recv(n - len(chunks))
            if not chunk:
                raise EOFError("Socket closed by peer")
            chunks += chunk
        return bytes(chunks)

    def _read_packet(self, sock):
        first = self._recv_exact(sock, 1)
        header_byte = first[0]
        rem_len = _decode_remaining_length(lambda n: self._recv_exact(sock, n))
        body = self._recv_exact(sock, rem_len) if rem_len > 0 else b""
        return header_byte, body

    def _send_raw(self, data):
        with self._send_lock:
            if self._sock is None:
                raise ConnectionError("MQTT socket not connected")
            self._sock.sendall(data)

    def connect(self, timeout=10.0):
        sock = socket.create_connection((self.host, self.port), timeout=timeout)
        sock.settimeout(timeout)
        pkt = encode_connect(
            self.client_id,
            keepalive=self.keepalive,
            username=self.username,
            password=self.password,
        )
        sock.sendall(pkt)
        hdr, body = self._read_packet(sock)
        if (hdr >> 4) != 2 or len(body) < 2 or body[1] != 0:
            sock.close()
            code = body[1] if len(body) >= 2 else -1
            raise ConnectionError(f"MQTT CONNACK rejected with code={code}")
        sock.settimeout(2.0)
        self._sock = sock
        self.connected = True
        if self.on_status:
            self.on_status(True, f"Connected to {self.host}:{self.port}")

    def subscribe(self, topic, qos=0):
        item = (topic, qos)
        if item not in self._subscriptions:
            self._subscriptions.append(item)
        if self.connected and self._sock is not None:
            pid = self._next_pid()
            self._send_raw(encode_subscribe(pid, [item]))

    def publish(self, topic, payload, qos=0, retain=False):
        pid = self._next_pid() if qos > 0 else 0
        self._send_raw(encode_publish(topic, payload, qos=qos, retain=retain, packet_id=pid))

    def start_background(self, topics):
        for t in topics:
            self._subscriptions.append((t, 0))
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        self.connected = False
        if self._sock is not None:
            try:
                self._send_raw(b"\xe0\x00")  # DISCONNECT
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def _run_loop(self):
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                self.connect(timeout=10.0)
                backoff = 1.0
                if self._subscriptions:
                    pid = self._next_pid()
                    self._send_raw(encode_subscribe(pid, self._subscriptions))
                last_ping = time.monotonic()

                while not self._stop_event.is_set():
                    try:
                        hdr, body = self._read_packet(self._sock)
                        pkt_type = hdr >> 4
                        if pkt_type == 3:  # PUBLISH
                            topic, payload, qos, pid = decode_publish_body(hdr, body)
                            if qos == 1 and pid is not None:
                                self._send_raw(b"\x40\x02" + struct.pack("!H", pid))
                            if self.on_message:
                                self.on_message(topic, payload)
                    except socket.timeout:
                        pass

                    now = time.monotonic()
                    if now - last_ping >= max(10, self.keepalive * 0.6):
                        self._send_raw(b"\xc0\x00")  # PINGREQ
                        last_ping = now
            except Exception as e:
                self.connected = False
                if not self._stop_event.is_set() and self.on_status:
                    self.on_status(False, str(e))
                if self._sock is not None:
                    try:
                        self._sock.close()
                    except Exception:
                        pass
                    self._sock = None
                if not self._stop_event.is_set():
                    self._stop_event.wait(backoff)
                    backoff = min(15.0, backoff * 1.8)
