"""Small MQTT 3.1.1 teaching broker/client for a loopback-only, QoS 0 demo.

Supported: clean-session CONNECT, exact-topic SUBSCRIBE (QoS 0), unretained
PUBLISH (QoS 0), PINGREQ and DISCONNECT. No TLS, authentication, wildcard
subscriptions, retained messages, durable sessions, or QoS 1/2 delivery.
"""
import json
import select
import socket
import socketserver
import struct
import threading


MAX_BODY = 16384
LOOPBACK = "127.0.0.1"


def string_field(value):
    data = value.encode("utf-8")
    return struct.pack("!H", len(data)) + data


def take_string(data, start=0):
    if start + 2 > len(data):
        raise ValueError("Incomplete string length")
    size = int.from_bytes(data[start:start + 2], "big")
    end = start + 2 + size
    if end > len(data):
        raise ValueError("Incomplete string")
    result = data[start + 2:end].decode("utf-8")
    if "\x00" in result:
        raise ValueError("Null in MQTT string")
    return result, end


def packet(header, body=b""):
    remaining = len(body)
    if remaining > MAX_BODY:
        raise ValueError("Packet exceeds the local broker limit")
    prefix = bytearray([header])
    while True:
        remaining, digit = divmod(remaining, 128)
        prefix.append(digit | (128 if remaining else 0))
        if not remaining:
            return bytes(prefix) + body


def read_exact(stream, size):
    result = bytearray()
    while len(result) < size:
        part = stream.recv(size - len(result))
        if not part:
            raise EOFError("MQTT connection closed")
        result.extend(part)
    return bytes(result)


def read_packet(stream):
    header = read_exact(stream, 1)[0]
    length = 0
    for shift in (0, 7, 14, 21):
        digit = read_exact(stream, 1)[0]
        length += (digit & 127) << shift
        if length > MAX_BODY:
            raise ValueError("Packet exceeds the local broker limit")
        if not digit & 128:
            return header, read_exact(stream, length)
    raise ValueError("Invalid remaining length")


class BrokerPeer(socketserver.BaseRequestHandler):
    def setup(self):
        self.write_lock = threading.Lock()
        self.topics = set()
        self.client_id = None

    def send(self, header, body=b""):
        with self.write_lock:
            self.request.sendall(packet(header, body))

    def handle(self):
        try:
            self.request.settimeout(4)
            header, data = read_packet(self.request)
            protocol, offset = take_string(data)
            if header != 0x10 or protocol != "MQTT" or data[offset:offset + 2] != b"\x04\x02":
                return
            if len(data) < offset + 4:
                return
            keepalive = int.from_bytes(data[offset + 2:offset + 4], "big")
            client_id, end = take_string(data, offset + 4)
            if end != len(data) or not client_id:
                self.send(0x20, b"\x00\x02")
                return
            self.request.settimeout(1.5 * keepalive if keepalive else None)
            self.server.register(client_id, self)
            self.send(0x20, b"\x00\x00")
            while True:
                header, data = read_packet(self.request)
                if header == 0x30:
                    topic, payload_start = take_string(data)
                    if not topic or any(c in topic for c in "#+"):
                        return
                    self.server.forward(topic, data[payload_start:])
                elif header == 0x82:
                    self.subscribe(data)
                elif header == 0xC0 and not data:
                    self.send(0xD0)
                else:
                    # DISCONNECT or a control packet outside this subset.
                    return
        except (EOFError, OSError, ValueError):
            return

    def subscribe(self, data):
        if len(data) < 5 or data[:2] == b"\x00\x00":
            raise ValueError("Invalid subscription")
        pos = 2
        codes = bytearray()
        topics = set()
        while pos < len(data):
            topic, pos = take_string(data, pos)
            if pos >= len(data):
                raise ValueError("Missing QoS")
            allowed = data[pos] == 0 and topic and not any(c in topic for c in "#+")
            codes.append(0 if allowed else 0x80)
            if allowed:
                topics.add(topic)
            pos += 1
        with self.server.peers_lock:
            self.topics.update(topics)
        self.send(0x90, data[:2] + codes)

    def finish(self):
        with self.server.peers_lock:
            if self.server.peers.get(self.client_id) is self:
                self.server.peers.pop(self.client_id)


class LocalBroker(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port):
        self.peers = {}
        self.peers_lock = threading.Lock()
        super().__init__((LOOPBACK, port), BrokerPeer)

    def register(self, client_id, peer):
        with self.peers_lock:
            previous = self.peers.get(client_id)
            self.peers[client_id] = peer
            peer.client_id = client_id
        if previous:
            self.stop_peer(previous)

    @staticmethod
    def stop_peer(peer):
        try:
            peer.request.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def forward(self, topic, payload):
        with self.peers_lock:
            targets = [peer for peer in self.peers.values() if topic in peer.topics]
        for target in targets:
            try:
                target.send(0x30, string_field(topic) + payload)
            except OSError:
                self.stop_peer(target)

    def close_peers(self):
        with self.peers_lock:
            peers = list(self.peers.values())
        for peer in peers:
            self.stop_peer(peer)


class MqttClient:
    """Synchronous client. Each instance is owned by one worker thread."""

    def __init__(self, port, client_id, topics):
        self.stream = socket.create_connection((LOOPBACK, port), timeout=3)
        try:
            self.stream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            body = string_field("MQTT") + b"\x04\x02\x00\x00" + string_field(client_id)
            self.stream.sendall(packet(0x10, body))
            if read_packet(self.stream) != (0x20, b"\x00\x00"):
                raise ValueError("Broker refused connection")
            request = b"\x00\x01" + b"".join(string_field(t) + b"\x00" for t in topics)
            self.stream.sendall(packet(0x82, request))
            if read_packet(self.stream) != (0x90, b"\x00\x01" + bytes(len(topics))):
                raise ValueError("Broker refused subscription")
        except BaseException:
            self.stream.close()
            raise

    def publish(self, topic, value):
        payload = json.dumps(value, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self.stream.sendall(packet(0x30, string_field(topic) + payload))

    def receive(self, timeout):
        ready, _, _ = select.select([self.stream], [], [], timeout)
        if not ready:
            return None
        header, body = read_packet(self.stream)
        if header != 0x30:
            raise ValueError("Unexpected packet")
        topic, start = take_string(body)
        # Malformed application data does not break the transport connection.
        try:
            value = json.loads(body[start:])
        except (ValueError, UnicodeError, RecursionError):
            return None
        return (topic, value) if isinstance(value, dict) else None

    def close(self):
        try:
            self.stream.sendall(packet(0xE0))
        except OSError:
            pass
        self.stream.close()
