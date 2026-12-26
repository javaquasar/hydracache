"""Stage only the Raft stores of the two pinned PLAN-005 archives for local inspection."""
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile
import zipfile


def checked(path, expected):
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError("unexpected archive")
    return path


def main(source, out):
    if not __debug__:
        raise RuntimeError("run without -O")
    raw = checked(source / "measurements.zip",
                  "54e86658729cd5bcec83aa782e3fec775a81d6d35754a30b19735ec38202d34b")
    cold = checked(source / "cold-volumes.tar.gz",
                   "69d5b4325d812d8af60e27a0c08a293e719a3a4ef0a6c7f014220cbd8fab4221")
    out.mkdir()
    with zipfile.ZipFile(raw) as z, tarfile.open(cold) as t:
        assert len(t.getnames()) == len(set(t.getnames()))
        failures = 0
        for case in ["r0", "r1a", "r2a", "r1b", "r2b"]:
            registration = json.loads(z.read(case + "/timeline.jsonl").splitlines()[0])
            assert registration["stage"] == "registration"
            names = registration["data"]["members"]
            assert len(set(names)) == len(names) == 3
            voters = []
            refusals = []
            for slot, name in enumerate(names):
                base = f"{case}/processes/{name}/"
                identity = json.load(t.extractfile(base + "node-identity.json"))
                assert identity["node_id"] == name
                voters.append(identity["raft_node_id"])
                dest = out / case / str(slot)
                (dest / "blobs").mkdir(parents=True)
                for item in t:
                    if not item.name.startswith(base + "raft-log/") or not item.isfile():
                        continue
                    key = item.name[len(base + "raft-log/"):]
                    assert re.fullmatch(r"db|conf|blobs/[0-9]+", key)
                    with (dest / key).open("xb") as f:
                        f.write(t.extractfile(item).read())
                assert all((dest / k).stat().st_size for k in ["db", "conf"])
                rows = z.read(f"{case}/processes/member-{slot}.log").decode().splitlines()
                for row in rows:
                    if "M3_P5 stage=epoch_refusal " not in row:
                        continue
                    values = dict(re.findall(r"\b(\w+)=([a-z0-9]+)", row))
                    assert all(values[k] == "true" for k in ["exact", "roles", "members", "live"])
                    assert values["committed"] == values["applied"]
                    assert [values[k] for k in ["term", "old", "new", "v"]] == ["1", "3", "4", "2"]
                    print(case, slot, "refusal term=1", "applied=" + values["applied"])
                    assert re.fullmatch(r"[a-f0-9]{64}", values["digest"])
                    refusals.append(f'{slot} {values["p"]} {values["applied"]} {values["digest"]}')
                    failures += 1
            assert len(set(voters)) == 3 and all(isinstance(v, int) and v > 0 for v in voters)
            (out / case / "voters").write_text(" ".join(map(str, voters)), encoding="ascii")
            (out / case / "refusals").write_text("\n".join(refusals), encoding="ascii")
        assert failures == 5


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
