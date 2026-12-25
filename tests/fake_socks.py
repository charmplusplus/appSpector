"""An in-process SOCKS5 proxy for tests, standing in for `ssh -D`. names maps
the host names it can look up to addresses here."""

import socket
import struct
import threading

from fake_server import _recv_exactly


class FakeSocks:
    def __init__(self, names=(), refuse="close", answer=b"\x05\x00"):
        """refuse: what happens when the target cannot be reached. "close":
        the connection is closed without a reply code; "late": success is
        reported, then it is closed; a number: that reply code."""
        self.names, self.refuse, self.answer = dict(names), refuse, answer
        self.asked = []                 # (host, port) of every request
        self._conns = []
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.port = self._sock.getsockname()[1]
        self.address = "127.0.0.1:%d" % self.port
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()

    def _serve(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        ok = b"\x05\x00\x00\x01" + bytes(6)
        with conn:
            try:
                _, n = _recv_exactly(conn, 2)
                _recv_exactly(conn, n)
                conn.sendall(self.answer)
                _, _, _, kind, size = _recv_exactly(conn, 5)
                assert kind == 3        # a name: the far end looks it up
                host = _recv_exactly(conn, size).decode()
                (port,) = struct.unpack("!H", _recv_exactly(conn, 2))
                self.asked.append((host, port))
                try:
                    far = socket.create_connection((self.names[host], port), 5)
                except (KeyError, OSError):
                    if self.refuse == "late":
                        conn.sendall(ok)
                    elif self.refuse != "close":
                        conn.sendall(bytes([5, self.refuse, 0, 1]) + bytes(6))
                    return
                with far:
                    conn.sendall(ok)
                    t = threading.Thread(target=self._copy, args=(conn, far), daemon=True)
                    t.start()
                    self._copy(far, conn)
                    t.join(5)
            except (EOFError, OSError):
                pass

    @staticmethod
    def _copy(a, b):
        try:
            while True:
                data = a.recv(65536)
                if not data:
                    break
                b.sendall(data)
            b.shutdown(socket.SHUT_WR)
        except OSError:
            pass
