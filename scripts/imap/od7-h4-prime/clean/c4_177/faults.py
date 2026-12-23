"""Fault controls against a local short position in disposable copies, without GETs."""
import argparse
import json
from pathlib import Path
import tempfile
import shutil
import loopback
import matrix


def check(section):
    row = matrix.roster()[0]
    name = row.attempt_id
    target = section/"functional-01"/name
    build = section/"rust02"
    result = {}
    loopback.validate_position(target.parent, build, row)
    faults = ("truncated", "missing", "no-ack", "cpu-error", "missing-done",
              "wrong-value", "wrong-position", "owner-prefix", "bad-clock")
    for mode in faults:
        with tempfile.TemporaryDirectory(dir=section) as work:
            root = Path(work).resolve()
            copy = root/name
            # Copy only primary records, never a confirmation.
            shutil.copytree(target, copy, ignore=shutil.ignore_patterns("confirmed.json"))
            block = copy/"evidence/block-001"
            path = block/"measurement.json"
            raw = loopback.read(path)
            if mode == "truncated":
                path.write_bytes(path.read_bytes()[:30])
            elif mode == "missing":
                path.unlink()
            elif mode == "no-ack":
                (block/"quickack-block-001-measurement.json").unlink()
            elif mode == "cpu-error":
                raw["resources"]["window_end"][1]["usage"] = {"Err":"synthetic missing stat"}
            elif mode == "missing-done":
                raw["reaps"].pop()
            elif mode == "wrong-value":
                raw["phase"]["attempts"][14]["observed_value_sha256"] = "0"*64
            elif mode == "wrong-position":
                path = block/"result.json"
                raw = loopback.read(path)
                raw["position"] = matrix.roster()[1].attempt_id
            elif mode == "owner-prefix":
                path = block/"owners-preload.json"
                raw = loopback.read(path)
                raw["Ok"]["passed"] = False
            elif mode == "bad-clock":
                raw["phase"]["attempts"][0]["scheduled_ns"] = 1
            if mode not in ("truncated","missing","no-ack"):
                path.write_text(json.dumps(raw),encoding="utf-8")
            # In addition to broken file hashes, exercise corrupt exports with
            # internally matching file manifests. Never edit the original data.
            if mode not in ("truncated","missing"):
                files = sorted(p for p in copy.rglob("*") if p.is_file()
                               and p.name not in ("SHA256SUMS","reserved.json"))
                (copy/"SHA256SUMS").write_text("".join(
                    loopback.sha(p)+"  "+p.relative_to(copy).as_posix()+"\n" for p in files),encoding="utf8")
            try:
                loopback.validate_position(root,build,row)
            except (ValueError, KeyError, TypeError, IndexError, OSError) as exc:
                result[mode] = f"{type(exc).__name__} {exc}"
                print(mode, result[mode], flush=True)
            else:
                raise RuntimeError(f"accepted corrupted block in {mode}")
            matrix.need(not (copy/"confirmed.json").exists(), "unexpected confirmation")
    return result



def journal_controls(section):
    """Exercise the actual advancement function with a file-only test double."""
    rows = matrix.roster()[:2]
    first, second = (row.attempt_id for row in rows)
    origin = section/"functional-01"
    build = section/"rust02"
    refs = {row.attempt_id+".json": loopback.sha(build/"export"/(row.attempt_id+".json")) for row in rows}
    defects = {}
    for fault in ("cpu-before-confirm", "lost-reply", "missing-on-resume", "changed-on-resume", "clean-resume"):
        with tempfile.TemporaryDirectory(dir=section) as temp:
            path = Path(temp).resolve()
            work = path/"work"
            work.mkdir()
            out = path/"journal"
            out.mkdir()
            shutil.copyfile(origin/"inputs.json",out/"inputs.json")
            calls = []

            def local_copy(name, scratch, evidence, dest):
                calls.append(name)
                for p in (origin/name).iterdir():
                    if p.name in ("reserved.json","confirmed.json"):
                        continue
                    if p.is_dir():
                        shutil.copytree(p,dest/p.name)
                    else:
                        shutil.copyfile(p,dest/p.name)
                block = dest/"evidence/block-001"
                if fault == "cpu-before-confirm":
                    file = block/"measurement.json"
                    raw = loopback.read(file)
                    raw["resources"]["window_end"][2]["usage"] = {"Err":"synthetic missing stat"}
                    file.write_text(json.dumps(raw),encoding="utf-8")
                    files = sorted(p for p in dest.rglob("*") if p.is_file()
                                   and p.name not in ("SHA256SUMS","reserved.json"))
                    (dest/"SHA256SUMS").write_text("".join(
                        loopback.sha(p)+"  "+p.relative_to(dest).as_posix()+"\n" for p in files),encoding="utf8")
                if fault == "lost-reply":
                    raise TimeoutError("synthetic response loss")

            if fault.endswith("resume"):
                loopback.advance(build,work,out,rows[:1],refs,local_copy)
                primary = out/first/"evidence/block-001/measurement.json"
                if fault == "missing-on-resume":
                    primary.unlink()
                if fault == "changed-on-resume":
                    primary.write_bytes(b"{}")
            try:
                loopback.advance(build,work,out,rows,refs,local_copy)
            except (ValueError, TimeoutError) as err:
                matrix.need(fault != "clean-resume", str(err))
                defects[fault] = str(err)
            else:
                matrix.need(fault == "clean-resume" and calls == [first,second] and
                            (out/second/"confirmed.json").is_file(), "wrong continuation")
                defects[fault] = "one call per key"
                continue
            matrix.need(calls == [first] and (out/first/"reserved.json").is_file()
                        and (out/first/"confirmed.json").exists() == fault.endswith("resume")
                        and not (out/second).exists(), "unexpected confirmation or dependent reservation")
            # A retry cannot reissue an uncertain key or step over damaged evidence.
            try:
                loopback.advance(build,work,out,rows,refs,local_copy)
            except (ValueError, OSError):
                pass
            else:
                raise RuntimeError("unexpected retry")
            matrix.need(calls == [first] and not (out/second).exists(), "retried or bypassed a key")
            print(fault, defects[fault], "no dependent reservation, no retry", flush=True)
    return defects


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("section",type=Path)
    cli.add_argument("output",type=Path)
    args = cli.parse_args()
    matrix.save(args.output,dict(blocks=check(args.section.resolve()),
                                 journal=journal_controls(args.section.resolve())))
