"""Stop and progression rules for the two Linux order variants.

Only next_dispatch reads operational inputs. Arithmetic on a hypothetical prefix
never creates a launch, a registration or an attempt receipt.
"""
import os
import re
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176e import s2_adapter as ap
from order176e import reader
from order176d import matrix as m
import sequence

MIB = 1 << 20
SECOND = 10**9
SHORT = dict(budget=ap.s2.original.base.pc.CALIBRATION_BUDGET, scratch=512*MIB)
ROLES = ("all", "F0", "F1")
CLOCKS = ("schedule", "sdk")
need = m.need


def number(n, floor=1):
    need(type(n) is int and n >= floor, "invalid count or time")
    return n


def forecast(two):
    need([r["position"] for r in two] == ["calibration-1-original", "calibration-1-cap4"],
         "two distinct, ordered calibrations required")
    peaks, timing = [], []
    for r in two:
        need(r["technical_result"] == "PASS" and r["status"] == "complete" and
             number(r["blocks_attempted"]) == 4, "incomplete calibration")
        elapsed = 24 * number(r["elapsed_ns"])
        drain = 24 * number(r["drain_ns"], 0)
        need(elapsed <= 600*SECOND and drain <= 30*SECOND, "forecast time or drain")
        timing.append(dict(position=r["position"], factor=24, elapsed_ns=elapsed, drain_ns=drain))
        peaks.append(dict(cell="e-linux-off", **{k: number(r["peaks"][k])
                                                 for k in ("raw", "temp", "persistent", "free", "mem")}))
    return sequence.forecast(peaks) | dict(timing=timing)


def space(p, envelope, observed, block):
    b = envelope["budget"]
    limits = m.boundaries(p, block) | dict(
        ext4=64*MIB + b["ext4_peak_bytes"] + b["drain_reserve_bytes"],
        tmpfs=512*MIB + envelope["scratch"], local=512*MIB + b["local_peak_bytes"])
    m.space(limits, observed)
    return limits


def tests(ranks):
    result = []
    for role in ROLES:
        for clock in CLOCKS:
            a = number(ranks["A"][role][clock])
            b = number(ranks["B"][role][clock])
            result.append(dict(role=role, clock=clock, a_ns=a, b_ns=b, passed=20*abs(b-a) <= a))
    return result


def decide(rows, prefix):
    """Pure analysis only. Prefix is ordered, including any technical failure as the last row."""
    failed, skipped, checks, controls = set(), [], [], []
    envelope = SHORT
    count, target, reason = 0, None, None
    for name, p in rows.items():
        phase = p["phase"]
        if phase == "aa" and p["variant"] in failed:
            skipped.append(name)
            continue
        if phase == "comparison" and (failed or len(checks) != 48 or not all(c["passed"] for c in checks)):
            reason = "comparison-closed"
            break
        if count == len(prefix):
            target = name
            break
        item = prefix[count]
        count += 1
        need(item["position"] == name, "duplicate, out-of-order or unregistered position")
        if item["technical_result"] != "PASS" or item["status"] != "complete" or \
                type(item["blocks_attempted"]) is not int or item["blocks_attempted"] != len(p["blocks"]):
            reason = "technical-stop"
            break
        b = envelope["budget"]
        if number(item["elapsed_ns"]) > b["max_seconds"]*SECOND or \
                number(item["drain_ns"], 0) > b["drain_seconds"]*SECOND or \
                number(item["peaks"]["raw"]) > b["local_peak_bytes"]//3 or \
                number(item["peaks"]["temp"]) > envelope["scratch"] or \
                number(item["peaks"]["persistent"]) > b["ext4_peak_bytes"] or \
                number(item["peaks"]["free"]) < 64*MIB or number(item["peaks"]["mem"]) < 512*MIB:
            reason = "resource-stop"
            break
        if phase == "calibration":
            controls.append(item)
            if len(controls) == 2:
                envelope = forecast(controls)
        elif phase == "aa":
            pairs = tests(item["p99_ns"])
            checks.extend(r | {"position": name} for r in pairs)
            if not all(r["passed"] for r in pairs):
                failed.add(p["variant"])
    need(count == len(prefix), "history continued after a stop")
    return dict(next_position=target, reason=reason or ("incomplete" if target else "sequence-ended"),
                stopped_orders=sorted(failed), skipped=skipped, checks=checks, envelope=envelope,
                execution_authorized=False, qualification=False)


def check_cleanup(folder, transfer):
    row = m.read(folder / "journal/journal-disposal.json")
    removed = row["private_tmpfs_removed"]
    need(row["journal_removed"] is True and row["attempt_id"] == transfer["key"] == folder.name
         and row["scope"] == transfer["scope"] and row["transfer_manifest_sha256"] == transfer["manifest_sha256"]
         and row["session"] == transfer["session"] and type(removed) is list and len(removed) == 2
         and removed[1] == "tmp" and re.fullmatch("od7-h4-private-marks-[a-zA-Z0-9]{6}", removed[0])
         and (folder / "journal/ssh.exit-code").read_text().strip() == "0", "missing or failed disposal")


def receive(folder, controller, frozen, pin, identity, transfer):
    """Recheck the sealed bytes, parsed position, S2 witnesses and cleanup before advancing."""
    data = folder / "archive/data"
    tar = folder / "archive/evidence.tar.gz"
    need(m.read(folder / "archive/verified-transfer.json") == transfer and
         m.sha(tar) == transfer["archive_sha256"] and
         transfer["key"] == folder.name == pin["position"] and
         pin["export_receipt_sha256"] == transfer["manifest_sha256"] == m.sha(data / "export-receipt.json")
         and all(transfer[k] == identity[k] for k in ("key", "scope", "session", "area", "byte_limit")),
         "unbound transfer")
    files = m.read(data / "export-receipt.json")["files"]
    need(len(files) == transfer["files_checked"] and identity["area"] == "attempts"
         and sum(number(entry["bytes"], 0) for entry in files.values()) <= identity["byte_limit"]
         and all(controller.export_allowed("attempts", name) for name in files), "unregistered export")
    ap.export.check_order_receipts(data)
    outcome = reader.position(data, pin, frozen)
    need(outcome["reader_validated"] is True and outcome["qualification"] is False
         and outcome["technical_result"] == "PASS" and outcome["final_boundary_accepted"] is True
         and outcome["first_execution_error"] is None, "refused or incomplete attempt")
    witness = ap.s2.check_s2(folder)
    need(witness["result"] == "PASS" and witness["archive_sha256"] == transfer["archive_sha256"]
         and witness["export_sha256"] == transfer["manifest_sha256"], "S2 evidence missing")
    check_cleanup(folder, transfer)
    return outcome | dict(s2_id=witness["s2_id"])


def durable(path, value):
    with path.open("xb") as file:
        file.write(ap.raw(value))
        file.flush()
        os.fsync(file.fileno())


def next_dispatch(adapter, frozen, controller, request, ledger, past, space_reading):
    """Construct a single dispatch after external approval. Any error leaves the issue ledger closed.

    past contains the transfer records and reader pins obtained by the outer controller,
    not callers' p99 summaries. A dangling issue cannot be retried or skipped.
    """
    need(ap.OWNER_PIN is not None and controller.E_AUTHORITY_SHA == ap.OWNER_PIN
         and adapter.protocol == controller.PRIME_SHA and adapter.dependencies == ap.pins(), "unissued package")
    controller.e_authority(request)
    need(controller.E_REG_SHA == ap.digest(adapter.registration)
         and m.catalog(frozen) == adapter.rows, "registration changed")
    need({p.name for p in ledger.iterdir()} == {entry["folder"].name + ".json" for entry in past},
         "pending issue or missing history")
    prefix = []
    identities = set()
    for entry in past:
        pin, folder = entry["pin"], entry["folder"]
        name = folder.name
        marker = m.read(ledger / (name + ".json"))
        spec = m.read(folder / "archive/data/attempt-receipt.json")["attempt"]
        need(pin["stage_registration_sha256"] == marker["stage_registration_sha256"]
             and pin["reference_sha256"] == marker["reference_sha256"] == spec["reference_sha256"]
             and pin["authority_sha256"] == marker["authority_sha256"] == ap.OWNER_PIN
             and pin["registration_sha256"] == marker["registration_sha256"] == controller.E_REG_SHA
             and pin["build_receipt_sha256"] == ap.digest(adapter.build)
             and marker["scope"] == entry["identity"]["scope"] and marker["position"] == name
             and marker["protocol_sha256"] == spec["protocol_sha256"] == adapter.protocol
             and entry["identity"]["session"] == adapter.build["session"], "history identity")
        result = receive(controller=controller, frozen=frozen, **entry)
        need(result["s2_id"] not in identities, "reused S2 identity")
        identities.add(result["s2_id"])
        prefix.append(result)
    decision = decide(adapter.rows, prefix)
    spec = request["attempt"]
    name = spec["attempt_id"]
    need(name == decision["next_position"] and request["build"] == adapter.build and
         request["scope"] == controller.REPEAT_SCOPE and request["budget"] == decision["envelope"]["budget"]
         and controller.REPEAT_SCRATCH == decision["envelope"]["scratch"], "not the admissible next position")
    controller.prime_inputs(spec, request["scope"], adapter.build)
    space(adapter.rows[name], decision["envelope"], space_reading, 0)
    dispatch = dict(position=name, scope=request["scope"], authority_sha256=ap.OWNER_PIN,
                    reference_sha256=spec["reference_sha256"], stage_registration_sha256=request["registration_sha256"],
                    registration_sha256=controller.E_REG_SHA, protocol_sha256=adapter.protocol)
    packet = request | dict(order176e_dispatch=dispatch)
    controller.e_dispatch(packet)
    durable(ledger / (name + ".json"), dispatch)
    return packet
