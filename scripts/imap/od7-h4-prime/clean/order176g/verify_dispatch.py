"""Offline §176g check before table export. An issued file reserves a key, not proof of execution."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176d.matrix import need, read, same, sha
from order176e import stops
from order176g import transition as tr


def status(marker, evidence):
    """Classify archived prefixes only. No state in this checker authorizes a retry."""
    if not marker:
        need(not any(evidence), "unreserved attempt")
        return "absent"
    if not all(evidence):
        return "reserved-unconfirmed"
    return "requires-validation"


def verify_space(name, info, passport, packet, raw, envelope):
    need(passport["preflight_space"] == hashlib.sha256(packet).hexdigest(), "space result changed")
    saved = json.loads(packet)
    need(saved["requested"] == name and saved["sha256"] == hashlib.sha256(raw).hexdigest(),
         "preflight sample changed")
    storage, = [v["storage"] for v in map(json.loads, raw.splitlines()) if "storage" in v]
    ext, ram = storage["root"], storage["ram"]
    free = dict(ext4=ext, scratch=ext, preflight=ext, tmpfs=ram, evidence=ram, local=saved["observed"]["local"])
    same(saved["observed"], free, "unexpected space observation")
    same(saved["limits"], stops.space(info, envelope, free, 0), "different space budget")
    return saved


def verify(section, digest, trial):
    final = section / "accepted-series.json"
    need(sha(final) == digest, "wrong closure digest")
    end = read(final)
    phase = section / tr.STAGE
    need(end["decision"]["aa_passed"] and end["decision"]["next_position"] is None
         and not end["decision"]["authorized_for_comparison"] and end["comparison_positions_issued"] == 0
         and [r["position"] for r in end["history"]] == list(tr.NAMES), "expected the eight accepted A/A only")
    for folder, expected in ((section / "issued", {x + ".json" for x in tr.NAMES}),
                             (phase / "attempts", set(tr.NAMES)), (section / "spaces", set(tr.NAMES))):
        need({p.name for p in folder.iterdir()} == expected, "different evidence set")
    matrix = read(section / "transition.json")
    need(sha(section / "transition.json") == end["transition"]
         and sha(phase / "seal.json") == end["stage_sha256"], "stage binding")
    envelope = tr.envelope(matrix)
    checks = []
    for i, record in enumerate(end["history"]):
        name = record["position"]
        loc = section / "accepted" / name
        folder = phase / "attempts" / name
        info = section / "spaces" / name
        reserved = section / "issued" / (name + ".json")
        files = [folder / p for p in ("passport.json", "launch/remote-command.json", "launch/ssh.stdout",
                                      "launch/ssh.exit-code", "attempt-receipt.json", "journal/journal-disposal.json")]
        need(status(reserved.is_file(), [x.is_file() for x in files]) == "requires-validation",
             "missing response or reserved key with uncertain outcome")
        need(sha(loc / "closed.json") == record["seal"], "closed record changed")
        closure = read(loc / "closed.json")
        need(all(sha(f) == closure["files"][f.relative_to(folder).as_posix()] for f in files), "changed receipt")
        passport = read(files[0])
        request = read(files[1])["request"]
        answer = read(files[4])
        need(passport["position"] == name == answer["attempt"]["attempt_id"]
             and passport["previous"] == end["history"][:i]
             and sha(reserved) == closure["marker"] == passport["marker"]
             and read(reserved) == request["order176e_dispatch"]
             and passport["packet_sha256"] == tr.ap.digest(request)
             and passport["stage_seal"] == end["stage_sha256"]
             and files[2].read_bytes() == files[4].read_bytes() and files[3].read_text().strip() == "0"
             and answer["status"] == "completed" and answer["exit_code"] == 0 and answer["stop_reason"] is None
             and answer["attempt"] == request["attempt"] == passport["attempt"], "unconfirmed launch")
        spec = answer["attempt"]
        row = dict(blocks=spec["order"], warmup=spec["warmup_operations"], measured=spec["operations_per_block"])
        packet, raw = (info / "checked.json").read_bytes(), (info / "stdout.jsonl").read_bytes()
        need((info / "exit").read_text().strip() == "0", "preflight failed")
        saved = verify_space(name, row, passport, packet, raw, envelope)
        checks.append(dict(position=name, state="confirmed", checked=passport["preflight_space"],
                           sample=saved["sha256"], reply=sha(files[4]), local_free=saved["observed"]["local"]))
        if trial and i == 0:
            negative(name, row, passport, packet, raw, envelope)
    return dict(confirmed=checks, reserved_unconfirmed=0, execution_authorized=False, qualification=False)


def negative(name, row, passport, packet, raw, env):
    # Missing directory/passport, missing request, spawn failure, lost response, missing receipt or cleanup.
    need(status(False, [False] * 6) == "absent", "before reservation")
    for k in range(6):
        need(status(True, [True] * k + [False] * (6-k)) == "reserved-unconfirmed", "incomplete launch prefix")
    def reject(*args):
        try:
            verify_space(*args)
        except ValueError:
            return
        raise AssertionError("altered space data accepted")
    reject(name, row, passport, packet + b" ", raw, env)
    reject(name, row, passport, packet, raw + b"\n", env)
    reject("wrong-position", row, passport, packet, raw, env)
    corrupted = json.loads(packet)
    corrupted["limits"]["ext4"] -= 1
    forged = json.dumps(corrupted).encode()
    reject(name, row, passport | {"preflight_space": hashlib.sha256(forged).hexdigest()}, forged, raw, env)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("section", type=Path)
    cli.add_argument("digest")
    cli.add_argument("--trial", action="store_true", help="also check incomplete local prefixes and altered storage data")
    print(json.dumps(verify(**vars(cli.parse_args())), indent=2, sort_keys=True))
