"""Owner-side V2 verification of the public FirstRead export, never a stop command."""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

import rv7_preflight as v3
from read_grid import read, need, uint
from read_load import _profile
from i5_native import fnv
from i5_common import RESERVE


@dataclass(frozen=True)
class Phase:
    label: str
    preload_start_ns: int
    preload_end_ns: int
    issued: tuple[int, ...]


@dataclass(frozen=True)
class Observation:
    """Trusted supervisor input. Never construct this from a worker's success flag."""

    run_id: str
    registration_sha256: str
    member_pids: tuple[int, ...]
    phases: tuple[Phase, ...]
    closed_ns: int
    drained_ns: int
    active: int
    foreign_issues: int
    reserve_min_bytes: int
    manifest: tuple[tuple[str, int, str], ...]


def inventory(root, *, seen=None):
    """Read each file; a shared inode is not an independent copy."""
    root = Path(root).absolute()
    need(root.is_dir() and ".." not in root.parts and all(
        not p.is_symlink() and not getattr(p, "is_junction", lambda: False)()
        for p in (root, *root.parents)), "invalid evidence directory")
    items = []
    if seen is None:
        seen = set()
    pending = [root]
    while pending:
        folder = pending.pop()
        paths = list(folder.iterdir())
        need(paths, "empty evidence directory")
        for path in paths:
            info = path.lstat()
            need(not path.is_symlink() and not getattr(path, "is_junction", lambda: False)()
                 and path.stat().st_dev == root.stat().st_dev, "redirected evidence")
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
                continue
            need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "not an independent file")
            identity = (info.st_dev, info.st_ino)
            need(identity not in seen, "overlapping file identities")
            seen.add(identity)
            digest = sha256()
            with path.open("rb") as stream:
                need(os.path.samestat(info, os.fstat(stream.fileno())), "file changed on open")
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
                need(stream.tell() == info.st_size, "size changed during read")
            items.append((path.relative_to(root).as_posix(), info.st_size, digest.hexdigest()))
    return tuple(sorted(items))


def manifest_digest(manifest):
    return sha256(json.dumps(manifest, separators=(",", ":")).encode()).hexdigest()


def recheck(source, exported, manifest):
    identities = set()
    need(manifest == inventory(source, seen=identities) == inventory(exported, seen=identities),
         "evidence changed during verification")


def required_paths(labels, *, comparison=None):
    names = {"grid.json", "build.txt",
             "idle-before.json", "idle-after.json", "native-before.json", "native-after.json"}
    if comparison is None:
        names.add("i5-native/128-saturation.json")
    else:
        labels = tuple(labels)
        need(labels == v3.LOADS, "unexpected comparison phases")
        names.add("comparison.json")
    for i in range(3):
        names.update((f"commands/{i}.json", f"index-{i}.json", f"listeners/ready-{i}.json",
                      f"results/ready-{i}.json"))
        names.update(f"results/{i}-{slot}.json" for slot in range(3))
    for label in labels:
        last = "summary" if label in v3.LOADS else "level"
        names.update(f"i5-native/128-{label}/{stem}.json" for stem in
                     ("plan", "admission", "preload", "phase", "placement-after", last))
    return names


def check_comparison(root, grid, comparison):
    """Bind the public declaration to the owner's separately registered profile."""
    from rv7_p3 import _canonical, registration

    need(type(comparison) is dict, "invalid comparison profile")
    identity = dict(run_id=grid["registration_id"], registration_sha256=grid["registration_sha256"],
                    member_binary_sha256=grid["build_sha256"],
                    measurement_binary_sha256=comparison.get("measurement_binary_sha256"))
    pinned = registration(identity, comparison.get("position"), scout=comparison.get("schema_version") == 2)
    need(_canonical(pinned) == _canonical(comparison) == _canonical(read(root / "comparison.json")),
         "comparison profile mismatch")
    build = root / "build.txt"
    need(stat.S_ISREG(build.lstat().st_mode) and build.read_text(encoding="ascii").splitlines() == [
        pinned["measurement_binary_sha256"] + "  hc2_daemon_process",
        pinned["member_binary_sha256"] + "  hydracache-server",
    ], "unregistered build")
    return pinned


def check_bounds(root, grid):
    """Include the whole R9 barrier, not just the final measured reply."""
    placement = _profile(grid, 128)["placement"]
    members = [member["node_id"] for member in placement["members"]]
    bounds = {}
    voters = sorted(fnv(member.encode()) for member in members)
    journals = None
    progress = [(0, 0)] * 3
    for name in ("idle-before", "idle-after", "native-before", "native-after"):
        snap = read(root / (name + ".json"))
        if journals is None:
            journals = snap["journals"]
            need([j["member"] for j in journals] == members and
                 len({(uint(j["dev"], "device"), uint(j["inode"], "inode")) for j in journals}) == 3
                 and all(j["mount"].split()[-1] == "ext4" for j in journals), "journal identities")
        v3.same_fields(snap, dict(placement=placement, journals=journals), "unstable group")
        need(len(snap["status"]) == 3, "missing member status")
        times = []
        for slot, row in enumerate(snap["status"]):
            v3.same_fields(row, dict(leader=members[2], term=grid["term"], epoch=grid["epoch"],
                                    members=sorted(members), quorum=True), "member status")
            v3.same_fields(row["imap"], dict(ready=True, epoch=grid["epoch"]), "IMap readiness")
            current = sorted(uint(voter, "voter") for voter in row["voters"])
            need(len(current) == len(set(current)) == 3 and voters == current, "voter set")
            commit = uint(row["commit"], "commit index")
            applied = uint(row["applied"], "applied index")
            v3.same_fields(row["dashboard"], dict(commit_index=commit, applied_index=applied),
                           "consensus observation")
            old_commit, old_applied = progress[slot]
            need(commit >= old_commit and old_applied <= applied <= commit, "regressed consensus")
            progress[slot] = (commit, applied)
            times.append(uint(row["at_ns"], "observation"))
        need(0 < times[0] < times[1] < times[2], "duplicated or reversed status")
        bounds[name] = (min(times), max(times))
    published = uint(read(root / "index-0.json")["published_ns"], "R9 publication")
    finish = max(uint(read(root / f"results/2-{i}.json")["finish_ns"], "R9 finish")
                 for i in range(3))
    need(bounds["idle-before"][1] <= published < finish <= bounds["idle-after"][0]
         and bounds["idle-after"][1] <= bounds["native-before"][0], "overlapping idle barriers")
    return bounds["native-before"][1], bounds["native-after"][0]


def check_issues(root, witness, start, end, *, comparison=None):
    from rv7_p3 import count_for
    count = 0
    for phase in witness.phases:
        folder = root / f"i5-native/128-{phase.label}"
        measurement = read(folder / "phase.json")["measurement"]
        origin = uint(measurement["clock"]["start_mono_ns"], "phase start")
        need(start <= uint(phase.preload_start_ns, "first PUT")
             <= uint(phase.preload_end_ns, "last PUT") <= origin, "preload outside phase")
        releases = measurement["dispatch"]["releases"]
        ids = tuple(uint(row["id"], "release") for row in releases)
        need(ids == phase.issued and ids == tuple(range(count_for(phase.label, comparison)))
             and all(type(i) is int for i in phase.issued), "owner issue stream differs")
        ledger = measurement["ledger"]
        last_issue = origin + max(uint(row["released_ns"], "release time") for row in ledger["attempts"])
        start = origin + uint(ledger["elapsed_ns"], "drain duration")
        count += len(ids)
    need(last_issue <= witness.closed_ns <= witness.drained_ns
         and start <= witness.drained_ns <= end, "invalid admission close or drain")
    return count


def verify(source, exported, *, run_id, registration_sha256, member_pids, witness, comparison=None):
    """Fail closed. Only the independent owner can decide what to do with the result."""
    need(type(witness) is Observation and witness.run_id == run_id
         and witness.registration_sha256 == registration_sha256
         and witness.member_pids == member_pids and len(set(member_pids)) == 3
         and all(type(pid) is int and pid > 0 for pid in member_pids), "wrong owner or session")
    need(uint(witness.active, "active") == uint(witness.foreign_issues, "foreign issues") == 0
         and uint(witness.reserve_min_bytes, "reserve") >= RESERVE, "outstanding, foreign or reserve")
    need(0 < uint(witness.closed_ns, "closed") <= uint(witness.drained_ns, "drained"),
         "admission not closed")
    labels = tuple(p.label for p in witness.phases)
    if comparison is None:
        rungs = len(labels) - len(v3.LOADS)
        need(2 <= rungs <= 6 and labels == tuple(f"saturation-{2**i}" for i in range(rungs)) + v3.LOADS,
             "unexpected phases")
    paths = required_paths(labels, comparison=comparison)
    source, exported = Path(source).absolute(), Path(exported).absolute()
    need(not source.is_relative_to(exported) and not exported.is_relative_to(source)
         and not source.samefile(exported), "separate source and export required")
    identities = set()
    manifest = inventory(source, seen=identities)
    need(manifest == witness.manifest and {item[0] for item in manifest} == paths,
         "source manifest or required files")
    need(inventory(exported, seen=identities) == manifest, "export differs from source")
    grid = read(exported / "grid.json")
    need(grid["registration_id"] == run_id and grid["registration_sha256"] == registration_sha256
         and tuple(m["pid"] for m in grid["members"]) == member_pids, "grid identity")
    start, end = check_bounds(exported, grid)
    count = check_issues(exported, witness, start, end, comparison=comparison)
    # Independent replay checks every plan, receipt, value, timestamp, release and reap.
    if comparison is None:
        result = v3.replay(exported)
        cells = result["cells"]
        actual = tuple(f"saturation-{r['workers']}" for r in result["ladder"]["rungs"])
        terminal = sum(r["n"] for r in result["ladder"]["rungs"])
        extra = {}
    else:
        from rv7_p3 import check_cells

        pinned = check_comparison(exported, grid, comparison)
        series = v3.read_grid(exported)
        need(series["registration_sha256"] == registration_sha256, "registration changed")
        idle = v3.single_idle(series)
        cells = check_cells(exported, idle["last_bounds_ns"][1], pinned)
        actual = ()
        terminal = 0
        extra = {"comparison": pinned}
    terminal += sum(c["terminal"] for c in cells.values())
    need(actual + tuple(cells) == labels and count == terminal, "unbalanced replay")
    recheck(source, exported, manifest)
    return dict(run_id=run_id, registration_sha256=registration_sha256, member_pids=member_pids,
                files=len(manifest), issued=count, terminal=terminal, active=0, manifest=manifest,
                closed_ns=witness.closed_ns, drained_ns=witness.drained_ns,
                reserve_min_bytes=witness.reserve_min_bytes, foreign_issues=witness.foreign_issues,
                phases=[dict(label=p.label, first_put_ns=p.preload_start_ns, last_put_ns=p.preload_end_ns,
                             first_id=p.issued[0], last_id=p.issued[-1], count=len(p.issued))
                        for p in witness.phases],
                manifest_sha256=manifest_digest(manifest),
                release_eligible=False, **extra)
