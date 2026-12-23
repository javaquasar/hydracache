"""Verify archived OD-7 rows and replay each physical slot/epoch offline."""
import argparse
from collections import Counter
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parents[4]
DOC = ROOT / "docs/testing/imap/0.75"
STATE = ROOT / "target/od7-pipeline-075"
S161 = ROOT.parent / "od7-diagnostics-preserved/diagnostic-section-161-h4-repeat-20261217/04-observations.zip"
S162 = STATE / "section-162/runs"
BLOCK = re.compile(r"evidence/block-(\d{3})\.json")
CPU = re.compile(r"evidence/cpu-block-(\d{3})-measurement\.json")
RAW = tuple(f"raw/member-{slot}/od7-read-trace.tsv" for slot in range(3))
LEGACY_SOURCE = "crates/hydracache-cluster-raft/src/od7_read_trace.rs"
MODES = ("legacy", "buffer162", "packed", "buffer162", "packed", "legacy", "packed", "legacy", "buffer162")


def check(ok, text):
    if not ok:
        raise ValueError(text)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def digest(body):
    return hashlib.sha256(body).hexdigest()


def json_file(path):
    return json.loads(path.read_bytes())


def emit(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(value, out, sort_keys=True, indent=2)
        out.write("\n")


def process_members(archive, pins, raw_files=()):
    blocks, cpu, seen, raw = {}, {}, set(), {}
    for member in archive:
        name = member.name
        if not member.isfile():
            continue
        check(name not in seen, "duplicate tar member")
        seen.add(name)
        block, measurement = BLOCK.fullmatch(name), CPU.fullmatch(name)
        if not (block or measurement or name in raw_files):
            continue
        body = archive.extractfile(member).read()
        check(digest(body) == pins[name], f"tar member digest mismatch for {name}")
        if block:
            blocks[int(block[1])] = json.loads(body)["server_marks"]
        elif measurement:
            boundaries = json.loads(body)["boundaries"]
            def pids(edge):
                return [r.get("Ok", {}).get("pid") for r in boundaries[edge]["reactors"]]
            pid = pids("before")
            if None not in pid and len(set(pid)) == 3 and pid == pids("after") == pids("window_end"):
                cpu[int(measurement[1])] = pid
        else:
            raw[name] = body
    return blocks, cpu, raw, sorted(name for name in seen if name.endswith(".tsv"))


def read_162(run):
    bundle = S162 / f"{run}.tar.gz"
    pin = next(c for c in json_file(DOC / "od7-local-162/checks.json")["cases"] if c["tag"] == run)
    check(sha(bundle) == pin["sha256"] == json_file(bundle.with_name(f"{run}.json"))["sha256"], run)
    with tarfile.open(bundle, "r|gz") as archive:
        member = archive.next()
        check(member.name == "SHA256SUMS", "checksum member must be first")
        pins = {}
        for line in archive.extractfile(member).read().decode("ascii").splitlines():
            key, name = line.split("  ", 1)
            check(name not in pins, "duplicate checksum")
            pins[name] = key
        blocks, cpu, raw, tsv = process_members(archive, pins, RAW)
    check(set(raw) == set(RAW), "missing raw TSV")
    return pin["sha256"], blocks, cpu, raw, tsv


def read_161(bundle, prefix):
    attempt = prefix.split("/")[2]
    archive_path = prefix + "/evidence.tar.gz"
    proof = json.loads(bundle.read(prefix + "/verified-transfer.json"))
    body = bundle.read(archive_path)
    check(digest(body) == proof["archive_sha256"], f"§161 transfer archive {attempt}")
    with tarfile.open(fileobj=io.BytesIO(body), mode="r|gz") as archive:
        manifest = archive.next()
        check(manifest.name == "export-receipt.json", "export receipt must be first")
        receipt = archive.extractfile(manifest).read()
        check(digest(receipt) == proof["manifest_sha256"], "transfer manifest")
        pins = {name: info["sha256"] for name, info in json.loads(receipt)["files"].items()}
        blocks, cpu, raw, tsv = process_members(archive, pins)
    check(not raw and not tsv, f"unexpected TSV in {attempt}")
    return proof["archive_sha256"], blocks, cpu, raw, tsv


def datasets(blocks, cpu, raw):
    offsets = [0, 0, 0]
    epochs = []
    for index, marks in sorted(blocks.items()):
        if marks is None:
            continue
        receipts = marks["receipts"]
        if not receipts:
            check(not marks["rows"], "unexpected rows in an off block")
            continue
        epoch = marks["epoch"]
        check(not epochs or epochs[-1] < epoch, "invalid epoch order")
        epochs.append(epoch)
        check(not marks["errors"] and len(receipts) == 3 and index in cpu, "missing or failed capture")
        projected = [bytearray() for _ in range(3)]
        for entry in marks["rows"]:
            lead = [str(entry["server_mono_ns"]), entry["event"], entry["context"]]
            line = "\t".join(lead + entry["fields"]) + "\n"
            projected[entry["slot"]].extend(line.encode("utf-8"))
        for slot, receipt in enumerate(receipts):
            end = receipt["total_file_bytes"]
            start = offsets[slot]
            offsets[slot] = end
            check(receipt["dropped"] == 0 and end > start, "invalid receipt")
            size = end - start
            projection = bytes(projected[slot])
            exported = projection.count(b"\n")
            written = receipt["written"]
            check(0 < exported <= written and len(projection) <= size, "projection outside receipt")
            if raw:
                body = raw[RAW[slot]][start:end]
                check(len(body) == size and body.count(b"\n") == written, "raw receipt mismatch")
            else:
                body = projection
            check(body.endswith(b"\n"), "unterminated window")
            stats = Counter()
            null_context = 0
            for line in io.BytesIO(body):
                _, kind, context, _ = line.split(b"\t", 3)
                stats[kind.decode("ascii")] += 1
                null_context += context == b"0" * 32
            yield dict(block=index, epoch=epoch, slot=slot, pid=cpu[index][slot], bytes=len(body),
                       rows=sum(stats.values()), receipt_rows=written, receipt_bytes=size,
                       receipt_cumulative_bytes=end, exported_rows=exported,
                       events=dict(stats), null_context=null_context, sha256=digest(body)), body
    if raw:
        check(offsets == [len(raw[name]) for name in RAW], "unexamined raw suffix")


def benchmark(binary, out, scratch, tag, digest_, window, body, repeats):
    key = f'{tag}-b{window["block"]:02}-s{window["slot"]}'
    work = out / key
    work.mkdir()
    check(shutil.disk_usage(scratch).free >= 512 * 1024**2, "scratch free space below 512 MiB")
    temporary = Path(tempfile.mkdtemp(prefix=key + "-", dir=scratch))
    tape = temporary / "input.tsv"
    with tape.open("xb") as target:
        target.write(body)
    command = [str(binary), str(tape), str(window["epoch"]), str(temporary), *MODES[:3 * repeats]]
    result = subprocess.run(command, capture_output=True, text=True)
    emit(work / "run.json", dict(command=command, exit_code=result.returncode, stdout=result.stdout,
                               stderr=result.stderr))
    check(result.returncode == 0, f"Rust replay failed at {key}")
    runs = []
    lines = result.stdout.splitlines()
    check(len(lines) == len(command) - 4, "incomplete timing output")
    for i, line in enumerate(lines):
        mode, rows, hot, drain, samples, p99, allocated, setup, reserve = line.split("\t")
        output = temporary / f"{i}-{mode}.tsv"
        sample_file = output.with_suffix(".samples")
        actual = sha(output)
        check(mode == command[4 + i] and actual == window["sha256"] and output.stat().st_size == len(body)
              and int(rows) == window["rows"],
              f"replay SHA or row count differs at {key} {i}")
        shutil.copyfile(sample_file, work / sample_file.name)
        runs.append(dict(iteration=i // 3, mode=mode, rows=int(rows), hot_ns=int(hot),
                         drain_ns=int(drain), samples=int(samples), p99_ns=int(p99),
                         staging_bytes=int(allocated), setup_ns=int(setup), reserve_bytes=int(reserve),
                         sample_file=sample_file.name,
                         samples_sha256=sha(sample_file), sha256=actual))
        output.unlink()
        sample_file.unlink()
    tape.unlink()
    temporary.rmdir()
    emit(work / "verified.json", dict(**window, source_archive_sha256=digest_, runs=runs))
    return dict(**window, runs=runs)


def main(args):
    check(not args.first_window or args.scope == "raw", "--first-window requires --scope raw")
    args.out.mkdir(exist_ok=False)
    reference = json_file(STATE / "section-161/source-plain-04/source-lock.json")
    legacy_pin = reference["files"][LEGACY_SOURCE]["sha256"]
    check(sha(ROOT / LEGACY_SOURCE) == legacy_pin, "legacy code differs from preserved §161 source")
    if hasattr(os, "sched_setaffinity"):
        cpu = min(os.sched_getaffinity(0)) if args.cpu is None else args.cpu
        os.sched_setaffinity(0, {cpu})
    else:
        check(args.cpu is None, "--cpu requires Linux")
        cpu = None
    scratch = None if args.inventory_only else dict(
        filesystem=subprocess.check_output(["stat", "-f", "-c", "%T", args.scratch], text=True).strip(),
        free_bytes_at_start=shutil.disk_usage(args.scratch).free,
        path=str(args.scratch), floor_bytes=512 * 1024**2)
    if scratch is not None:
        check(scratch["filesystem"] in ("ext2/ext3", "tmpfs"), "use ext4 or tmpfs for benchmark outputs")
        runtime = Path(tempfile.mkdtemp(prefix="od7-marker-runtime-", dir=args.scratch))
        executable = runtime / "marker_bench"
        shutil.copy2(args.binary, executable)
        check(sha(executable) == sha(args.binary), "scratch binary digest")
    else:
        executable = args.binary
    emit(args.out / "environment.json", dict(python=sys.version.split()[0], system=platform.system(),
         kernel=platform.release(), arch=platform.machine(), cpu=cpu, argv=sys.argv,
         scratch=scratch, scratch_executable=str(executable), binary_sha256=sha(args.binary),
         legacy_reference_sha256=legacy_pin,
         source_sha256={str(path.relative_to(ROOT)): sha(path) for path in (
             ROOT / LEGACY_SOURCE,
             ROOT / "scripts/imap/od7-h4-prime/repeat/local/buffer/capture.rs",
             ROOT / "scripts/imap/od7-h4-prime/repeat/local/buffer/capture_driver.rs",
             Path(__file__), Path(__file__).with_name("marker.rs"), Path(__file__).with_name("marker_bench.rs"))}))
    report = []

    def run(tag, data, scope, repeats):
        digest_, blocks, cpu_windows, raw, tsv = data
        first = min(index for index, marks in blocks.items() if marks and marks["receipts"])
        windows = [window if args.inventory_only else
                   benchmark(executable, args.out, args.scratch, tag, digest_, window, body, repeats)
                   for window, body in datasets(blocks, cpu_windows, raw)
                   if not args.first_window or window["block"] == first]
        check(len(windows) == (3 if args.first_window else 12), f"incomplete {tag}")
        row = dict(tag=tag, scope=scope, archive_sha256=digest_, tsv_members=tsv, windows=windows,
                   raw_files=[dict(name=n, sha256=digest(b), bytes=len(b)) for n, b in raw.items()])
        report.append(row)
        emit(args.out / f"{tag}.json", row)
        print(tag, len(windows), sum(w["rows"] for w in windows), flush=True)

    if args.scope in ("raw", "all"):
        for name in ("t05-server-legacy", "t06-server-buffered"):
            scope = "complete_raw_tsv_section_162"
            run(name, read_162(name), scope + "_first_window" if args.first_window else scope, 3)

    if args.scope in ("projection", "all"):
        pin = next(part for part in json_file(DOC / "od7-local-161/verification.json")["parts"]
                   if part["file"] == S161.name)
        check(sha(S161) == pin["sha256"], "§161 observation ZIP")
        with zipfile.ZipFile(S161) as bundle:
            attempts = sorted(n.removesuffix("/evidence.tar.gz") for n in bundle.namelist()
                              if n.endswith("/archive/evidence.tar.gz"))
            check(len(attempts) == 14, "missing P archives")
            focus = [x for x in attempts if "plain-e-linux-" in x and "-sdk-" not in x]
            check(len(focus) == 4, "missing E/Linux server or both traversals")
            for prefix in focus:
                run(prefix.split("/")[2], read_161(bundle, prefix), "exported_projection_section_161", 1)

    emit(args.out / "report.json", report)
    if scratch is not None:
        executable.unlink()
        runtime.rmdir()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--scope", choices=("raw", "projection", "all"), default="all")
    parser.add_argument("--inventory-only", action="store_true", help="verify and describe archive inputs without timing")
    parser.add_argument("--first-window", action="store_true", help="time the first marked window on each raw slot only")
    parser.add_argument("--scratch", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--cpu", type=int)
    main(parser.parse_args())
