"""Read existing public §195 time fences, never invent historical CPU counters."""
import argparse
import hashlib
import json
import os
from pathlib import Path

from snapshot197 import snapshot

RUN = Path("target/od7-pipeline-075/section-195/attempt-01")
KIT = Path("docs/testing/imap/0.75/od7-local-195/verification.json")
PIN = "5fc503465ddf0479b13ab65f3ca6c89180c638db0afc2dc7c59d6e87f0d1c8e3"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def read(path, pin):
    raw = path.read_bytes()
    require(digest(raw) == pin, f"hash: {path.name}")
    return json.loads(raw)


def write(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(data, out, sort_keys=True, indent=2)
        out.write("\n")
    return digest(path.read_bytes())


def extract():
    old = read(KIT, PIN)
    inv = read(RUN/"source.json", old["export"]["source_sha256"])
    reg = read(RUN/"registration.json",old["after"]["registration_sha256"])

    def checked(group, name):
        return read(RUN/group/name, inv["files"][group][name][1])

    placed = checked("evidence","placement.json")
    series = checked("evidence","h6-series.json")
    require(inv["series_sha256"] == old["gate"]["series_sha256"]
            == inv["files"]["evidence"]["h6-series.json"][1], "series digest")
    require(series["run_id"] == placed["registration_sha256"] == old["grid_registration"]
            and series["position"] == "aa" and placed["variant"] == "C"
            and placed["map_sha256"] == reg["R11"] and placed["leader"] == 2, "registration")
    result = []
    for i, (ref, block) in enumerate(zip(series["blocks"], old["blocks"], strict=True),1):
        name = f"block-{i:03}/c1-off/h6-block.json"
        raw = checked("evidence",name)
        wn = f"window-{i:03}-measurement.json"
        gn = f"h4-gate-{2*i:03}.json"
        window, gate = checked("diag",wn), checked("diag",gn)
        require(ref["sha256"] == inv["files"]["evidence"][name][1] and
                all(inv["files"]["diag"][k][1] == series["diag_files"][k] for k in (wn,gn)), "block pins")
        ident = window["clock_identity"]
        require(digest((ident["boot_id"]+"\n").encode()) == reg["boot"]
                and ident["clock"]=="CLOCK_MONOTONIC", "boot or clock")
        require(i == ref["index"] == raw["index"] == block["index"] == window["block_index"]
                and raw["run_id"] == series["run_id"] and raw["position"]=="aa"
                and raw["marked"] is False and window["marked"] is False and gate["epoch"] == i*2
                and gate["enabled"] is False and gate["issue"] is None, "OFF position")
        require(raw["issued"] == block["issued"] == block["scored"]+block["warm"]+block["drained"]
                and block["drained"] == 1 and block["last_done_ns"]>=32_000_000_000, "issued or drain")
        c = window["clock"]
        first = max(t["sampled_mono_ns"] for t in raw["connections_before"])
        last = min(t["sampled_mono_ns"] for t in raw["connections_after"])
        drain = window["drain_completed_observed_mono_ns"]
        gate_start = gate["request_started_mono_ns"]
        require(first <= c["bridge_before_ns"] <= c["bridge_after_ns"] < c["start_mono_ns"]
                == block["start_mono_ns"] and c["start_mono_ns"]+32_000_000_000 <= drain
                <= gate_start <= last, "time fences")
        result.append(dict(index=i,issued=block["issued"],scored=block["scored"],warm=block["warm"],
                           drained=1,clock=ident["clock"],time_namespace=ident["time_namespace"],
                           connected_ns=first,bridge_ns=c["bridge_before_ns"],start_ns=c["start_mono_ns"],
                           lead_ns=c["start_lead_ns"],drain_ns=drain,gate_ns=gate_start,after_ns=last,
                           pre_upper_bound_ns=c["bridge_before_ns"]-first,post_upper_bound_ns=gate_start-drain))
    require(len(result)==8 and sum(x["issued"] for x in result)==231176, "series length")
    return dict(blocks=result,source_series=inv["series_sha256"],placement=placed,boot_sha256=reg["boot"],
                release_eligible=False,cpu_snapshots_present=False)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out",type=Path)
    parser.add_argument("--self-observation",type=Path,help="Linux only, observe the offline reader itself")
    args=parser.parse_args()
    if args.self_observation:
        before=snapshot({"self":os.getpid()})
    result=extract()
    if args.self_observation:
        after=snapshot({"self":os.getpid()})
        write(args.self_observation,dict(scope="offline archive reader only",before=before,after=after,
                                        files={p.name:digest(p.read_bytes()) for p in (Path(__file__),
                                               Path(__file__).with_name("snapshot197.py"))}))
    print("anchors",write(args.out,result))
