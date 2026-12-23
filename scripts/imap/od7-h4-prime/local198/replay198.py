"""Recheck the sealed §198 exchange and derive §195 anchors without starting a server."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from import198 import HERE, c1, fixture_context, import_run
from anchors197 import digest, extract, require, write
from model197 import model_context

DATA = Path("target/od7-pipeline-075/section-198")
RUN = DATA / "exchange-02"
OLD = DATA.with_name("section-195") / "attempt-01"


def read(path):
    return json.loads(path.read_bytes())


def check_archive():
    manifest = read(OLD / "source.json")
    kit = read(Path("docs/testing/imap/0.75/od7-local-195/verification.json"))
    require(digest((OLD / "source.json").read_bytes()) == kit["export"]["source_sha256"], "old manifest")
    builds = kit["after"]["builds"]
    fixture = next(h for k, h in builds.items() if k.startswith("hc2_daemon"))
    root, diag = OLD / "evidence", OLD / "diag"
    result = c1.series_run(root, diag, manifest["series_sha256"], builds["hydracache-server"], fixture)
    series = read(root / "h6-series.json")
    require(result["passed"] is False and "cpu198_index_sha256" not in series, "archived AA")
    placement = root / "placement.json"
    require(digest(placement.read_bytes()) == manifest["files"]["evidence"]["placement.json"][1],
            "placement")
    expected = read(DATA / "importer/archive-02.json")["expected_contexts"]
    for block, ctx in zip(result["blocks"], expected, strict=True):
        limits = {k: ctx[k] for k in ("max_sweep_ns", "max_extra_ns")}
        actual = fixture_context(root, diag, block, series, read(root / "grid.json"),
                                 read(placement), limits)
        require(actual == ctx, "archive context")
    return expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    out = parser.parse_args().out
    out.mkdir()
    reg = read(DATA / "registration.json")
    for key, pin in reg["files"].items():
        require(digest(Path(key).read_bytes()) == pin, "registration: " + key)
    with (out / "tests.log").open("xb") as log:
        subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-v", "-s", HERE],
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    expected = check_archive()
    model = model_context(extract(), 1)
    spec = read(RUN / "input.json")
    require(spec["binding"] == model["binding"], "model identity")
    init = dict(binding=model["binding"], limits=spec["limits"], op="init", index=0)
    init_pin = digest(json.dumps(init, sort_keys=True, separators=(",", ":")).encode())
    require(init_pin == spec["init_sha256"] == reg["init_sha256"], "init pin")
    result = import_run(RUN / "cpu-198", reg["index_sha256"], init_pin, "synthetic")
    require(result == read(DATA / "coordinator/import-01/run.log") and result["valid"]
            and result["aa_passed"] is None and not result["release_eligible"]
            and not result["new_load_admitted"] and len(result["blocks"]) == 8, "import")
    checkpoints = []
    for observed, archived in zip(result["blocks"], expected, strict=True):
        index = observed["index"]
        events = read(RUN / f"cpu-198/{index:03}/controller.json")["events"]
        ctx = json.loads(events[2]["request"])["context"]
        require(ctx["start_ns"] == ctx["bridge_ns"] + 20_000_000, "model lead")
        require(all(ctx[k] == archived[k] for k in ("issued", "warm", "scored", "drained")),
                "model counts")
        checkpoints.append(dict(index=index, before_margin_ns=ctx["bridge_ns"]-events[0]["ack_ns"],
                                after_margin_ns=ctx["gate_ns"]-events[1]["ack_ns"],
                                flush_margin_ns=events[2]["sent_ns"]-ctx["after_ns"]))
    for label in ("abort-after", "lost-after"):
        path = RUN / label
        require(read(path / "phase-model.json") == {"model": True, "ids": [0, 1]}, "lost ledger")
        cpu = path / "cpu-198"
        folder = cpu / "001"
        events = read(folder / "controller.json")
        require(events["error"] and len(events["events"]) == 2 and not (cpu / "index.json").exists()
                and not (cpu / "002").exists(), "partial journal")
        require((events["events"][1]["response"] is None) == (label == "lost-after"), "lost ACK")
        partial = folder / "incomplete"
        require(not read(partial / "failure.json")["release_eligible"], "partial admission")
        for event, side in zip(events["events"], ("before", "after"), strict=True):
            raw = partial / (side + ".json")
            require(read(raw)["side"] == side, "incomplete side")
            if event["response"]:
                require(digest(raw.read_bytes()) == json.loads(event["response"])["sha256"],
                        "partial receipt")
        try:
            import_run(cpu, reg["index_sha256"], init_pin, "synthetic")
        except ValueError as error:
            require("index.json" in str(error), "unexpected failure")
        else:
            raise ValueError("partial accepted")
    write(out / "checkpoints.json", checkpoints)
    write(out / "import.json", result)
    print("OK: 8 archive contexts, 8 synthetic blocks, 24 boundary/export ACKs,"
          " 2 incomplete sessions rejected with both snapshots and model ledger preserved.")
    print("No load, no new A/A result, no authorization.")


if __name__ == "__main__":
    main()
