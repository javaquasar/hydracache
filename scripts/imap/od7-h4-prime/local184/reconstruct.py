"""Reproduce the two offline source trees independently of the Cargo target caches."""
import argparse
import tempfile
from pathlib import Path
from hashlib import sha256
from register import DATA, seal, read, encode, emit, digest, need, equal


def reconstruct(kind, directory, original):
    with tempfile.TemporaryDirectory(prefix="od7-184-recheck-") as work:
        source = Path(work) / "tree"
        output = Path(work) / "proof"
        output.mkdir()
        if kind == "P":
            import p_build
            import p_stage
            p_build.prior.compose(source, output)
            p_stage.extend(source, output, p_build.OLD_TESTS)
            records = ("assembly.json", "assembly-182.json")
            delta = {n: edit["after"] for n, edit in read(output / records[0])["changes"].items()}
        else:
            import importlib.util
            here = Path(__file__).resolve().parent
            spec = importlib.util.spec_from_file_location("native_c1_184", here / "c1_build.py")
            c1_build = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(c1_build)
            c1_build.assemble(source, output)
            records = ("assembly.json", "assembly184.json")
            delta = read(output / records[0])["changed"] | read(output / records[1])["source_overlay"]
        for filename in records:
            equal(read(output / filename), read(directory / filename), "regenerated " + filename)
        actual = {f.relative_to(source).as_posix(): digest(f)
                  for f in source.rglob("*") if f.is_file()}
        need(actual == original | delta, "unreported change in source tree")
        need(actual["Cargo.lock"] == original["Cargo.lock"], "lockfile")
        unchanged = sum(v == actual[k] for k, v in original.items())
        return dict(kind=kind, total=len(actual), unchanged=unchanged,
                    modified=len(original)-unchanged, added=len(actual)-len(original),
                    assembled_sha256=sha256(encode(actual)).hexdigest(),
                    inputs={name: digest(directory / name) for name in records},
                    unchanged_dependencies=True, changed_paths=sorted(delta))


def run(config, out):
    _, files = seal()
    builds = read(config)
    result = {k: reconstruct(k, DATA / builds[k]["build"], files) for k in ("P", "C1")}
    emit(out, result)
    print({k: (v["modified"], v["added"], v["assembled_sha256"]) for k,v in result.items()})


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("config", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    run(args.config, args.output)
