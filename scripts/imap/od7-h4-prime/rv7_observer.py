"""Read-only witnesses for the V3 FirstRead issue barriers."""

from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
import time

from i5_common import LEVELS, LOADS, MIN_SAMPLES, PARTITIONS, same_fields
from read_grid import need, read, uint, unique


IMAP_FIELDS = ("direct_total", "proxy_total", "stale_owner_total", "backpressure_total")
P3_PREFIX = "hydracache_hc2_od7_p3_"
P3_FIELDS = ("enabled", "admitted_pairs_total", "started_followers_before_head_ready_total",
             "completed_pairs_total", "incompatible_followers_total", "serial_limit_total", "serial_busy_total")
P3_REASON_FIELD = "incompatible_followers_by_reason_total"
P3_REASONS = ("correlation", "window_full", "head_reply", "operation", "ineligible_get",
              "same_partition", "different_authority")
P3_METRIC = re.compile(r'^([a-z0-9_]+)(?:\{reason="([a-z_]+)"\})?[ \t]+([0-9]{1,20})[ \t]*$')
CLIENT_FIELDS = ("accepted_total", "active_connections", "closed_total", "rejected_total", "pending_invocations")
SDK_FIELDS = ("submitted", "completed", "failed", "cancelled", "late", "pending")
CLIENT_PATH = "/management/v1/clients"
READ_HEADERS = {
    "x-hydracache-client-id": "rv7-observer",
    "x-hydracache-tenant": "system",
    "x-hydracache-management-read": "true",
}
LADDER = tuple(f"saturation-{workers}" for workers in LEVELS)
SCHEDULES = tuple(LADDER[:count] + LOADS for count in range(2, len(LADDER) + 1))
OPEN = dict(accepted_total=1, active_connections=1, closed_total=0, rejected_total=0, pending_invocations=0)
CLOSED = dict(OPEN, active_connections=0, closed_total=1)
ZERO = (0, 0, 0)
MAX_BODY = 2 * 1024 * 1024
CLOSE_TIMEOUT = 2.0


def _http_get(port, path, headers):
    """Use only the registered loopback port, without proxies or redirects."""
    connection = HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        need(response.status == 200, f"{path} returned HTTP {response.status}")
        body = response.read(MAX_BODY + 1)
        need(len(body) <= MAX_BODY, f"{path} response too large")
        return body.decode("utf-8")
    except (OSError, HTTPException, UnicodeError):
        raise ValueError(f"{path} observation unavailable") from None
    finally:
        connection.close()


def _imap_counters(body):
    names = {f"hydracache_imap_{field}": field for field in IMAP_FIELDS}
    counters = {}
    for line in body.splitlines():
        match = re.match(r"^\s*([^\s{]+)", line)
        if not match or match[1] not in names:
            continue
        name = match[1]
        field = names[name]
        value = re.fullmatch(rf"{name}[ \t]+([0-9]{{1,20}})[ \t]*", line)
        need(value is not None and field not in counters, f"invalid or duplicate IMap {field}")
        counters[field] = uint(int(value[1]), f"invalid IMap {field}")
    need(counters.keys() == set(IMAP_FIELDS), "missing IMap counters")
    return counters


def _p3_counters(body):
    counters = {}
    reasons = {}
    for line in body.splitlines():
        if not line.lstrip().startswith(P3_PREFIX):
            continue
        metric = P3_METRIC.fullmatch(line.removeprefix(P3_PREFIX))
        need(metric is not None, "invalid P3 metric")
        field, reason, value = metric.groups()
        if field == P3_REASON_FIELD:
            need(reason in P3_REASONS and reason not in reasons, "invalid or duplicate P3 reason")
            reasons[reason] = uint(int(value), f"invalid P3 reason {reason}")
        else:
            need(reason is None and field in P3_FIELDS and field not in counters,
                 "unknown, labelled or duplicate P3 counter")
            counters[field] = uint(int(value), f"invalid P3 {field}")
    need(counters.keys() == set(P3_FIELDS), "missing P3 metrics")
    need(reasons.keys() == set(P3_REASONS), "missing P3 reasons")
    counters[P3_REASON_FIELD] = reasons
    return counters


def _check_p3(current, previous, mode, eligible_gets, slot, *, sliding=False):
    prefix = f"slot {slot} P3"
    need(current["enabled"] == int(mode == "p3"), f"{prefix}: wrong enabled gauge")
    deltas = {key: current[key] - previous.get(key, 0) for key in P3_FIELDS if key != "enabled"}
    for field, delta in deltas.items():
        need(delta >= 0, f"{prefix}: counter decreased ({field})")
    reasons = current[P3_REASON_FIELD]
    prior_reasons = previous.get(P3_REASON_FIELD, {})
    for reason in P3_REASONS:
        need(reasons[reason] >= prior_reasons.get(reason, 0), f"{prefix}: counter decreased ({reason})")
    need(sum(reasons.values()) == current["incompatible_followers_total"], f"{prefix}: reason totals disagree")
    admitted = deltas["admitted_pairs_total"]
    need(deltas["started_followers_before_head_ready_total"] <= admitted == deltas["completed_pairs_total"],
         f"{prefix}: unbalanced pair counters")
    maximum = max(0, eligible_gets - 1) if sliding else eligible_gets // 2
    need(admitted <= maximum, f"{prefix}: pairs exceed the eligible GET count")
    if not eligible_gets:
        need(not any(deltas.values()), f"{prefix}: P3 activity outside a paced P3 cell")
    need(current["serial_limit_total"] == current["serial_busy_total"] == 0,
         f"{prefix}: unexpected serial fallback")


def _counters(data, fields, source):
    need(isinstance(data, dict), f"invalid {source} counters")
    return {field: uint(data.get(field), f"invalid {source} {field}") for field in fields}


def _lifecycle(body):
    try:
        envelope = json.loads(body, object_pairs_hook=unique)
        data = envelope["data"]
        same_fields(envelope, {"schema_version": 1}, "client envelope")
        same_fields(data, {"schema_version": 1}, "client data")
        protocols = data["protocols"]
    except (ValueError, KeyError, TypeError):
        raise ValueError("invalid management client observation") from None
    need(isinstance(protocols, list), "missing management client protocols")
    result = {"total": _counters(data, CLIENT_FIELDS, "client total")}
    for row in protocols:
        need(isinstance(row, dict), "invalid management client protocol")
        protocol = row.get("protocol")
        # HC/1 has no connection totals. This fixture disables that listener.
        need(protocol in ("hc2", "resp") and protocol not in result, "unaccounted client protocol")
        result[protocol] = _counters(row, CLIENT_FIELDS, protocol)
    need("hc2" in result, "missing HC/2 lifetime counters")
    return result


class Observer:
    def __init__(self, root, grid, *, mode=None, comparison=None):
        self._comparison = comparison
        need(mode in (None, "sequential", "p3"), "invalid V3 comparison mode")
        self._mode = mode
        self._schedules = SCHEDULES if mode is None else (LOADS,)
        self._p3 = [{}, {}, {}]
        self._root = Path(root)
        members = grid["members"]
        need(len(members) == 3, "missing admin members")
        ports = []
        for slot, member in enumerate(members):
            same_fields(member, {"slot": slot}, "admin member slot")
            address = re.fullmatch(r"127\.0\.0\.1:([1-9][0-9]{0,4})", member["admin_addr"])
            need(address is not None and int(address[1]) <= 65535, "invalid admin endpoint")
            ports.append(int(address[1]))
        need(len(set(ports)) == 3, "repeated admin endpoint")
        self._ports = tuple(ports)
        self._primary = [uint(owner["primary"], "invalid grid primary") for owner in grid["owners"]]
        need(len(self._primary) == PARTITIONS and set(self._primary) == {0, 1, 2}, "invalid grid owners")
        self.records = []
        self._expected = ZERO
        self._phases = ()
        self._pending_gets = None
        self._state = "identity"
        self._failed = False

    @property
    def foreign_issues(self):
        need(self._state == "finished" and not self._failed, "incomplete foreign-issue observation")
        return 0

    def _plan(self, phase):
        path = self._root / "i5-native" / f"128-{phase}" / "plan.json"
        need(not path.parent.is_symlink() and not path.parent.parent.is_symlink(), "linked I5 plan directory")
        try:
            plan = read(path)
        except (OSError, ValueError):
            raise ValueError(f"missing or invalid I5 plan for {phase}") from None
        same_fields(plan, {"route": "owner", "family": "read", "phase": phase, "payload_bytes": 128}, "I5 plan")
        same_fields(plan["placement"], {"primary": self._primary}, "I5 plan placement")
        rows = plan["slots"]
        from rv7_p3 import count_for
        count = count_for(phase, self._comparison) if self._comparison else MIN_SAMPLES
        need(isinstance(rows, list) and len(rows) == count, "incorrect I5 GET count")
        gets = [0, 0, 0]
        partitions = set()
        for ident, row in enumerate(rows):
            part = row["partitions"]
            need(isinstance(part, list) and len(part) == 1, "invalid I5 plan partition")
            partition = uint(part[0], "invalid I5 plan partition")
            need(partition < PARTITIONS, "invalid I5 plan partition")
            owner = self._primary[partition]
            same_fields(row, {"id": ident, "owner": owner, "endpoint": owner, "operation": "get"}, "I5 plan row")
            partitions.add(partition)
            gets[owner] += 1
        need(len(partitions) == PARTITIONS, "incomplete I5 preload plan")
        puts = tuple(self._primary.count(slot) for slot in range(3))
        return puts, tuple(gets)

    def _sample(self, record):
        sample = {"started_mono_ns": time.monotonic_ns(), "slots": []}
        record["samples"].append(sample)
        for slot, port in enumerate(self._ports):
            row = {"slot": slot}
            sample["slots"].append(row)
            try:
                metrics = _http_get(port, "/metrics", {})
                row["imap"] = _imap_counters(metrics)
                if self._mode is not None:
                    row["p3"] = _p3_counters(metrics)
                row["clients"] = _lifecycle(_http_get(port, CLIENT_PATH, READ_HEADERS))
            except ValueError as error:
                raise ValueError(f"slot {slot}: {error}") from None
        sample["finished_mono_ns"] = time.monotonic_ns()
        return sample["slots"]

    def _observe(self, record, closing, eligible_gets=ZERO):
        deadline = time.monotonic() + CLOSE_TIMEOUT
        prior_closed = set()
        while True:
            closed = set()
            for slot, row in enumerate(self._sample(record)):
                same_fields(row["imap"], dict(zip(IMAP_FIELDS, (self._expected[slot], 0, 0, 0))),
                            f"slot {slot} IMap")
                if self._mode is not None:
                    _check_p3(row["p3"], self._p3[slot], self._mode, eligible_gets[slot], slot,
                              sliding=bool(self._comparison and self._comparison["schema_version"] == 2))
                    self._p3[slot] = row["p3"]
                clients = row["clients"]
                if closing and clients["hc2"] == CLOSED:
                    closed.add(slot)
                expected = CLOSED if slot in closed else OPEN
                same_fields(clients["hc2"], expected, f"slot {slot} HC/2")
                same_fields(clients["total"], expected, f"slot {slot} client total")
                if "resp" in clients:
                    same_fields(clients["resp"], dict.fromkeys(CLIENT_FIELDS, 0), f"slot {slot} RESP")
            if not closing or len(closed) == 3:
                return
            need(prior_closed <= closed and time.monotonic() < deadline, "HC/2 disconnect not observed")
            # The serving thread may still be dropping its connection guard.
            prior_closed = closed
            time.sleep(0.05)

    def confirm_closed(self, record):
        need(not self._failed and self._state == "finished", "missing final disconnect")
        self._failed = True
        self._observe(record, True)
        self._failed = False

    def barrier(self, event):
        need(not self._failed and self._state != "finished", "invalid observation continuation")
        self._failed = True
        kind = event["event"]
        record = {"event": kind, "samples": []}
        delta = ZERO
        if kind == "identity" and self._state == "identity":
            self._state = "status"
        elif kind == "status" and self._state == "status":
            same_fields(event, {"label": "native-before", "slot": 2}, "idle boundary")
            record.update(label="native-before", slot=2)
            self._state = "preload_end"
        elif kind == "preload_end" and self._state == "preload_end":
            phase = event["phase"]
            phases = self._phases + (phase,)
            need(any(schedule[:len(phases)] == phases for schedule in self._schedules), "invalid I5 phase order")
            same_fields(event, {"confirmed": PARTITIONS}, "preload boundary")
            record["phase"] = phase
            delta, self._pending_gets = self._plan(phase)
            self._phases = phases
            self._state = "drained"
        elif kind == "drained" and self._state == "drained":
            same_fields(event, {"phase": self._phases[-1], "active": 0}, "drain boundary")
            record["phase"] = self._phases[-1]
            delta = self._pending_gets
            self._pending_gets = None
            self._state = "complete" if self._phases in self._schedules else "preload_end"
        elif kind == "complete" and self._state == "complete":
            self._state = "disconnected"
        elif kind == "disconnected" and self._state == "disconnected":
            self._state = "finished"
        else:
            raise ValueError("unexpected observation barrier")

        self._expected = tuple(previous + count for previous, count in zip(self._expected, delta))
        self.records.append(record)
        if kind != "disconnected":
            sdk = event.get("sdk")
            need(isinstance(sdk, list) and len(sdk) == 3, "missing slot SDK counters")
            record["sdk"] = [_counters(row, SDK_FIELDS, "SDK") for row in sdk]
        p3_drained = self._mode == "p3" and kind == "drained" and record["phase"] in LOADS[1:]
        self._observe(record, kind == "disconnected", delta if p3_drained else ZERO)
        for slot, row in enumerate(record.get("sdk", ())):
            total = self._expected[slot]
            same_fields(row, dict(zip(SDK_FIELDS, (total, total, 0, 0, 0, 0))), f"slot {slot} SDK")
        self._failed = False
