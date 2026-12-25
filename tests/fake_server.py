"""An in-process CCS server for tests: the server side of ccsio/protocol.py,
written from ccs-server.C. Handlers are plain functions (pe, data) -> bytes
or None (no reply). Broadcast and multicast replies are concatenated in PE
order, which is what CcsMerge_concat does."""

import socket
import struct
import threading
import time

from ccsio import protocol as P

HANG = object()     # a handler result: no reply, connection left open until close()


def _recv_exactly(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError
        buf += chunk
    return buf


class FakeCcsServer:
    def __init__(self, node_sizes=(2, 2), key=None, close_on_unknown=False, handle_delay=0.0):
        self.node_sizes = list(node_sizes)
        self.key = key
        self.close_on_unknown = close_on_unknown   # reconverse closes, classic sends 0 bytes
        self.handlers = {}
        self.requests = []            # (handler, pe, data) seen, for asserts
        self._clients = []            # per client id: next expected salt
        self.handle_delay = handle_delay  # random pause per connection: requests overtake each other
        self._lock = threading.Lock()
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._stop = False
        self._closed = threading.Event()
        self._thread.start()

    @property
    def num_pes(self):
        return sum(self.node_sizes)

    def register(self, name, fn):
        self.handlers[name] = fn

    def close(self):
        self._stop = True
        self._closed.set()
        try:
            socket.create_connection(("127.0.0.1", self.port)).close()
        except OSError:
            pass
        self._sock.close()

    # -- serving ----------------------------------------------------------

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            if self._stop:
                conn.close()
                return
            threading.Thread(target=self._handle, args=(conn,),
                             daemon=True).start()

    def _handle(self, conn):
        if self.handle_delay:
            import random
            time.sleep(random.uniform(0, self.handle_delay))
        try:
            first = _recv_exactly(conn, 4)
            reply_prefix = b""
            if first[0] == P.AUTH_SHA1:
                if self.key is None:
                    return
                level = first[3]
                if first[2] == P.AUTH_CREATE_SALT:
                    self._create_salt(conn)
                    return
                client_id, reply_salt = struct.unpack("!iI", _recv_exactly(conn, 8))
                given = _recv_exactly(conn, P.HASH_LEN)
                header = _recv_exactly(conn, P.HEADER_LEN)
                with self._lock:
                    if not 0 <= client_id < len(self._clients):
                        return            # "Bad client number": a client of an earlier job on this port
                    salt = self._clients[client_id]
                    if given != P.auth_hash(self.key, salt, header):
                        return            # like ccs-server.cpp: close, counter NOT advanced
                    self._clients[client_id] = (salt + 1) & 0xFFFFFFFF
                reply_prefix = P.auth_hash(self.key, reply_salt)
            else:
                if self.key is not None:
                    return  # unauthenticated request denied
                header = first + _recv_exactly(conn, P.HEADER_LEN - 4)
            name, pe, data_len = P.unpack_header(header)
            pes = None
            if pe < -1:
                pes = list(struct.unpack("!%di" % -pe, _recv_exactly(conn, -4 * pe)))
            data = _recv_exactly(conn, data_len) if data_len else b""
            self.requests.append((name, pe if pes is None else pes, data))
            reply = self._dispatch(name, pe, pes, data)
            if reply is HANG:
                self._closed.wait()
            elif reply is not None:
                conn.sendall(reply_prefix + struct.pack("!i", len(reply)) + reply)
        except (EOFError, OSError):
            pass
        finally:
            conn.close()

    def _create_salt(self, conn):
        (s1,) = struct.unpack("!I", _recv_exactly(conn, 4))
        s2 = 0x5A5A1234
        conn.sendall(struct.pack("!I", s2))
        given = _recv_exactly(conn, P.HASH_LEN)
        if given != P.auth_hash(self.key, s2):
            return  # bad password: close without the final reply
        with self._lock:
            client_id = len(self._clients)
            first_salt = 1000 + 17 * client_id
            self._clients.append(first_salt)
        conn.sendall(P.auth_hash(self.key, s1)
                     + struct.pack("!iI", client_id, first_salt))

    def _dispatch(self, name, pe, pes, data):
        if name == P.GETINFO_HANDLER:
            return struct.pack("!%di" % (1 + len(self.node_sizes)),
                               len(self.node_sizes), *self.node_sizes)
        fn = self.handlers.get(name)
        if fn is None:
            return None if self.close_on_unknown else b""
        if pes is not None:
            targets = pes
        elif pe == P.BROADCAST:
            targets = range(self.num_pes)
        else:
            targets = [pe]
        out = []
        for p in targets:
            r = fn(p, data)
            if r is None or r is HANG:
                return r
            out.append(r)
        return b"".join(out)


def lv_image_handler(pixel=(200, 30, 30), jpeg=True, seen=None, flaky=0, delay=0.0):
    """An lvImage handler like liveViz0.C: reads the version 1 or 2
    request and replies with a flat image of one pixel value (an RGB
    triple, or one int for greyscale). Compression 1 gets a Pillow JPEG at
    the requested quality when jpeg is True; otherwise what a Charm++
    without libjpeg sends, a 0-byte reply: jpeg="empty" as classic sends
    it, jpeg="close" as reconverse does (it closes the socket with no
    reply). jpeg="hang" holds the request with no reply at all (a stuck
    job or forward). flaky closes the first that many JPEG requests, like
    a hiccup of the forward, before answering. delay (seconds) holds
    every reply that long, like a slow link. seen collects the requests."""
    px = bytes(pixel) if isinstance(pixel, (tuple, list)) else bytes([pixel])
    misses = [flaky]

    def handler(pe, d):
        if delay:
            time.sleep(delay)
        version, code, w, h = struct.unpack("!iiii", d[:16])
        compression, quality = struct.unpack("!ii", d[16:24]) if version >= 2 else (0, 0)
        if seen is not None:
            seen.append((version, compression, quality, w, h))
        raw = px * (w * h)
        if compression == 0:
            return raw
        if compression == 1 and misses[0] > 0:
            misses[0] -= 1
            return None
        if compression == 1 and jpeg is True:
            import io
            from PIL import Image
            out = io.BytesIO()
            Image.frombytes("RGB" if len(px) == 3 else "L", (w, h), raw).save(
                out, "JPEG", quality=quality)
            return out.getvalue()
        return {"hang": HANG, "close": None}.get(jpeg, b"")
    return handler


def steer_handler(calls, eval_namespace=None, seen=None):
    """A c4pSteer handler like charm4py.steer's: calls maps names to Python
    functions, called with the request's args and kwargs; 'list' answers
    names, signatures and docstrings; 'eval' works if eval_namespace is a
    dict. Every reply is JSON {"ok": ..., "result" | "error": ...}. seen
    collects the decoded requests."""
    import inspect
    import json
    import traceback

    def handler(pe, d):
        try:
            req = json.loads(d.rstrip(b"\0").decode("utf-8"))
            if seen is not None:
                seen.append(req)
            name, args, kwargs = req["call"], req.get("args", []), req.get("kwargs", {})
            if name == "list":
                result = {"eval": eval_namespace is not None, "calls": [
                    {"name": n, "signature": str(inspect.signature(f)), "doc": inspect.getdoc(f) or ""}
                    for n, f in sorted(calls.items())]}
            elif name == "eval":
                if eval_namespace is None:
                    raise PermissionError("eval is off: the program did not enable it")
                result = eval(args[0], eval_namespace)
            elif name in calls:
                result = calls[name](*args, **kwargs)
            else:
                raise KeyError("no steering call '%s'" % name)
            reply = {"ok": True, "result": result}
        except Exception as e:
            reply = {"ok": False, "error": "%s: %s" % (type(e).__name__, e),
                     "traceback": traceback.format_exc()}
        return json.dumps(reply).encode("utf-8")
    return handler
