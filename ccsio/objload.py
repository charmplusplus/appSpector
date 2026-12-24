"""Per-PE, per-object load snapshots: which chare ran how long on which PE.

Three CCS handlers on PE 0 answer in the same layout, and fetch_any() takes
the first one the job has:

    "CkPerfObjLoads"  from trace-utilization (the job linked -tracemode
                      utilization): cumulative execution time per array
                      element from the trace events, independent of the
                      load-balancing instrumentation, so a program that
                      switches that instrumentation off (LBTurnInstrumentOff,
                      +LBOff) is still seen in full. Time spent in a
                      [threaded] entry after it first suspends, and in
                      TCharm/AMPI threads, is charged to the owning element.
    "LBObjLoads"      from the LBManager (any Charm++ built from recharm
                      after 2026-10-23): whatever the load-balancing
                      database holds; empty while its instrumentation is off.
    "charm4py ObjLoads" from charm4py programs that call
                      charm4py.appspector.serve(): time in Python entry
                      methods per chare, measured by charm4py. om is the
                      array (or group) id, objId the element index packed
                      into 64 bits (groups: the PE; singleton chares and
                      the mainchare: om -1). Always little-endian.

Reply, in the job's native byte order:

    int32 numPes
    per PE (reduction order; the pe field says which):
        int32 pe, double wallNow, double elapsed, double idleWall, int32 n
        n x { uint64 objId, int32 om, double objWall, uint8 migratable }

elapsed is the time since the trace or the database started measuring, so
busy = elapsed - idleWall. The object times are cumulative (the trace:
since the object was first seen, or again since it reappeared after a
minute of inactivity; the database: since the last load-balancing step),
so the useful quantity is the difference between two snapshots: see
diff(). Both handlers key an object the same way, (om, objId): om is the
array's location-manager group index and objId the element's id within
it, so a client can match the two replies element by element; the key
follows a migrating object.
"""

import struct

from .client import CcsError
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

TRACE_HANDLER = "CkPerfObjLoads"
LB_HANDLER = "LBObjLoads"
C4P_HANDLER = "charm4py ObjLoads"
# preferred first; a charm4py job is recognized by its sts handler first
# (perf.C4P_STS_HANDLER), so C4P_HANDLER is probed last and costs C++ jobs
# nothing until the other two have failed
HANDLERS = (TRACE_HANDLER, LB_HANDLER, C4P_HANDLER)
HANDLER = LB_HANDLER                     # the default for fetch()
ObjKey = Tuple[int, int]      # (om group index, object id)


@dataclass
class PeLoad:
    pe: int
    now: float
    total: float      # seconds measured so far (elapsed); busy = total - idle
    idle: float
    objs: Dict[ObjKey, float] = field(default_factory=dict)   # cumulative seconds
    migratable: Dict[ObjKey, bool] = field(default_factory=dict)


@dataclass
class Snapshot:
    pes: Dict[int, PeLoad]

    @property
    def num_pes(self):
        return len(self.pes)

    @property
    def num_objs(self):
        return sum(len(p.objs) for p in self.pes.values())


@dataclass
class PeInterval:
    pe: int
    seconds: float                 # wall time covered
    idle: float                    # idle seconds in it
    objs: Dict[ObjKey, float]      # seconds per object in it

    @property
    def busy(self):
        return sum(self.objs.values())

    def utilization(self):
        return self.busy / self.seconds if self.seconds > 0 else 0.0


@dataclass
class Interval:
    pes: Dict[int, PeInterval]

    def all_objs(self):
        return {k for p in self.pes.values() for k in p.objs}


_HDR = struct.Struct("<idddi")
_OBJ = struct.Struct("<QidB")


def decode(data, byteorder="<"):
    hdr = struct.Struct(byteorder + "idddi")
    obj = struct.Struct(byteorder + "QidB")
    if len(data) < 4:
        raise ValueError("LBObjLoads reply shorter than 4 bytes")
    (npes,) = struct.unpack(byteorder + "i", data[:4])
    pos = 4
    pes = {}
    for _ in range(npes):
        pe, now, total, idle, n = hdr.unpack_from(data, pos)
        pos += hdr.size
        p = PeLoad(pe, now, total, idle)
        for _ in range(n):
            oid, om, w, mig = obj.unpack_from(data, pos)
            pos += obj.size
            p.objs[(om, oid)] = w
            p.migratable[(om, oid)] = bool(mig)
        pes[pe] = p
    if pos != len(data):
        raise ValueError("LBObjLoads reply has %d trailing bytes" % (len(data) - pos))
    return Snapshot(pes)


def fetch(server, timeout=None, handler=HANDLER):
    return decode(server.request(handler, 0, timeout=timeout))


def fetch_any(server, handler=None, timeout=None):
    """Return (snapshot, handler). With handler=None try HANDLERS in order
    and settle on the first that answers; a job without a handler closes
    the connection (CcsError) or sends nothing (ValueError). Pass the
    returned handler back in later calls to skip the probing."""
    if handler is not None:
        return fetch(server, timeout, handler), handler
    err = None
    for h in HANDLERS:
        try:
            return fetch(server, timeout, h), h
        except (ValueError, CcsError) as e:
            err = e
    raise err


def diff(prev, cur):
    """What happened between two snapshots, per PE. An object's time is the
    growth of its cumulative value on that PE; a value that is new on the PE
    or went down (migration, or a load-balancing step cleared the database)
    counts from zero, and an unchanged entry (such as a post-migration ghost
    waiting to expire in CkPerfObjLoads) produces zero and is omitted."""
    out = {}
    for pe, c in cur.pes.items():
        pp = prev.pes.get(pe) if prev is not None else None
        seconds = c.now - pp.now if pp is not None else 0.0
        idle = c.idle - pp.idle if pp is not None else 0.0
        prev_objs = pp.objs if pp is not None else {}
        objs = {}
        for k, w in c.objs.items():
            pw = prev_objs.get(k)
            dt = w - pw if pw is not None and w >= pw else w
            if dt > 0:
                objs[k] = dt
        out[pe] = PeInterval(pe, max(seconds, 0.0), max(idle, 0.0), objs)
    return Interval(out)
