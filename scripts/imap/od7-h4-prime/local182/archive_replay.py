"""§182. Recover archived TSV and GET identities, then verify the new window's actual output."""
import argparse
from collections import Counter
import csv
from hashlib import sha256
import io
import json
from pathlib import Path
import sys
import tarfile
import zipfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "local181"))
sys.path.insert(0, str(HERE.parent / "repeat"))
import marker_replay as old
import reader as previous

DOC = old.DOC / "od7-local-181"
RAW = ("t05-server-legacy", "t06-server-buffered")
PROJECTION = tuple(f"plain-e-linux-{s}-{n}-p" for s in ("both", "server") for n in (1, 2))
TAGS = RAW + PROJECTION
VALUE = "005b6774edce2ecfaa4cf78bf8090daa36cbca5d10b70bd28b855952c10a5698"
EXPORTED = previous.SERVER_EVENTS | {
    "send_started", "send_finished", "send_cancelled", "owner_read", "index_done",
    "index_timeout", "index_unavailable",
}
load, save, need = old.json_file, old.emit, old.check


def identity(measurement, size=12288):
    sdk = measurement["transport"] is not None
    stamps = measurement["transport"] if sdk else measurement["request_identities"]
    attempts = measurement["phase"]["attempts"]
    need(measurement["passed"] is True and measurement["phase"]["planned"] == size
         and len(attempts) == size and stamps.get("repeated_stages", 0) == 0, "phase size")
    pairs = []
    for index, (req, tag) in enumerate(zip(attempts, stamps["rows"], strict=True)):
        owner = req["owner_slot"]
        need(type(owner) is int and owner in range(3) and req["endpoint_slot"] == owner
             and req["id"] == index == tag["id"] and tag["generation"] == 75001 + owner
             and type(tag["correlation"]) is int and tag["correlation"] > 0
             and not req["issue"] and not req["primary"]["issue"]
             and req["observed_value_sha256"] == VALUE, "wrong ID, route, Value or result")
        pairs.append([index, owner, tag["generation"], tag["correlation"]])
    need(len({tuple(x[2:]) for x in pairs}) == len(pairs), "repeated GET identity")
    return {"sdk": sdk, "ids": pairs}


def read_inputs(tag, bundle):
    # The outer archive, its receipt, and every consumed slot/block are bound separately.
    if tag in RAW:
        source = old.S162 / (tag + ".tar.gz")
        digest = old.sha(source)
        control, = (c for c in load(old.DOC/"od7-local-162/checks.json")["cases"] if c["tag"] == tag)
        need(digest == control["sha256"] == load(source.with_suffix("").with_suffix(".json"))["sha256"],
             "§162 tar digest")
        tar = tarfile.open(source, "r|gz")
    else:
        prefix = f"rplain-01-p/attempts/{tag}/archive/"
        receipt = json.loads(bundle.read(prefix+"verified-transfer.json"))
        data = bundle.read(prefix+"evidence.tar.gz")
        digest = old.digest(data)
        need(digest == receipt["archive_sha256"], "§161 archive")
        tar = tarfile.open(mode="r|gz", fileobj=io.BytesIO(data))
    with tar:
        manifest = tar.next()
        text = tar.extractfile(manifest).read()
        if tag in RAW:
            need(manifest.name == "SHA256SUMS", "missing index")
            lines = text.decode("ascii").splitlines()
            hashes = {line[66:]:line[:64] for line in lines}
            need(len(lines) == len(hashes), "repeated manifest key")
        else:
            need(manifest.name == "export-receipt.json" and old.digest(text) == receipt["manifest_sha256"],
                 "export manifest")
            hashes = {p:v["sha256"] for p,v in json.loads(text)["files"].items()}
        seen, marks, phases, cpu, raw = set(), {}, {}, {}, {}
        for m in tar:
            if not m.isfile():
                continue
            need(m.name not in seen, "duplicate archive member")
            seen.add(m.name)
            block, proc = old.BLOCK.fullmatch(m.name), old.CPU.fullmatch(m.name)
            if not (block or proc or m.name in old.RAW):
                continue
            body = tar.extractfile(m).read()
            need(old.digest(body) == hashes[m.name], "input changed")
            if block:
                i = int(block[1])
                doc = json.loads(body)
                need(doc["index"] == i and doc["passed"] and doc["placement_stable"], "block")
                marks[i] = doc["server_marks"]
                if doc["marked"]:
                    phases[i] = identity(doc["measurement"])
                    need(bool(marks[i]["receipts"]), "missing capture")
                else:
                    need(not marks[i] or (not marks[i]["rows"] and not marks[i]["receipts"]), "OFF")
                del doc
            elif proc:
                frames = json.loads(body)["boundaries"]
                def pids(edge):
                    return [r.get("Ok", {}).get("pid") for r in frames[edge]["reactors"]]
                if None not in pids("before"):
                    ids = pids("before")
                    need(len(set(ids)) == 3 and ids == pids("window_end") == pids("after"), "PIDs")
                    cpu[int(proc[1])] = ids
            else:
                raw[m.name] = body
        need(set(marks) == set(range(8)) and len(phases) == 4, "incomplete run")
        need(set(raw) == (set(old.RAW) if tag in RAW else set()), "wrong archive scope")
        return digest, marks, phases, cpu, raw


def slot_name(tag, index, slot):
    return f"{tag}-b{index:02}-s{slot}.tsv"


def prepare(out):
    out.mkdir()
    with (DOC/"tables/windows.csv").open("r", encoding="utf-8") as inp:
        expected = {(r["attempt"],int(r["block"]),int(r["slot"])):r for r in csv.DictReader(inp)}
    need(len(expected) == 72, "reference roster")
    pin, = (p for p in load(old.DOC/"od7-local-161/verification.json")["parts"]
            if p["file"] == old.S161.name)
    need(old.sha(old.S161) == pin["sha256"], "observation ZIP")
    windows = []
    with zipfile.ZipFile(old.S161) as bundle:
        for tag in TAGS:
            digest, marks, phases, cpu, raw = read_inputs(tag, bundle)
            for info, data in old.datasets(marks, cpu, raw):
                i, s = info["block"], info["slot"]
                ref = expected.pop((tag,i,s))
                need(ref["sha256"] == info["sha256"] and int(ref["input_rows"]) == info["rows"]
                     and int(ref["input_bytes"]) == len(data) and int(ref["epoch"]) == info["epoch"],
                     "§181 comparison")
                projected = [row for row in marks[i]["rows"] if row["slot"] == s]
                name = slot_name(tag,i,s)
                with (out / name).open("xb") as f:
                    f.write(data)
                windows.append(dict(info, tag=tag, name=name, archive_sha256=digest,
                                    projected_sha256=encoded_rows(projected)))
            for i,phase in phases.items():
                save(out / f"{tag}-b{i:02}.json", phase)
            print(tag, "marked blocks", sorted(phases), flush=True)
            del raw, marks, phases
    need(not expected, "missing reference")
    hashes = {f.name:old.sha(f) for f in out.glob("*.json")}
    need(len(hashes) == 24, "ID files")
    save(out/"plan.json", {"windows":windows,"identities":hashes})


def encoded_rows(rows):
    h = sha256()
    for r in rows:
        h.update(("\t".join([str(r["server_mono_ns"]),r["event"],r["context"],*r["fields"]]) + "\n").encode())
    return h.hexdigest()


if __name__ == "__main__":
    prepare(Path(sys.argv[1]))
