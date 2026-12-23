"""Local-only §176d roster, registration replay and progress checks."""
import csv
import hashlib
import json
from pathlib import Path, PurePosixPath


MATRIX = Path("docs/testing/imap/0.75/od7-local-176a/tables/matrix.csv")
MATRIX_SHA = "065c39355a369882f8f34203a2773bf9dace4019af8fd68a6a784b89a38d39a9"
DRY = "32c5070a1b678dbc05cbd0157dbee2633cfeeee7aba1c836741bd16e32b45a17"
SOURCE = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
ROSTER = "bdc71b9a483adab70cb868f0862d6d172e394c5c29c88e90f1d608f9f5bf3bed"
OWNERS = "f30ace65d8256d6fd67744849af7382c39c155a70f25a867d704640cfcbd3253"
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
SCOPE = dict(schema="od7-176d-local-v1", diagnostic_only=True, execution_authorized=False,
             issued=False, qualification=False, observations_simulated=True)
CASES = {
    "before-issue-late": "comparison-1-cap4",
    "warmup-and-before-issue": "aa-2-original",
    "measurement-failure": "comparison-2-original",
    "after-block-failure": "comparison-2-cap4",
    "final-failure": "calibration-1-cap4",
    "cleanup-failure": "calibration-1-original",
}
MIB = 1024 * 1024


def need(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(obj):
    return hashlib.sha256(encode(obj)).hexdigest()


def same(left, right, reason):
    need(encode(left) == encode(right), reason)


def read(path):
    def unique(pairs):
        obj = dict(pairs)
        need(len(obj) == len(pairs), "duplicate field")
        return obj
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def save(path, value):
    with path.open("xb") as file:
        file.write((json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode())


def catalog(export):
    need(sha(MATRIX) == MATRIX_SHA and sha(export / "manifest.json") == DRY, "roster or export seal")
    index = read(export / "manifest.json")["files"]
    need({p.name for p in export.iterdir()} == set(index) | {"manifest.json"}, "export inventory")
    for filename, pin in index.items():
        need(sha(export / filename) == pin, "altered contract export")
    with MATRIX.open(encoding="utf-8", newline="") as stream:
        matrix = list(csv.DictReader(stream))
    data = read(export / "positions.json")
    rows = data["positions"]
    need(data["execution_authorized"] is data["qualification"] is False
         and data["contract_applications"] == 208 and len(rows) == len(matrix) == 14, "matrix scope")
    for p, line in zip(rows, matrix, strict=True):
        shape = {k: (int(v) if k in ("traversal", "measured", "warmup") else v)
                 for k, v in line.items() if k not in ("policy", "generator", "sensors")}
        same(shape, p["binding"]["position"], "position order")
        same(shape, {k: p[k] for k in shape}, "position shape")
        need(p["binding"]["source_sha256"] == SOURCE, "frozen source")
    return {p["position"]: p for p in rows}


def cases(rows):
    return [("matrix", n, n) for n in rows] + [("controls", n, pos) for n, pos in CASES.items()]


def configuration(p, root):
    arm = dict(generator="linux", marked=False)
    stage = "policy_comparison" if p["phase"] == "comparison" else p["phase"]
    return dict(schema_version=2, quickack_variant="E", observation_sensors="off",
                kind="owner_get", stage=stage, arm_a=arm, arm_b=arm, order=p["block_order"],
                operations_per_block=p["measured"], warmup_operations=p["warmup"],
                evidence_dir=str(root / "evidence"), private_root=str(root / "unused-private"),
                network=dict(kind="private_netns", namespace_inode=2, host_namespace_inode=1,
                             netem_hook=str(root / "absent-hook")),
                control={k: str(root / k) for k in ("stop_file", "placement_request", "placement_ready",
                         "placement_post_request", "placement_post_ready")} | dict(pacer_cpu=4))


def check_reference(ref, p, build):
    need(digest(ref["roster"]) == ROSTER and digest(ref["owners"]) == OWNERS, "roster or owners")
    phases = [blk[role] for blk in p["blocks"] for role in ("warmup", "measurement")]
    expected = dict(schema_version=2, quickack_variant="E", map_sha256=MAP, leader_slot=2,
                    roster=ref["roster"], owners=ref["owners"], build=build, order176b=p["binding"],
                    cpu=dict(harness="0-7", members=["0-7"] * 3, grid=["1", "2", "3"]),
                    blocks=[x["block"] for x in phases],
                    plans={x["block"]["name"]: x["contract"] for x in phases})
    same(ref, expected, "native reference content")


def boundaries(p, index):
    count = len(p["blocks"])
    need(0 <= index < count, "space block")
    remaining = (count - index) * (p["warmup"] + p["measured"])
    return dict(preflight=64 * MIB, scratch=68 * MIB, evidence=remaining * 4096 + 8 * MIB)


def space(limits, free):
    for name in limits:
        need(type(free[name]) is int and free[name] >= limits[name], f"insufficient {name}")


def successful(folder, label):
    need((folder / "test.exit").read_text().strip() == "0", "test exit")
    log = (folder / "test.log").read_text().splitlines()
    need(log.count("running 1 test") == 1 and log.count(f"test {label} ... ok") == 1 and
         sum(s.startswith("test result: ok. 1 passed; 0 failed; 0 ignored;") for s in log) == 1,
         "test identity or status")


def reconstruct(trial, rows, build, base, overlay):
    """Check all native inputs independently of the post-run ledger."""
    records = []
    actual = trial / "registration"
    need({x.name for x in actual.iterdir()} == {n for _, n, _ in cases(rows)}, "registration list")
    root = PurePosixPath(base)
    need(root.is_absolute() and ".." not in root.parts and str(root) == base, "registration location")
    for group, name, position in cases(rows):
        p = rows[position]
        folder = actual / name
        need({x.name for x in folder.iterdir()} == {"reference.json", "config.json", "test.log", "test.exit"},
             "registration inventory")
        successful(folder, "od7_fixed_owners_register")
        cfg = read(folder / "config.json")
        same(cfg, configuration(p, root / group / name), "native configuration")
        check_reference(read(folder / "reference.json"), p, build)
        records.append(dict(case=name, position=position, group=group, ordinal=len(records) + 1,
                            stage=p["phase"], order=p["block_order"], traversal=p["traversal"],
                            reference_sha256=sha(folder / "reference.json"), config_sha256=sha(folder / "config.json"),
                            plans=p["plans"], shape_sha256=digest(p), state="prepared_local", issued=False))
    return dict(**SCOPE, base=base, entries=records, matrix_sha256=MATRIX_SHA, source_sha256=SOURCE,
                build=build, export_sha256=DRY, overlay_sha256=overlay)


def anchored(trial, rows, build, overlay, pin):
    src = trial / "registry.json"
    need(sha(src) == pin, "external registry pin")
    reg = read(src)
    same(reg, reconstruct(trial, rows, build, reg["base"], overlay), "sealed roster")
    return reg


class Progress:
    """Synthetic transitions cannot issue a real slot or satisfy a latency gate."""

    def __init__(self, reg, pin):
        self.rows = [x for x in reg["entries"] if x["group"] == "matrix"]
        self.pin = pin
        self.state = "open"
        self.events = []

    def advance(self, item, registry, passed, manifest):
        need(self.state == "open", "closed local sequence")
        need(registry == self.pin, "foreign ledger")
        expected = self.rows[len(self.events)]
        same(item, expected, "wrong or repeated position")
        need(type(passed) is bool and len(manifest) == 64 and
             all(c in "0123456789abcdef" for c in manifest), "outcome type")
        if not passed:
            self.state = "stopped"
        elif len(self.events) + 1 == len(self.rows):
            self.state = "complete_local"
        self.events.append(dict(case=item["case"], index=item["ordinal"], manifest_sha256=manifest,
                                passed=passed, state=self.state, issued=False))

    def complete(self):
        need(len(self.events) == 14 and self.state == "complete_local", "incomplete local sequence")
        return dict(**SCOPE, registry_sha256=self.pin, transitions=self.events, state=self.state)
