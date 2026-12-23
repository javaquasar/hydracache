"""Primary synthetic receipts for the §212 binding and its refusal paths."""

from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import binding212 as binding
import d1_211 as d1
from i5_common import json_bytes
from i5_examples import phase_artifacts
from i5_native import keys_for, plan_slots
from test_d1_211 import primary
from test_read_grid import seed_grid, seed_phase


MODEL_SAMPLES = 300
MACHINE, BOOT = "4" * 64, "5" * 64
SCRATCH_PARENT = Path(tempfile.gettempdir())


@contextmanager
def model_d1():
    # Keep the original readers, allocation arithmetic, roles and order; scale only the test data.
    with patch.multiple(d1, SAMPLES=4, CALIBRATION=5, WARMUP=2, PAIRS=2):
        yield


def write_campaign(campaign, build_dir, *, machine=MACHINE, boot=BOOT, tag="local212",
                   started=100_000):
    campaign.mkdir()
    build_dir.mkdir()
    binaries = {}
    sources = {path.as_posix(): "1" * 64 for path in d1.CANDIDATE_FILES}
    for role in d1.ROLES:
        source = f"/model/{tag}/{role}-source"
        binary = build_dir / role
        binary.write_bytes(f"{tag}:{role}".encode())
        log = build_dir / f"{role}-build.jsonl"
        artifact = {
            "reason": "compiler-artifact", "executable": f"{source}/release/od7_d1_211",
            "target": {"name": d1.HARNESS.stem, "src_path": str(Path(source) / d1.HARNESS)},
            "profile": {"test": True, "debug_assertions": False, "opt_level": "3"},
        }
        log.write_bytes(d1.byte_json(artifact) + d1.byte_json({"reason": "build-finished", "success": True}))
        binaries[role] = dict(source=source, sha256=d1.sha(binary), cargo_log_sha256=d1.sha(log),
                              lock_sha256=d1.B74_LOCK if role == "b74" else sources["Cargo.lock"])
    build = build_dir / "build.json"
    d1.put(build, dict(schema_version=2, b74_commit=d1.B74, b74_tree=d1.B74_TREE, binaries=binaries,
                       candidate_sources=sources, harness_sha256=sources[d1.HARNESS.as_posix()],
                       frozen_unix_ns=started - 2))
    plan = dict(schema_version=2, method=d1.method(), scope="local_control", release_eligible=False,
                build_sha256=d1.sha(build), binaries={role: row["sha256"] for role, row in binaries.items()},
                contract_sha256=d1.sha(d1.ROOT / d1.STATISTICS), cpu=7, prepared_unix_ns=started - 1,
                machine_id_sha256=machine, boot_id_sha256=boot)
    d1.put(campaign / "plan.json", plan)
    plan_pin = d1.sha(campaign / "plan.json")
    origin = f"/model/{tag}/d1-build"
    d1.put(campaign / "started.json", dict(plan_sha256=plan_pin, start_unix_ns=started, build_directory=origin))
    receipts = {}
    next_start = started

    def arm(rel, role, size, rate, count):
        nonlocal next_start
        index = len(receipts)
        pid = 60 + index
        raw = primary(pid, size, rate, count)
        if rel.startswith("primary/"):
            delta = binding.KEYS.index(rel.split("/")[1])
            for row in raw["rows"]:
                row[2] += delta
        folder = campaign / rel
        folder.mkdir(parents=True)
        d1.put(folder / "rows.json", raw)
        (folder / "stdout.log").write_bytes(b"synthetic exercise")
        start = next_start
        finish = start + raw["wall_ns"] + raw["warmup_ns"] + 1
        next_start = finish + 1
        receipt = dict(role=role, binary_sha256=plan["binaries"][role], cpu=7, pid=pid, payload_bytes=size,
                       command=d1.command_for(7, f"{origin}/{role}"), samples=count, warmup=d1.WARMUP,
                       offered_ops_per_sec=rate, start_unix_ns=start, end_unix_ns=finish,
                       child_cpu_ns=[400, 500], background_cpu_ticks=[[1, 2], [10, 12]], exit_code=0,
                       rows_sha256=d1.sha(folder / "rows.json"), stdout_sha256=d1.sha(folder / "stdout.log"))
        metrics, spans = d1.derive(raw, receipt, size, rate, count)
        receipt.update(metrics)
        d1.put(folder / "receipt.json", receipt)
        receipts[rel] = d1.sha(folder / "receipt.json")
        return receipt, spans

    cells = d1.collect(arm)
    final = campaign / "completed.json"
    d1.put(final, dict(schema_version=2, plan_sha256=plan_pin, started_sha256=d1.sha(campaign / "started.json"),
                      receipts=receipts, observations=cells, end_unix_ns=next_start))
    return d1.sha(final)


def write_get(process, reg, key, origin, *, pin=None, reference=None, rate=None, target=None,
              duration=None, level=1, count=MODEL_SAMPLES):
    size, label = key.split("-", 1)
    folder = process / "i5-native" / key
    folder.mkdir(parents=True)
    raw = phase_artifacts(reg, int(size), label, origin, rate=rate, target=target,
                          duration=duration, level=level, count=count)
    for name in ("plan", "phase", "placement-after"):
        (folder / f"{name}.json").write_bytes(json_bytes(raw[name]))
    if pin is not None:
        raw["admission"]["binding"] = dict(registration_sha256=pin, d1_role="L", d1_reference=reference,
                                           phase_sha256=d1.sha(folder / "phase.json"))
    d1.put(folder / "admission.json", raw["admission"])
    return origin + raw["phase"]["measurement"]["ledger"]["elapsed_ns"]


def seal(process):
    manifest = process / "manifest.json"
    manifest.write_bytes(d1.byte_json(binding.inventory(process)))
    return d1.sha(manifest)


def seed_registration(process, from_ms, expires_ms):
    seed_grid(process)
    original = process / "private" / "r9-registration.json"
    reg = binding.grid.read(original)
    reg.update(not_before_unix_ms=from_ms, expires_unix_ms=expires_ms)
    original.write_bytes(json_bytes(reg))
    digest = binding.grid.digest(binding.grid.canonical(reg))
    path = process / "grid.json"
    topo = binding.grid.read(path)
    topo.update(not_before_unix_ms=from_ms, expires_unix_ms=expires_ms, registration_sha256=digest)
    ids = []
    for member in topo["members"]:
        identity = member["s2_listener"]
        identity["registration_sha256"] = digest
        ids.append(identity)
        for folder in ("listeners", "results"):
            (process / folder / f"ready-{identity['slot']}.json").write_bytes(json_bytes(identity))
    path.write_bytes(json_bytes(topo))
    return topo, ids


def group_registration(process, campaign, build_dir, completed_pin, topo, mono, counts, ladder_counts, end):
    plan = d1.read_pin(campaign / "plan.json", d1.sha(campaign / "plan.json"))
    report = d1.inspect_campaign(campaign, build_dir, completed_pin)
    clock = dict(mono_ns=mono, unix_ns=topo["not_before_unix_ms"] * 1_000_000)
    machine = dict(machine_id_sha256=plan["machine_id_sha256"], boot_id_sha256=plan["boot_id_sha256"])
    registration = dict(schema_version=1, scope=binding.SCOPE, release_eligible=False, operation="get",
                        route="owner", candidate="E", r9_registration_sha256=topo["registration_sha256"],
                        executable_sha256=topo["build_sha256"], clock=clock, **machine,
                        registered_unix_ns=clock["unix_ns"],
                        samples_per_key=counts, samples_per_ladder=ladder_counts,
                        d1={**report["source"], "binaries": plan["binaries"]})
    d1.put(process / "binding.json", registration)
    pin = d1.sha(process / "binding.json")
    d1.put(process / "machine.json", dict(clock=clock, **machine))
    d1.put(process / "end.json", end)
    _, _, placement, _ = binding._clock(process, registration, registration["executable_sha256"])
    native_reg = dict(registration_id=registration["r9_registration_sha256"], placement=placement, seed=d1.SEED)
    return pin, report, native_reg


def _write_ladder_level(process, native_reg, key, level, origin, finish, count, decision):
    duration = finish - origin
    written = write_get(process, native_reg, key, origin, duration=duration, level=level, count=count)
    if written != finish:
        raise ValueError("ladder fixture does not span the planned interval")
    d1.put(process / "i5-native" / key / "level.json",
           dict(workers=level, planned=count, released=count, admitted=count, completed=count,
                failures=0, service_elapsed_ns=duration, peak_active=1, started_ns=origin,
                ended_ns=finish, ops_per_sec=count * d1.SECOND / duration, decision=decision))


def _write_accepted_ladder(process, native_reg, size, level, saturation):
    d1.put(process / "i5-native" / f"{size}-saturation.json",
           dict(profile=dict(run_id=native_reg["registration_id"], payload_bytes=size, seed=d1.SEED,
                             placement=native_reg["placement"]), workers=level, ops_per_sec=saturation))


def write_ladder(process, native_reg, size, origin, saturation, count):
    duration = count * d1.SECOND // saturation
    for level, decision in ((1, "continue"), (2, "below_gain")):
        finish = origin + duration
        _write_ladder_level(process, native_reg, f"{size}-saturation-{level}", level, origin, finish, count, decision)
        origin = finish + 100_000_000
    _write_accepted_ladder(process, native_reg, size, 1, count * d1.SECOND / duration)
    return origin


def write_group(process, campaign, build_dir, completed_pin, *, stopped=False, count=MODEL_SAMPLES,
                saturation=100_000):
    process.mkdir()
    completed = d1.read_pin(campaign / "completed.json", completed_pin)
    start_ms = completed["end_unix_ns"] // 1_000_000 + 1
    topo, identities = seed_registration(process, start_ms, start_ms + 900_000)
    end = dict(status="stopped" if stopped else "complete", reason="disabled" if stopped else None,
               finished_mono_ns=(170 if stopped else 780) * d1.SECOND)
    pin, report, native_reg = group_registration(process, campaign, build_dir, completed_pin, topo, 0,
                                                dict.fromkeys(binding.KEYS, count),
                                                dict.fromkeys(map(str, d1.SIZES), count), end)
    origin = 100_000_000
    for size in (d1.SIZES[:1] if stopped else d1.SIZES):
        origin = write_ladder(process, native_reg, size, origin, saturation, count)
        loads = ("inflight_1",) if stopped else d1.LOADS
        for load in loads:
            key = f"{size}-{load}"
            frac = binding.FRACTIONS.get(load)
            finish = write_get(process, native_reg, key, origin, pin=pin,
                               reference=report["cells"][key]["reference"], target=1500,
                               rate=float(saturation * frac) if frac else None,
                               level=binding.ACTIVE_LIMIT if frac else 1, count=count)
            origin = finish + 100_000_000
    windows = binding.WINDOWS[:2] if stopped else binding.WINDOWS
    for index, label in enumerate(windows):
        for stage in range(3):
            sequence = index * 3 + stage
            seed_phase(process, identities, sequence, label, stopped=stopped and index == 1 and stage == 2)
    # Leave all native GET traffic before the first probe publication for any model sample count.
    shift = max(0, origin - d1.SECOND)
    if shift:
        for sequence in range(3 * len(windows)):
            for path, fields in (
                (process / f"index-{sequence}.json", ("published_ns",)),
                (process / "commands" / f"{sequence}.json", ("start_ns",)),
                *((process / "results" / f"{sequence}-{slot}.json",
                   ("start_ns", "bridge_before_ns", "bridge_after_ns", "finish_ns")) for slot in range(3)),
            ):
                row = binding.grid.read(path)
                for field in fields:
                    row[field] += shift
                path.write_bytes(json_bytes(row))
        end["finished_mono_ns"] += shift
        (process / "end.json").write_bytes(json_bytes(end))
    return pin, seal(process)


def export_controller_get(process, reg, pin, reference, key, event, rate):
    """Translate the controller's primary GETs to the historical owner's ledger."""
    origin = event["start_ns"] + 2 * d1.SECOND
    boundary = origin + 30 * d1.SECOND
    attempts, releases, reaps, events = [], [], [], []
    selected = [row for row in event["body"]["attempts"] if origin <= row[1] < boundary]
    size, label = key.split("-", 1)
    profile = dict(run_id=reg["registration_id"], seed=d1.SEED, payload_bytes=int(size), placement=reg["placement"])
    slots = list(plan_slots(reg["placement"]["primary"], len(selected)))
    peak = 1
    for slot, (source_id, scheduled, permit, reply, done, outcome) in zip(slots, selected):
        assert outcome == "ok"
        ident, owner = slot["id"], slot["owner"]
        attempts.append(dict(id=ident, source_id=source_id, owner_slot=owner, endpoint_slot=owner, issue=None, restore=None,
                             scheduled_ns=scheduled - origin, released_ns=permit - origin, permit_ns=permit - origin,
                             done_ns=done - origin,
                             primary=dict(start_ns=permit - origin, reply_ns=reply - origin, issue=None)))
        release = dict(id=ident, decision_ns=scheduled - origin, wake_kind="closed", wake_ns=None)
        if rate:
            release.update(wake_kind="slept", decision_ns=max(0, scheduled - origin - 1), wake_ns=scheduled - origin,
                           deadline_mono_ns=scheduled, producer_release_mono_ns=scheduled, wake_mono_ns=scheduled,
                           decision_mono_ns=scheduled - 1, producer_release_ns=scheduled - origin,
                           ticket_receive_ns=permit - origin)
        reap = dict(id=ident, reaped_ns=done - origin)
        releases.append(release)
        reaps.append(reap)
        events.extend(((permit, 1, release), (done, 0, reap)))
    for sequence, (_, _, row) in enumerate(sorted(events, key=lambda event: event[:2])):
        row["sequence"] = sequence
    lead = 20_000_000 if rate else 0
    timer = dict(ticket_capacity=100, producer_terminal="completed", error=None,
                 thread=dict(tid=197, affinity=[8], entered_mono_ns=origin - lead, stopped_mono_ns=boundary)) if rate else None
    plan = dict(family="read", route="owner", **{k: profile[k] for k in ("payload_bytes", "seed", "placement")},
                phase=label, keys=keys_for(int(size), label), slots=slots)
    folder = process / "i5-native" / key
    folder.mkdir()
    (folder / "plan.json").write_bytes(json_bytes(plan))
    plan_sha = d1.sha(folder / "plan.json")
    (folder / "placement-after.json").write_bytes(json_bytes(reg["placement"]))
    d1.put(folder / "phase.json", dict(
        schema_version=1, profile=profile, plan_sha256=plan_sha, mode="linux_absolute" if rate else "closed",
        in_flight_limit=binding.ACTIVE_LIMIT if rate else 1, offered_ops_per_sec=rate,
        measurement=dict(clock=dict(start_mono_ns=origin, bridge_before_ns=origin - lead,
                                    bridge_after_ns=origin - lead, start_lead_ns=lead),
                         timer=timer, stop_reason=None,
                         ledger=dict(planned=len(slots), elapsed_ns=event["body"]["drain"]["observed_ns"] - origin,
                                     first_failure_id=None, attempts=attempts, peak_active=peak),
                         dispatch=dict(releases=releases, reaps=reaps, window_end_ns=boundary - origin,
                                       active_at_window_end=sum(row[4] > boundary for row in selected)))))
    d1.put(folder / "admission.json", dict(profile=profile, plan_sha256=plan_sha, placement=reg["placement"],
                                          preload_operations=271, binding=dict(registration_sha256=pin, d1_role="L",
                                          d1_reference=reference, phase_sha256=d1.sha(folder / "phase.json"))))


def export_controller_probes(process, events, identities):
    for event in events:
        label, _, stage = event["label"].partition("/")
        if stage not in binding.grid.STAGES:
            continue
        if label != "idle":
            label += "-on"
        origin, body = event["start_ns"], event["body"]
        sequence = body["run"] - 1
        d1.put(process / "commands" / f"{sequence}.json",
               dict(run=body["run"], stage=stage, loaded=body["loaded"], start_ns=origin))
        d1.put(process / f"index-{sequence}.json", dict(label=label, published_ns=origin - 1))
        samples = [[], [], []]
        for ident, src, dst, planned, sent, received, req, resp, issue in body["probes"]:
            samples[src].append(dict(id=ident, planned_ns=planned - origin, sent_ns=sent - origin,
                                     received_ns=received - origin, request=list(bytes.fromhex(req)),
                                     response=list(bytes.fromhex(resp)), issue=issue, **{"from": src, "to": dst}))
        for slot, identity in enumerate(identities):
            d1.put(process / "results" / f"{sequence}-{slot}.json",
                   dict(identity, sequence=sequence, start_ns=origin, bridge_before_ns=origin,
                        bridge_after_ns=origin, finish_ns=body["drain"]["observed_ns"],
                        series=dict(stage=stage, run=body["run"], loaded=body["loaded"], stopped=None,
                                    samples=samples[slot])))


def write_controller_group(process, campaign, build_dir, completed_pin):
    """Export a complete clock212 receipt through the §188/§189 input formats."""
    import clock212

    process.mkdir()
    valid = clock212.example_registration()
    completed = d1.read_pin(campaign / "completed.json", completed_pin)
    start_ms = completed["end_unix_ns"] // 1_000_000 + 1
    topo, identities = seed_registration(
        process, start_ms, start_ms + (valid["expires_ns"] - valid["valid_from_ns"]) // 1_000_000)
    plan = d1.decode((campaign / "plan.json").read_bytes())
    registration = clock212.example_registration(
        registration_sha256=topo["registration_sha256"], executable_sha256=topo["build_sha256"],
        machine_id_sha256=plan["machine_id_sha256"], boot_id_sha256=plan["boot_id_sha256"],
        roster=[{**alias, "certificate_sha256": member["tls_leaf_sha256"], "pid": member["pid"]}
                for alias, member in zip(valid["roster"], topo["members"], strict=True)])
    receipt = clock212.model(registration)
    cycle = clock212.verify(receipt, registration)
    if cycle["status"] != "complete":
        raise ValueError(f"virtual controller stopped: {cycle['reason']}")
    counts = {key: cell["get"]["successful"] for key, cell in cycle["cells"].items()}
    end = dict(status=cycle["status"], reason=cycle["reason"], finished_mono_ns=receipt["events"][-1]["observed_ns"])
    events = {event["label"]: event for event in receipt["events"]}
    ladder_counts = {str(size): events[f"ladder/read-{size}"]["body"][0][3] for size in d1.SIZES}
    pin, report, native_reg = group_registration(process, campaign, build_dir, completed_pin,
                                                topo, valid["valid_from_ns"], counts, ladder_counts, end)
    for size in d1.SIZES:
        rows = events[f"ladder/read-{size}"]["body"]
        for row, decision in zip(rows, ("continue", "continue", "below_gain"), strict=True):
            level, start, finish, samples, _, _ = row
            _write_ladder_level(process, native_reg, f"{size}-saturation-{level}", level,
                                start, finish, samples, decision)
        _, start, finish, samples, _, _ = rows[1]
        saturation = samples * d1.SECOND / (finish - start)
        _write_accepted_ladder(process, native_reg, size, 2, saturation)
        for key in (key for key in binding.KEYS if key.startswith(f"{size}-")):
            frac = binding.FRACTIONS.get(key.split("-", 1)[1])
            event = events[f"read-{key}/get"]
            export_controller_get(process, native_reg, pin, report["cells"][key]["reference"], key,
                                  event, float(saturation * frac) if frac else None)
    export_controller_probes(process, receipt["events"], identities)
    return pin, seal(process), receipt, registration


class BindingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix=".test-binding212-", dir=SCRATCH_PARENT)
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name)
        cls.campaign, cls.build, cls.process = (cls.root / name for name in ("campaign", "build", "process"))
        with model_d1():
            cls.completed = write_campaign(cls.campaign, cls.build)
            cls.registration, cls.manifest = write_group(cls.process, cls.campaign, cls.build, cls.completed)

    def inspect(self, *, campaign=None, build=None, process=None, registration=None, manifest=None):
        with model_d1(), patch.object(binding, "MIN_SAMPLES", MODEL_SAMPLES):
            return binding.inspect_binding(
                campaign or self.campaign, build or self.build, process or self.process,
                registration_sha256=registration or self.registration, manifest_sha256=manifest or self.manifest)

    def changed(self, path, mutate, reason, *, refreeze=True, repin=False):
        raw = path.read_bytes()
        row = d1.decode(raw)
        mutate(row)
        path.write_bytes(d1.byte_json(row))
        try:
            manifest = seal(self.process) if refreeze else self.manifest
            registration = d1.sha(self.process / "binding.json") if repin else self.registration
            with self.assertRaisesRegex(ValueError, reason):
                self.inspect(manifest=manifest, registration=registration)
        finally:
            path.write_bytes(raw)
            if refreeze:
                self.assertEqual(seal(self.process), self.manifest)

    def test_six_l_rows_and_all_r9_windows_remain_local(self):
        report = self.inspect()
        self.assertEqual(report["status"], "complete")
        self.assertTrue(report["r9_complete"])
        self.assertEqual(report["r9_canonical"]["rank"], 9902)
        self.assertFalse(report["release_eligible"])
        self.assertEqual(tuple(report["cells"]), binding.KEYS)
        for index, (key, cell) in enumerate(report["cells"].items()):
            with self.subTest(key=key):
                self.assertEqual(cell["d1_reference"]["cell"], key)
                self.assertEqual((cell["d1_p99_ns"], cell["d1_samples"], cell["d1_rank"]), (400 + index, 8, 8))
                self.assertEqual((cell["get"]["p99_ns"], cell["get"]["successful"], cell["get"]["rank"]),
                                 (1490, MODEL_SAMPLES, 297))
                self.assertEqual(cell["r9_idle"]["p99_ns"], 14901)
                self.assertEqual(cell["r9_loaded"]["p99_ns"], 14901)
                self.assertTrue(all(cell[field] is None for field in ("local_p99_ns", "budget_ns", "margin_ns", "verdict")))
        self.assertEqual(report["secondary_c1"]["128"]["observed_p99_ns"], 400)

    def test_older_independent_campaign_and_foreign_build_are_refused(self):
        foreign, other_build = self.root / "foreign", self.root / "other-build"
        with model_d1():
            write_campaign(foreign, other_build, started=50_000, tag="independent")
        with self.assertRaisesRegex(ValueError, "hash mismatch for completed.json"):
            self.inspect(campaign=foreign, build=other_build)
        with self.assertRaisesRegex(ValueError, "hash mismatch for build.json"):
            self.inspect(build=other_build)

    def test_version_one_and_d1_substitutions(self):
        with tempfile.TemporaryDirectory(prefix=".test-archived212-", dir=SCRATCH_PARENT) as old:
            d1.put(Path(old) / "completed.json", dict(schema_version=1))
            self.changed(self.process / "binding.json", lambda row: row["d1"].update(build_sha256="7" * 64),
                         "D1 plan, source, role or build mismatch", repin=True)
            bad = d1.sha(Path(old) / "completed.json")
            with self.assertRaisesRegex(ValueError, "D1 v2 allocation"):
                binding._campaign(Path(old), self.build, dict(d1=dict(completed_sha256=bad)))
        path = self.process / "i5-native" / "128-util_50" / "admission.json"
        other = self.process / "i5-native" / "128-inflight_1" / "admission.json"
        c1 = d1.decode(other.read_bytes())["binding"]["d1_reference"]
        self.changed(path, lambda row: row["binding"].update(d1_reference=c1), "D1 L reference")
        self.changed(other, lambda row: row["binding"].update(d1_role="C1"), "D1 L reference")
        self.changed(path, lambda row: row["binding"].update(registration_sha256="f" * 64), "D1 L reference")

    def test_pins_time_and_sources(self):
        paths = [
            ("machine.json", lambda row: row.update(boot_id_sha256="8" * 64), "machine, boot or clock", True, False),
            ("binding.json", lambda row: row.update(registered_unix_ns=1), "D1 must finish", True, True),
            ("end.json", lambda row: row.update(finished_mono_ns=900_000_000_000), "outside registration", True, False),
            ("end.json", lambda row: row.update(finished_mono_ns=650_000_000_000), "outside registration", True, False),
            ("binding.json", lambda row: row.update(executable_sha256="9" * 64), "E registration", True, True),
            ("index-3.json", lambda row: row.update(label="write-other"), "window label|out-of-order R9 window", True, False),
            ("grid.json", lambda row: row.update(epoch=2), "substituted process evidence", False, False),
        ]
        for name, mutate, reason, refreeze, repin in paths:
            with self.subTest(name=name, reason=reason):
                self.changed(self.process / name, mutate, reason, refreeze=refreeze, repin=repin)

    def changed_get(self, key, change, reason):
        path = self.process / "i5-native" / key / "phase.json"
        admission = path.with_name("admission.json")
        before = (path.read_bytes(), admission.read_bytes())
        phase = d1.decode(before[0])
        change(phase["measurement"])
        path.write_bytes(d1.byte_json(phase))
        row = d1.decode(before[1])
        row["binding"]["phase_sha256"] = d1.sha(path)
        admission.write_bytes(d1.byte_json(row))
        try:
            with self.assertRaisesRegex(ValueError, reason):
                self.inspect(manifest=seal(self.process))
        finally:
            path.write_bytes(before[0])
            admission.write_bytes(before[1])
            self.assertEqual(seal(self.process), self.manifest)

    def test_get_slot_and_r9_probe_rows_are_recounted(self):
        self.changed_get("128-inflight_1", lambda row: row["ledger"]["attempts"][1].update(id=0), "GET Id")
        self.changed_get("4096-util_80", lambda row: row["ledger"].update(elapsed_ns=10 * d1.SECOND),
                         "native GET overlaps R9")
        self.changed(self.process / "results" / "2-0.json",
                     lambda row: row["series"]["samples"][0]["response"].__setitem__(27, 0), "probe response")

    def test_ladder_and_r8_thread_are_bounded_by_own_receipts(self):
        def shift(row):
            clock = row["measurement"]["clock"]
            for key in ("start_mono_ns", "bridge_before_ns", "bridge_after_ns"):
                clock[key] += 1

        self.changed(self.process / "i5-native" / "128-saturation-1" / "phase.json",
                     shift, "GET ladder phase outside its rung interval")
        self.changed_get("128-util_50",
                         lambda row: row["timer"]["thread"].update(stopped_mono_ns=890 * d1.SECOND),
                         "receipt or drain outside registration")
        self.changed_get("128-util_50",
                         lambda row: row["timer"]["thread"].update(stopped_mono_ns=5 * d1.SECOND),
                         "R8 timer outside its own GET window")
    def test_stopped_prefix_keeps_only_verified_get_and_preserves_interruption(self):
        process = self.root / "stopped"
        with model_d1():
            pin, manifest = write_group(process, self.campaign, self.build, self.completed, stopped=True)
        report = self.inspect(process=process, registration=pin, manifest=manifest)
        self.assertEqual(report["status"], "stopped")
        self.assertFalse(report["r9_complete"])
        self.assertEqual(report["interruption"]["confirmed_ids"], list(range(42)))
        self.assertEqual(list(report["cells"]), ["128-inflight_1"])
        self.assertIn("stopped_group", report["cells"]["128-inflight_1"]["withheld"])
        self.assertIsNone(report["cells"]["128-inflight_1"]["r9_loaded"])

    def test_controller_and_archived_readers_recount_the_same_primary_gets_and_probes(self):
        import clock212

        process = self.root / "controller"
        with model_d1():
            pin, manifest, receipt, registration = write_controller_group(process, self.campaign, self.build,
                                                                         self.completed)
        cycle = clock212.verify(receipt, registration)
        result = self.inspect(process=process, registration=pin, manifest=manifest)
        binding.match_cycle(result, cycle)
        binding.match_primary(result, receipt)
        for event in receipt["events"]:
            if event["label"] == "read-128-inflight_1/get":
                row = next(row for row in event["body"]["attempts"] if row[1] >= cycle["cells"]["128-inflight_1"]["start_ns"])
                row[3] += 1
                binding.match_cycle(result, clock212.verify(receipt, registration))
                with self.assertRaisesRegex(ValueError, "primary GET disagrees"):
                    binding.match_primary(result, receipt)
                row[3] -= 1
            if event["label"] == "idle/measurement":
                row = event["body"]["probes"][1]
                row[4] += 1
                row[5] += 1
                binding.match_cycle(result, clock212.verify(receipt, registration))
                with self.assertRaisesRegex(ValueError, "primary R9 disagrees"):
                    binding.match_primary(result, receipt)
                row[4] -= 1
                row[5] -= 1
        with self.assertRaisesRegex(ValueError, "virtual controller binding"):
            binding.match_cycle(result, {**cycle, "registration_sha256": "f" * 64})
        cycle["cells"][binding.KEYS[-1]]["get"]["p99_ns"] += 1
        with self.assertRaisesRegex(ValueError, "virtual controller GET"):
            binding.match_cycle(result, cycle)


if __name__ == "__main__":
    unittest.main()
