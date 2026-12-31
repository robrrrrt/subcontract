"""Adaptive request limit shared by every job on one endpoint.

Model servers don't advertise how many requests they run at once, so this infers it from behaviour any
server shows when full: it accepts the request (headers, even a stream preamble, arrive at once) but holds
back the first generated token until a running request finishes. A streamed request whose first token
arrives within HANDOFF seconds of another request ending, after waiting at least MIN_WAIT seconds, was
queued behind it; the most requests being served at once while it waited (leaving out the last HANDOFF
seconds, when the server's hand-over and our bookkeeping race) is what the server holds. HTTP 429/503 mean
the same. The limit drops to what was observed.

When the server reports its own limit (server_admin, e.g. oMLX), that caps the limit, and a change in it
restarts learning from the new value; queueing still lowers it below, e.g. while other clients use the server.

It also probes upward, so capacity added on the server is found again: after demand has exceeded the limit
for `probe_seconds` it rises by one. Each further raise without a drop in between comes after half the
previous wait (not under MIN_PROBE) and adds twice as many, so a server raised from 4 to 8 is caught up
within about two probe periods. Any drop resets both. Overshooting costs little: the extra requests queue at
the server, and the queueing they show brings the limit back down.

Requests from clients outside subcontract aren't seen, so the limit is the capacity left for us.
State lives in one JSON file per endpoint under an flock, shared by all jobs and sessions.
"""
import contextlib
import fcntl
import json
import os
import time

HANDOFF = 0.75      # seconds between a request ending and a queued one's first token
MIN_WAIT = 2.0      # shorter first-token waits are ordinary prefill
EVIDENCE = 2        # handoffs needed before lowering (one 429/503 is enough)
WINDOW = 900        # seconds a handoff observation stays relevant
POLL = 0.25
MIN_PROBE = 30      # shortest wait between upward probes, seconds


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def peak_overlap(spans, lo, hi):
    """Most [start, end) spans covering one instant within [lo, hi]."""
    points = [lo] + [a for a, _ in spans if lo < a <= hi]
    return max((sum(1 for a, b in spans if a <= x < b) for x in points), default=0) if hi >= lo else 0


class Limiter:
    def __init__(self, state_dir, endpoint, ceiling, pinned=0, probe_seconds=600, clock=time.time, known=None):
        """`known`: the server's own limit when it reports one (oMLX); a change starts learning afresh from it."""
        self.path = state_dir / f"requests-{endpoint}.json"
        self.lock_path = state_dir / f"requests-{endpoint}.lock"
        self.ceiling, self.pinned, self.probe, self.known = ceiling, pinned, probe_seconds, known
        self.clock = clock
        self.waited = 0.0   # seconds this process's requests spent waiting for capacity (here or at the server)
        state_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ state
    @contextlib.contextmanager
    def _state(self):
        with self.lock_path.open("a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                s = json.loads(self.path.read_text())
            except (FileNotFoundError, ValueError):
                s = {}
            s.setdefault("limit", self.ceiling)
            s.setdefault("inflight", {})
            s.setdefault("ended", [])
            s.setdefault("evidence", [])
            s.setdefault("waiting", {})
            s.setdefault("demand_since", None)
            s.setdefault("changed", 0)
            s.setdefault("probe", self.probe)   # current wait before the next upward probe
            s.setdefault("step", 1)             # current size of an upward probe
            now = self.clock()
            s["inflight"] = {k: v for k, v in s["inflight"].items() if _alive(v["pid"])}
            s["waiting"] = {k: v for k, v in s["waiting"].items() if _alive(v)}
            s["ended"] = [e for e in s["ended"] if isinstance(e, list) and now - e[1] < 3600][-256:]
            s["evidence"] = [e for e in s["evidence"] if now - e["t"] < WINDOW]
            if self.known and s.get("server_max") != self.known:
                s["server_max"], s["limit"], s["probe"], s["step"] = self.known, self.ceiling, self.probe, 1
                s["evidence"], s["changed"] = [], now
            s["limit"] = self.pinned or max(1, min(self.ceiling, s["limit"]))
            yield s
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(s))
            tmp.replace(self.path)

    def snapshot(self):
        with self._state() as s:
            return {"request_limit": s["limit"], "requests_in_flight": len(s["inflight"]),
                    "requests_waiting": len(s["waiting"]), "adaptive": not self.pinned}

    # ------------------------------------------------------------ request lifecycle
    def acquire(self, rid, cancelled=None, on_wait=None):
        """Wait for a free place; False if `cancelled()` turns true first (the client went away)."""
        start = self.clock()
        while True:
            if cancelled and cancelled():
                with self._state() as s:
                    s["waiting"].pop(rid, None)
                    if not s["waiting"]:
                        s["demand_since"] = None
                return False
            with self._state() as s:
                # Each job has its own gateway process. Preserve arrival order within a job
                # and move its remaining requests behind the other jobs after each grant.
                waiting = s["waiting"]
                pid = os.getpid()
                waiting[rid] = pid
                if len(s["inflight"]) < s["limit"]:
                    for key in list(waiting):
                        if waiting[key] == s.get("last_pid"):
                            waiting[key] = waiting.pop(key)
                if len(s["inflight"]) < s["limit"] and next(iter(waiting)) == rid:
                    del waiting[rid]
                    s["last_pid"] = pid
                    if not waiting:
                        s["demand_since"] = None
                    s["inflight"][rid] = {"pid": pid, "start": self.clock(), "served_at": None}
                    break
                s["demand_since"] = s["demand_since"] or self.clock()
                self._maybe_raise(s)
            if on_wait:
                on_wait(start)
                on_wait = None
            time.sleep(POLL)
        self.waited += self.clock() - start
        return True

    def response(self, rid, streaming):
        """Headers arrived. Non-streamed responses can't show queueing, so they count as served."""
        with self._state() as s:
            me = s["inflight"].get(rid)
            if me and not streaming:
                me["served_at"] = me["start"]

    def first_token(self, rid):
        """A streamed response produced its first generated content."""
        with self._state() as s:
            me = s["inflight"].get(rid)
            if not me or me["served_at"] is not None:
                return
            now = self.clock()
            me["served_at"] = now
            wait = now - me["start"]
            handoff = any(me["start"] < end <= now and now - end <= HANDOFF for _, end in s["ended"])
            if wait < MIN_WAIT or not handoff:
                return
            spans = s["ended"] + [[v["served_at"], now] for k, v in s["inflight"].items()
                                  if k != rid and v["served_at"] is not None]
            held = peak_overlap(spans, me["start"], now - HANDOFF)
            if held:
                self.waited += wait
                s["evidence"].append({"t": now, "held": held})
                self._maybe_lower(s)

    def release(self, rid, status=200):
        with self._state() as s:
            me = s["inflight"].pop(rid, None)
            now = self.clock()
            if me and me["served_at"] is not None:
                s["ended"].append([me["served_at"], now])
            if status in (429, 503) and not self.pinned:
                held = max(1, len(s["inflight"]))
                if held < s["limit"]:
                    self._set(s, held)
            if not s["waiting"]:
                s["demand_since"] = None

    # ------------------------------------------------------------ adjustments
    def _set(self, s, limit):
        if limit < s["limit"]:
            s["probe"], s["step"] = self.probe, 1
        s["limit"], s["changed"], s["demand_since"] = limit, self.clock(), None
        s["evidence"] = []

    def _maybe_lower(self, s):
        if self.pinned:
            return
        low = [e["held"] for e in s["evidence"] if e["held"] < s["limit"]]
        if len(low) >= EVIDENCE:
            self._set(s, max(low))

    def _maybe_raise(self, s):
        if self.pinned or s["limit"] >= self.ceiling:
            return
        now = self.clock()
        wait = min(s["probe"], self.probe)
        if now - s["demand_since"] >= wait and now - s["changed"] >= wait:
            self._set(s, min(self.ceiling, s["limit"] + s["step"]))
            s["probe"], s["step"] = max(MIN_PROBE, wait / 2), s["step"] * 2
