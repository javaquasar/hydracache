"""Cross-check §181 C1 build and fixtures against §175c inputs without executing the binary."""
from hashlib import file_digest, sha256
import json
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
BASE = HERE.parents[3] / "target/od7-pipeline-075/section-175c"
SOURCE = BASE / "source-s2-175c/source.tar.gz"
RECEIPT = BASE / "s2-175c-be/attempts/comparison-e-c1-1/archive/evidence.tar.gz"
FILES = {"c1_export.rs", "c1_native.rs", "c1_sdk181.rs", "imap_od7_ax42.rs", "imap_od7_fixed_owners.rs",
         "imap_od7_measurement.rs", "imap_od7_planned.rs", "imap_od7_rtt.rs"}
TESTS = ("local181_full", "local181_legacy128", "local181_refusals")
PIN = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
PRIOR = "bb1414e33dff5b7bd2c73a5d39fdb3179e98a19210be6ca541b99baa48c58d90"


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def check(ok, label):
    if not ok:
        raise ValueError(label)


def check_test_clock(directory):
    # The fixture advances paused time explicitly once per mock call.
    # A monotonic but incorrectly labelled timeline must also be rejected.
    from struct import Struct
    layout = Struct("<IHHBBIBQQQQH32s")
    warm = measured = 0
    position = None
    clock = 0
    for index in range(208):
        phase = directory / "export" / f"phase-{index:03d}"
        header = read(phase.with_suffix(".json"))
        if position != header["position"]:
            position = header["position"]
            clock = 0
        base = {"B": 900_000, "E": 720_000}[header["policy"]]
        check(header["before"]["clock_ns"] == clock, "phase start")
        payload = phase.with_suffix(".bin").read_bytes()
        check(len(payload) == layout.size * header["count"], "row size")
        for i, record in enumerate(layout.iter_unpack(payload)):
            node = record[4]
            check(node in (0, 1, 2) and record[0] == i and record[3] == node, "identity")
            delay = base + 15_000 * node + (i % 77) * 100
            check(record[7:11] == (clock, clock, clock + delay, clock + delay), "mock clock or policy")
            clock += delay
        check(clock == header["after"]["clock_ns"], "phase end")
        if header["part"].endswith("-measurement"):
            measured += header["count"]
        else:
            warm += header["count"]
    check((warm, measured) == (100472, 1581056), "wrong per-stage row counts")
    return {"warmup": warm, "measurement": measured, "mock_time": True}


def crosscheck(directory):
    assembly = read(directory / "assembly.json")
    original = read(directory / "sealed/assembly.json")
    commands = read(directory / "commands.json")
    build = read(directory / "build-receipt.json")
    check(digest(SOURCE) == PIN == assembly["source_sha256"] == original["source_sha256"] and
          digest(RECEIPT) == PRIOR == assembly["placement_sha256"] == original["placement_sha256"],
          "source or owners")
    with tarfile.open(SOURCE) as src:
        lock = file_digest(src.extractfile("Cargo.lock"), "sha256").hexdigest()
        count = sum(m.isfile() for m in src)
    check(lock == assembly["lock_sha256"] and count == original["original_files"] == 1040, "source roster")
    with tarfile.open(RECEIPT) as primary:
        placement = json.load(primary.extractfile("evidence/plan.json"))["placement"]
        roster = json.load(primary.extractfile("evidence/owners-reference.json"))["reference"]["roster"]
    inputs = sha256(json.dumps(dict(placement=placement, roster=roster)).encode()).hexdigest()
    macros = directory / "composed"
    check({p.name for p in macros.iterdir()} == FILES | {"c1_native.py"} and
          all(p.is_file() and not p.is_symlink() for p in macros.iterdir()), "unexpected fixture component")
    observed = {name: digest(macros / name) for name in FILES}
    observed["c1_inputs.json"] = inputs
    check(observed == assembly["composed_support_file_sha256"], "inconsistent fixture")
    parent = {Path(p).name: v for p, v in original["changed_test_files"].items()}
    stable = {"imap_od7_fixed_owners.rs", "c1_export.rs", "imap_od7_rtt.rs", "c1_inputs.json"}
    check(set(parent) == stable | {"imap_od7_ax42.rs"} and
          all(observed[name] == parent[name] for name in stable), "unexpected §179 changes")
    check(all(observed[name] == digest(HERE / name) for name in ("c1_native.rs", "c1_sdk181.rs"))
          and digest(HERE / "c1_native.py") == digest(macros / "c1_native.py") == assembly["installer_sha256"], "adapter or SDK differs")
    executable = directory / "native-test"
    with executable.open("rb") as stream:
        check(stream.read(4) == b"\x7fELF", "ELF")
    binary = digest(executable)
    check(binary == commands["test_executable_sha256"] == build["test_executable_sha256"] and
          build["assembly_sha256"] == digest(directory / "assembly.json"), "binary or assembly")
    expected = {name: "imap_od7::h4_ax42::local_c1_181::" + name for name in TESTS}
    check(build["tests"] == expected and commands["tests"] ==
          [["<test-executable>", "--exact", case, "--include-ignored", "--test-threads=1"]
           for case in expected.values()], "test roster")
    check(commands["build"] == ["cargo", "test", "--locked", "--offline", "--config",
          "profile.test.package.sha2.opt-level=3", "-p", "hydracache-server",
          "--features", "od7-read-trace", "--test", "hc2_daemon_process", "--no-run",
          "--message-format=json-render-diagnostics"], "build recipe")
    for test in TESTS:
        evidence = (directory / (test + ".log")).read_text(encoding="utf-8")
        check("test " + expected[test] + " ... ok" in evidence and
              "test result: ok. 1 passed" in evidence, test)
    return dict(sealed_175c=PIN, placement=PRIOR, lock=lock, files=count, fixture_files=len(observed),
                input_digest=inputs, assembly_digest=build["assembly_sha256"], test_binary=binary,
                build_receipt=digest(directory / "build-receipt.json"), tests=list(TESTS),
                clocks=check_test_clock(directory))


if __name__ == "__main__":
    with Path(sys.argv[2]).open("x", encoding="utf-8", newline="\n") as out:
        json.dump(crosscheck(Path(sys.argv[1])), out, indent=2, sort_keys=True)
        out.write("\n")
