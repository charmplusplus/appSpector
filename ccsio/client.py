"""A CCS client in plain Python: socket, struct, hashlib, nothing else."""

import secrets
import socket
import struct
import threading

from . import protocol as P


class CcsError(Exception):
    """Connection, protocol or authentication failure."""


class CcsNoReply(CcsError):
    """The server closed (or reset) the connection before the first reply
    byte: what a handler that sends no reply, a rejected auth hash, or
    a reconverse job without the handler looks like."""


class CcsTimeout(CcsError):
    """No reply within the timeout, the connection still open: a slow
    job or forward, or a handler that holds a delayed-reply token and
    never answers it."""


class CcsAuthError(CcsError):
    """The server refused our key, or proved to hold a different one: a
    mistyped key, or another job now answering on this port."""


class CcsProxyError(CcsError):
    """The SOCKS proxy itself is not there, or is not a usable one: the ssh
    login that carries the connections is closed. Says nothing about the job."""


def parse_proxy(proxy):
    """("127.0.0.1", 18080) from "127.0.0.1:18080", or from such a pair."""
    if isinstance(proxy, str):
        host, _, port = proxy.rpartition(":")
        if not host or not port.isdigit():
            raise ValueError("a proxy is HOST:PORT, not %r" % proxy)
        proxy = host.strip("[]"), int(port)         # [::1]:1080
    return proxy[0], int(proxy[1])


# RFC 1928 reply codes; `ssh -D` mostly closes the connection instead
_SOCKS_ERRORS = {1: "general failure", 2: "not allowed", 3: "network unreachable", 4: "host unreachable",
                 5: "connection refused", 6: "timed out"}


def open_through_proxy(proxy, host, port, timeout=None):
    """A socket to host:port made by the SOCKS5 proxy (`ssh -D`), which also
    looks the host name up. CcsProxyError: no usable proxy there.
    CcsTimeout: the proxy took the request and then said nothing; ssh takes
    it even when its own connection is stalled, so this tells nothing about
    host:port. Another CcsError: refused, or closed without a reason, which
    is how ssh reports a refusal but also how it ends when its login dies
    (jobs.login_works tells the two apart)."""
    where = "%s:%d" % proxy
    try:
        sock = socket.create_connection(proxy, timeout)
    except OSError as e:
        raise CcsProxyError("no SOCKS proxy on %s, is the ssh login open? (%s)" % (where, e))
    try:
        try:
            sock.sendall(b"\x05\x01\x00")                       # version 5, one method: no login
            answer = _recv_exactly(sock, 2)
        except (CcsError, OSError) as e:
            raise CcsProxyError("the program on %s does not answer as a SOCKS proxy (%s)" % (where, e))
        if answer != b"\x05\x00":
            raise CcsProxyError("the program on %s is not a SOCKS5 proxy without login" % where)
        name = host.encode()
        if not 0 < len(name) < 256:
            raise ValueError("bad host name %r" % host)
        try:
            sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + struct.pack("!H", port))
            version, code, _, kind = _recv_exactly(sock, 4)
            if version != 5:
                raise CcsProxyError("the program on %s is not a SOCKS5 proxy" % where)
            if code:
                raise CcsError(_SOCKS_ERRORS.get(code, "SOCKS error %d" % code))
            # the address the proxy used: IPv4, IPv6 or a name, then a port
            if kind not in (1, 3, 4):
                raise CcsProxyError("the program on %s is not a SOCKS5 proxy (address type %d)" % (where, kind))
            size = {1: 4, 4: 16}[kind] if kind != 3 else _recv_exactly(sock, 1)[0]
            _recv_exactly(sock, size + 2)
        except CcsProxyError:
            raise
        except (CcsTimeout, socket.timeout) as e:
            raise CcsTimeout("no answer about %s:%d from the proxy on %s: the ssh login is stalled, or the node does "
                             "not respond (%s)" % (host, port, where, e))
        except (CcsError, OSError) as e:
            raise CcsError("cannot connect to %s:%d through the proxy on %s: %s" % (host, port, where, e))
    except BaseException:
        sock.close()
        raise
    return sock


def _recv_exactly(sock, n, first=False):
    """n bytes from sock; first marks the read that starts a reply, so a
    close before any byte of it raises CcsNoReply."""
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except socket.timeout:
            raise
        except OSError as e:
            err = CcsNoReply if first and not buf else CcsError
            raise err("connection lost after %d of %d bytes: %s"
                      % (len(buf), n, e))
        if not chunk:
            err = CcsNoReply if first and not buf else CcsError
            raise err("connection closed after %d of %d bytes"
                      % (len(buf), n))
        buf += chunk
    return bytes(buf)


def _rand32():
    return secrets.randbits(32)


class Pending:
    """A request that has been sent; the reply is still on the socket."""

    def __init__(self, sock, key, reply_salt):
        self._sock = sock
        self._key = key
        self._reply_salt = reply_salt

    def recv(self, timeout=None):
        """Block for the reply and return its bytes; closes the socket."""
        if self._sock is None:
            raise CcsError("reply already received")
        try:
            if timeout is not None:
                self._sock.settimeout(timeout)
            if self._key is not None:
                given = _recv_exactly(self._sock, P.HASH_LEN, first=True)
                if given != P.auth_hash(self._key, self._reply_salt):
                    raise CcsAuthError("server's key does not match ours (reply)")
            (n,) = struct.unpack("!i", _recv_exactly(self._sock, 4, first=self._key is None))
            if n < 0:
                raise CcsError("negative reply length %d" % n)
            return _recv_exactly(self._sock, n)
        except socket.timeout:
            raise CcsTimeout("timed out waiting for reply")
        finally:
            self.close()

    def close(self):
        """Drop the request without waiting for a reply."""
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def fileno(self):
        return self._sock.fileno()


class Server:
    """A connection to the CCS server of one running job.

    ``Server(host, port)`` connects at once: it authenticates if ``key`` is
    given and asks ``ccs_getinfo`` for the PE layout. ``key`` is the 16-byte
    key or the key string from the ``++server-auth`` file (see
    protocol.parse_key for how that string is read).

    ``request(handler, pe, data)`` sends one request and returns the reply
    bytes. ``pe`` is a PE number, ``BROADCAST`` (-1, every PE, replies
    merged by the handler's merge function), or a list of PEs (multicast).
    ``send`` returns the Pending request instead, for one-way requests or
    for overlapping several requests.

    ``proxy`` ("127.0.0.1:18080") makes every connection through a SOCKS5
    proxy, such as the one `ssh -D` opens; ``host`` is then a name the far
    end knows (the compute node).

    Threads: a Server may be shared between threads. With a key, the server
    keeps one request counter per authenticated client and rejects a
    request whose hash was made with the wrong counter value, so requests
    from one identity must reach it in order. Each thread therefore gets
    its own identity (client id and counter), created on its first request,
    and ``request`` re-authenticates and retries once when the server
    drops the connection before any reply byte (the counter had fallen out of
    step, e.g. after a lost request).
    """

    def __init__(self, host, port, key=None, timeout=60.0, connect=True, proxy=None):
        self.host = host
        self.port = int(port)
        self.timeout = timeout
        self.proxy = parse_proxy(proxy) if proxy else None
        if isinstance(key, str):
            key = P.parse_key(key)
        self.key = bytes(key) if key is not None else None
        self.level = 0
        self._ident = threading.local()     # per thread: client_id, client_salt
        self._authenticated = False         # the server has accepted our key at least once
        self.node_sizes = []
        if connect:
            self.connect()

    @property
    def client_id(self):
        """This thread's client number with the server (None before its first request)."""
        return getattr(self._ident, "client_id", None)

    @property
    def client_salt(self):
        return getattr(self._ident, "client_salt", None)

    @classmethod
    def from_output(cls, text, **kw):
        """Connect using the 'ccs: Server IP = ...' line found in text."""
        ip, port = P.parse_server_line(text)
        return cls(ip, port, **kw)

    # -- connection -------------------------------------------------------

    def _open(self):
        if self.proxy:
            return open_through_proxy(self.proxy, self.host, self.port, self.timeout)
        try:
            return socket.create_connection((self.host, self.port),
                                            self.timeout)
        except OSError as e:
            raise CcsError("cannot connect to %s:%d: %s"
                           % (self.host, self.port, e))

    def connect(self):
        if self.key is not None:
            self._authenticate()
        self.node_sizes = P.parse_getinfo(self.request(P.GETINFO_HANDLER, 0))

    def _authenticate(self):
        """The create-salt exchange of ccs-auth: become a numbered client.

        1. client: 80 00 01 <level>, challenge s1
        2. server: challenge s2
        3. client: hash(key, s2)
        4. server: hash(key, s1), client id, first client salt
        """
        s1 = _rand32()
        sock = self._open()
        try:
            sock.sendall(bytes([P.AUTH_SHA1, P.AUTH_VERSION,
                                P.AUTH_CREATE_SALT, self.level])
                         + struct.pack("!I", s1))
            try:
                (s2,) = struct.unpack("!I", _recv_exactly(sock, 4))
            except CcsError as e:
                if self._authenticated:     # it did before: the job or its forward went away
                    raise CcsNoReply("connection closed before the authentication reply (%s)" % e)
                if self._answers_without_key():
                    raise CcsError("server does not use authentication")
                raise CcsNoReply("no server answers there: the job %s gone (%s)"
                                 % ("or its node is" if self.proxy else "or its port forward is", e))
            sock.sendall(P.auth_hash(self.key, s2))
            try:
                reply = _recv_exactly(sock, P.HASH_LEN + 8)
            except CcsError:
                raise CcsAuthError("server does not accept our key")
            if reply[:P.HASH_LEN] != P.auth_hash(self.key, s1):
                raise CcsAuthError("server's key does not match ours")
            self._ident.client_id, self._ident.client_salt = struct.unpack(
                "!iI", reply[P.HASH_LEN:])
            self._authenticated = True
        finally:
            sock.close()

    def _answers_without_key(self):
        """After a close in place of the authentication reply: whether a
        server is there that answers a plain request. One started without
        ++server-auth does; a forward whose job is gone accepts the
        connection and closes it, whatever is sent."""
        try:
            sock = self._open()
            sock.settimeout(min(self.timeout or 5.0, 5.0))
            sock.sendall(P.pack_header(P.GETINFO_HANDLER, 0, 0))
            Pending(sock, None, 0).recv()
            return True
        except (CcsError, OSError):
            return False

    # -- PE layout --------------------------------------------------------

    @property
    def num_nodes(self):
        return len(self.node_sizes)

    @property
    def num_pes(self):
        return sum(self.node_sizes)

    def node_first(self, node):
        return sum(self.node_sizes[:node])

    def node_size(self, node):
        return self.node_sizes[node]

    # -- requests ---------------------------------------------------------

    def send(self, handler, pe=0, data=b""):
        """Send a request; returns a Pending whose recv() gives the reply."""
        data = bytes(data)
        pes = None
        if isinstance(pe, (list, tuple)):
            pes = [int(p) for p in pe]
            if not pes:
                raise ValueError("multicast needs at least one PE")
            pe = pes[0] if len(pes) == 1 else -len(pes)
            if len(pes) == 1:
                pes = None
        header = P.pack_header(handler, int(pe), len(data))
        parts = []
        reply_salt = 0
        if self.key is not None:
            if not hasattr(self._ident, "client_id"):
                self._authenticate()        # this thread's own identity
            reply_salt = _rand32()
            parts.append(bytes([P.AUTH_SHA1, P.AUTH_VERSION,
                                P.AUTH_ORDINARY, self.level])
                         + struct.pack("!iI", self._ident.client_id, reply_salt)
                         + P.auth_hash(self.key, self._ident.client_salt, header))
            self._ident.client_salt = (self._ident.client_salt + 1) & 0xFFFFFFFF
        parts.append(header)
        if pes is not None:
            parts.append(struct.pack("!%di" % len(pes), *pes))
        parts.append(data)
        sock = self._open()
        try:
            sock.sendall(b"".join(parts))
        except OSError as e:
            sock.close()
            raise CcsError("send failed: %s" % e)
        return Pending(sock, self.key, reply_salt)

    def request(self, handler, pe=0, data=b"", timeout=None):
        """Send a request and return the reply bytes."""
        t = self.timeout if timeout is None else timeout
        try:
            return self.send(handler, pe, data).recv(t)
        except CcsError as e:
            if self.key is None or not isinstance(e, CcsNoReply):
                raise                       # a real failure, or a reply was under way
            # The server closed without a reply: with a key that means it
            # rejected the hash because this identity's counter is out of
            # step with its own (a lost request, or an identity made before
            # a server restart). A new identity puts both back in step.
            self._authenticate()
            return self.send(handler, pe, data).recv(t)

    def __repr__(self):
        return "Server(%s:%d, %d nodes, %d PEs%s)" % (
            self.host, self.port, self.num_nodes, self.num_pes,
            ", authenticated" if self.key is not None else "")
