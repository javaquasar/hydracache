"""Materialize the pinned §177a algorithms in a fresh directory, for short C4 only."""
import hashlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = HERE.parent / "c4_177a"
PINS = {
    "native.py": "556aa5ec610e90b2d30a4678540b4048d3229e6f75eb45b2333d3d4357c371db",
    "journal.py": "3fca2e37daa28edd564e6fb8996b0dc028ab91648c091bd8463b8c7e35342808",
    "adapter.py": "e3cd03d2c8d06a75375be4a3e3ea3fa29ac0c97dd947cf6deca0e5c6ce3c80c7",
}


def source(name):
    data = (BASE / name).read_bytes()
    if hashlib.sha256(data).hexdigest() != PINS[name]:
        raise ValueError(f"unreviewed §177a template {name}")
    return data.decode("utf8")


def change(text, pairs):
    for old, new in pairs:
        if text.count(old) != 1:
            raise ValueError(f"template mismatch {old!r}")
        text = text.replace(old, new)
    return text


def journal():
    return change(source("journal.py"), [
        ("Exclusive local journal for the 12 §177 C4 positions.", "Exclusive journal for four short C4 positions."),
        ("rows = roster()", "rows = roster()[:4]"),
        ("requires all 12 ordered requests", "requires four short requests"),
        ('req.get("local_only") is True and req.get("stand_authorized") is False,',
         '''req.get("local_only") is False and req.get("stand_authorized") is True
                 and req.get("qualification") is False and req.get("runtime") == "s2-c4-short"
                 and req.get("stop_at") == "never" and req.get("row") == asdict(row)
                 and req.get("network_evidence") == "private_lo_tc" and req.get("profile") == "P"
                 and key == digest(json_bytes({k:v for k,v in req.items() if k != "key"})),'''),
        ("issuance requires local-only authorization flags", "invalid short C4 registration"),
        ("schema=1, local_only=True, stand_authorized=False, positions=registry",
         "schema=2, local_only=False, stand_authorized=True, full=False, qualification=False, positions=registry"),
        ("confirmations, previous = _resume(ledger, through, validate)",
         '''confirmations, previous = _resume(ledger, through, validate)
            _require(through <= len(confirmations)+1, "one fresh position per decision")
            _require(not any(refusals.iterdir()), "a refused series cannot advance")'''),
    ])


def engine():
    # The Linux worker receives no deployment credentials, CLI or full-run branch.
    text = source("native.py")
    run = text[text.index("def sample("):]
    run = change(run, [
        ("    free = shutil.disk_usage(work).free", """    remaining = shutil.disk_usage(PLACING.parent).free
    DISK.append([begin, time.monotonic_ns(), remaining])
    need(remaining >= 64 << 20, "protected binary volume")
    free = shutil.disk_usage(work).free"""),
        ('save(out / "resources.json", dict(samples=observed,', 'save(out / "resources.json", dict(binary_space=DISK, samples=observed,'),
        ('req["runtime"] == "s2-loopback"', 'req["runtime"] == "s2-c4-short"'),
        ('req["local_only"] is True and req["stand_authorized"] is False',
         'req["local_only"] is False and req["stand_authorized"] is True and network is not None'),
        ("no external runtime", "invalid short C4 worker"),
        ('    save(work / "issue.json", req)', '''    auth = work.parents[1] / "authorization.json"
    need(sha(auth) == req["inputs"]["authorization"], "authorization changed")
    policy = read(auth)
    need(policy["campaign"] == req["campaign"] and policy["scope"] == "calibration-only"
         and policy["order"] == list(ROWS) and policy["lane"] in ("local","stand")
         and policy["full"] is policy["qualification"] is False
         and (req["stop_at"] == "never" or (policy["lane"] == "local" and req["stop_at"] in ("warmup","measurement"))),
         "calibration scope")
    shutil.copyfile(auth, work / "authorization.json")
    save(work / "issue.json", req)'''),
        ('    args = ["taskset"', '''    env["HC_C4_AUTHORIZATION_SHA256"] = sha(work / "authorization.json")
    if req["stop_at"] != "never":
        env["HC_C4_LOCAL_NEGATIVE"] = req["stop_at"]
    args = ["taskset"'''),
        ('            observed.append(sample(work, dest, required))\n            if isolated:', '''            final_error = None
            try:
                observed.append(sample(work, dest, required))
            except Exception as error:
                final_error = error
                save(out/"final-sample-error.json", dict(reason=str(error)))
            if isolated:'''),
        ("            copy_evidence(work, dest)", """            copy_evidence(work, dest)
            if final_error is not None:
                raise final_error"""),
        ("from c4_177a import netns", "import netns"),
        ('scope="external_local_controller", local_only=True, stand_authorized=False',
         'scope="external_short_controller", local_only=False, stand_authorized=True'),
    ])
    return '''"""Linux C4 process driver for a reserved short request."""
import importlib.util
import os, shutil, signal, subprocess, sys, time
from pathlib import Path
from dataclasses import asdict
from matrix import need, digest, json_bytes, save, roster
from loopback import sha, read, copy_evidence
DISK = []
ROWS = {r.attempt_id:r for r in roster()[:4]}
TEST = "imap_od7::h4_ax42::c4_local::c4_177b_short"
PLACING = Path(__file__).with_name("run.py")
SHORT_RESERVE = (256 + 1536 + 512 + 64 + 64) << 20

''' + run


def verifier():
    # Keep the byte, placement, CPU, roster, phase, traffic and S2 checks in one version.
    body = source("adapter.py").split("def inventory(source):", 1)[1].split("def isolated_network", 1)[0]
    body = body.replace("local_only=True", "local_only=False").replace("stand_authorized=False", "stand_authorized=True")
    body = change(body, [
        ('runtime="s2-loopback"', 'runtime="s2-c4-short"'),
        ('record["scope"] == "external_local_controller" and record["local_only"] is True',
         'record["scope"] == "external_short_controller" and record["local_only"] is False'),
        ('record["stand_authorized"] is False', 'record["stand_authorized"] is True'),
        ('req["stand_authorized"] is False and req["local_only"] is True',
         'req["stand_authorized"] is True and req["local_only"] is False and row.phase == "cal"'),
        ('req["network_evidence"] in ("private_lo_tc", "local_lo_and_separate_model")',
         'req["runtime"] == "s2-c4-short" and req["network_evidence"] == "private_lo_tc"'),
        ('    loopback.validate_export(source, row)', '''    loopback.validate_export(source, row)
    for slot in range(3):
        need((source / "evidence" / f"member-{slot}.log").stat().st_size > 0, "missing member log")'''),
    ])
    return '''"""Local verifier for a returned short-position export."""
import hashlib, io, shutil, tarfile, zlib
import native, matrix, loopback, replay_local
from c4_177a import edges, placement, witness
from matrix import need, digest, json_bytes, save
from loopback import read, sha
EXPORT = {"evidence.tar.gz", "export-receipt.json", "model.json"}


def inventory(source):''' + body


def materialize(output):
    output.mkdir()
    for name, builder in (("engine.py", engine), ("cal_journal.py", journal), ("verifier.py", verifier)):
        code = builder()
        compile(code, name, "exec")
        (output / name).write_bytes(code.encode())


if __name__ == "__main__":
    import sys
    materialize(Path(sys.argv[1]))
