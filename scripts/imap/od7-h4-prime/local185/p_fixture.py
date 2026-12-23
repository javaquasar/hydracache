"""Convert sealed §183 test inputs to the §184 receipt shape without issuing GETs."""

import argparse
import gzip
from hashlib import sha256
from pathlib import Path
import shutil

from p_readback import (
    BASE, BUILD_PIN, FIXTURE_SCOPE, REGISTRY_PIN, digest, exact, fmt, native, need, read,
    reader, source_files, specs, write,
)

OLD = native.BASE / "section-183/p/model-03"
PARENT = native.ROOT / "docs/testing/imap/0.75/od7-local-183"
SEAL = "c90cf3ed15946b800aa530aa13cb859ca5d837c60fdcdccaf2aac664af204206"


def model_index():
    sums = PARENT / "SHA256SUMS"
    need(digest(sums) == SEAL, "changed §183 evidence manifest")
    manifest = PARENT / "tables/p-model.json"
    hashes = {line[66:]: line[:64] for line in sums.read_text("utf8").splitlines()}
    need(digest(manifest) == hashes["tables/p-model.json"], "changed §183 model index")
    document = read(manifest)
    need(document["source_kind"] == "model" and document["native_effect_measured"] is False,
         "unexpected §183 model provenance")
    checks = OLD.parent / "SHA256SUMS"
    prefixes = {f.name for f in OLD.iterdir()}
    included = {}
    for line in checks.read_text("utf8").splitlines():
        checksum, name = line[:64], line[66:]
        parts = Path(name).parts
        if len(parts) < 3 or parts[0] != OLD.name or parts[1] not in prefixes:
            continue
        model_file = OLD.parent / name
        need(digest(model_file) == checksum, "changed §183 model input")
        included[Path(*parts[1:]).as_posix()] = checksum
    actual = {f.relative_to(OLD).as_posix() for f in OLD.rglob("*") if f.is_file()}
    exact(sorted(included), sorted(actual), "unsealed §183 model file")
    return included


def seed_keys(pair, plan):
    keys = [None] * len(fmt.owner_reference()["primary"])
    missing = len(keys)
    prefix = f"od7-h32-{plan['seed']}-read-owner-128-{plan['phase']}"
    for i in range(400_000):
        key = f"{prefix}-{i}"
        slot = pair.fixture_partition(key)
        if keys[slot] is None:
            keys[slot] = [key]
            missing -= 1
            if missing == 0:
                return keys
    raise ValueError("fixture plan keys incomplete")


def encode_std(path, value):
    with path.open("xb") as stream:
        stream.write(fmt.encode(value) + b"\n")


def sample(stamp, totals, evidence_size, diag_size, *, root_free, evidence_free,
           scratch=128*1024):
    # These are deliberate model inputs to the native-format parser.
    return dict(begin_ns=stamp, end_ns=stamp+1,
                free={volume: dict(device=device, available=available)
                      for volume,device,available in (
                          ("evidence", 700, evidence_free), ("scratch", 700, root_free),
                          ("trace", 701, root_free), ("diagnostic", 701, root_free),
                      )},
                logical_bytes=dict(raw_per_slot=totals, diagnostic=diag_size, evidence=evidence_size,
                                   scratch=scratch))


def make(model, out, row, entry, build, model_pins):
    out.mkdir()
    evidence, diag = out / "evidence", out / "diag"
    evidence.mkdir()
    diag.mkdir()
    for path in (model / "evidence").glob("*.json"):
        if path.name not in {"plan.json", "run.json"}:
            shutil.copyfile(path, evidence / path.name)
    for path in (model / "diag").iterdir():
        shutil.copyfile(path, diag / path.name)
    for slot in range(3):
        file = model / "native" / f"member-{slot}" / "od7-read-trace.tsv.gz"
        with gzip.open(file, "rb") as source, (diag / f"h4-member-{slot}.tsv").open("xb") as sink:
            shutil.copyfileobj(source, sink)
    run = read(model / "evidence/run.json")
    for field in ("model", "position", "registration_sha256"):
        del run[field]
    run.update(schema_version=2, readiness_probes="before and after each block outside measured windows",
               cpu_method="proc per process, bracketed stat window boundary; TID context switches at outer boundaries")
    encode_std(evidence / "run.json", run)
    plan = read(model / "evidence/plan.json")
    pair, _ = reader.previous.private_readers()
    slots = plan.pop("slots")
    plan["keys"] = seed_keys(pair, plan)
    plan["slots"] = slots
    plan_sha = sha256(fmt.encode(plan)).hexdigest()
    pair.verify_shared_get_plan(fmt.encode(plan), len(slots))
    encode_std(evidence / "plan.json", plan)
    write(evidence / "p-producer.json", dict(fixture=build["files"]["hc2-daemon-process"],
          server=build["files"]["hydracache-server"], debug_assertions=False,
          sampled_mono_ns=5000, origin=FIXTURE_SCOPE))
    totals = [0, 0, 0]
    epoch = 0
    scratch_sizes = (3 << 20, 2 << 20)
    evidence_files = [evidence / f for f in ("run.json", "plan.json", "p-producer.json")]
    bytes_evidence = sum(f.stat().st_size for f in evidence_files)
    bytes_diag = 0
    clock = 0
    for i, arm in enumerate(row["order"]):
        label = f"{i:03d}"
        block = fmt.load(model / "evidence" / f"block-{label}.json")
        block["plan_sha256"] = plan_sha
        begin = min(v["read_begin_mono_ns"] for v in block["warmup"]["resources"]["before"]) - 3
        values = dict(root=block["free_root_bytes"], evidence=block["free_evidence_bytes"])
        write(evidence / f"p-storage-{label}-before.json",
              dict(index=i, boundary="before_warmup", native_available=values,
                   sample=sample(begin, totals, bytes_evidence, bytes_diag, root_free=values["root"],
                                 evidence_free=values["evidence"], scratch=scratch_sizes[0])))
        block_file = evidence / f"block-{label}.json"
        encode_std(block_file, block)
        close = read(evidence / f"p-close-cpu-block-{label}.json")
        clock = max(v["read_end_mono_ns"] for v in close["after"]) + 3
        step = 2 if arm == "B" else 1
        bytes_diag += sum((diag / f"h4-gate-{number:03d}.json").stat().st_size
                          for number in range(epoch + 1, epoch + step + 1))
        epoch += step
        gate = read(diag / f"h4-gate-{epoch:03d}.json")
        totals = [r["total_file_bytes"] for r in gate["receipts"]]
        bytes_evidence += sum((evidence / f).stat().st_size for f in (
            f"block-{label}.json", f"p-close-cpu-block-{label}.json",
            f"p-storage-{label}-before.json", f"quickack-block-{label}-warmup.json",
            f"quickack-block-{label}-measurement.json",
        ))
        after = evidence / f"p-storage-{label}-after.json"
        write(after, dict(index=i, boundary="after_close",
                          sample=sample(clock, totals, bytes_evidence, bytes_diag,
                                        root_free=values["root"], evidence_free=values["evidence"],
                                        scratch=scratch_sizes[1])))
        bytes_evidence += after.stat().st_size
    write(evidence / "p-storage-final.json",
          dict(boundary="after_native_export", sample=sample(clock+7, totals, bytes_evidence,
               bytes_diag+(diag/"h4-native-seal.json").stat().st_size+sum(totals),
               root_free=values["root"], evidence_free=values["evidence"], scratch=scratch_sizes[1])))
    write(evidence / "manifest.json", dict(schema_version=1,
          files={name: row["sha256"] for name,row in native.manifest(evidence).items()}))
    prefix = model.name + "/"
    write(out / "position-input.json", dict(scope=FIXTURE_SCOPE, position=row["key"],
          specification=entry["specification"], build=BUILD_PIN, registration=REGISTRY_PIN,
          local_free_at_export=shutil.disk_usage(out).free,
          files=source_files(out), model_files={k.removeprefix(prefix): val for k,val in model_pins.items()
                                               if k.startswith(prefix)}))
    print("prepared", row["key"], sum(totals), flush=True)


def run(out, limit):
    need(out.is_relative_to(BASE) and out != BASE, "fixture output outside §185 P")
    rows, entries, build = specs()
    pins = model_index()
    out.mkdir()
    for row, entry in zip(rows[:limit], entries[:limit], strict=True):
        make(OLD / row["key"], out / row["key"], row, entry, build, pins)
    write(out / "campaign-input.json", dict(scope=FIXTURE_SCOPE, positions=[row["key"] for row in rows],
          position_inputs={row["key"]:digest(out / row["key"] / "position-input.json") for row in rows[:limit]},
          registration=REGISTRY_PIN, original="section-183/p/model-03",
          original_file_index_sha256=digest(OLD.parent / "SHA256SUMS"),
          original_documents_sha256=SEAL, issued_gets=0))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--prepare", type=Path,
                        help="also save decisions reconstructed from the generated primary records")
    parser.add_argument("--limit", type=int, default=15, choices=range(1,16))
    args = parser.parse_args()
    run(args.out.resolve(), args.limit)
    if args.prepare:
        from p_readback import run as reconstruct
        reconstruct(args.out.resolve(), args.prepare.resolve(), True, generate=True, limit=args.limit)


if __name__ == "__main__":
    main()

