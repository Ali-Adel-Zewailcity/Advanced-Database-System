"""Length-framed JSON RPC over connected loopback TCP sockets."""

import json
import select
import socket
import struct


class Channel:
    def __init__(self, connection):
        self.socket = connection
        self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def send(self, value):
        raw = json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
        self.socket.sendall(struct.pack("!I", len(raw)) + raw)

    def poll(self, timeout):
        return bool(select.select([self.socket], [], [], timeout)[0])

    def _read(self, size):
        data = bytearray()
        while len(data) < size:
            chunk = self.socket.recv(min(65536, size - len(data)))
            if not chunk:
                raise EOFError
            data.extend(chunk)
        return data

    def recv(self):
        (size,) = struct.unpack("!I", self._read(4))
        return json.loads(self._read(size))

    def close(self):
        self.socket.close()


def pair(timeout):
    # Hand the accepted socket directly to the spawned child. No public listener
    # survives setup, and no process outside the pair can issue a Raft command.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(timeout)
        client = socket.create_connection(listener.getsockname(), timeout)
        try:
            child, addr = listener.accept()
            if addr != client.getsockname():
                child.close()
                raise ConnectionError("unexpected peer during loopback setup")
            return Channel(client), Channel(child)
        except BaseException:
            client.close()
            raise
