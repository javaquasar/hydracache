"""Offline replay of §176h. No launch, network, journal change or stage creation."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from order176h import accept_comparison, gates, independent_comparison, transition, dispatch
from order176e import stops
from order176d.matrix import need, read, same, sha


def run(script, *args):
    subprocess.run([sys.executable, "-B", "-X", "utf8", HERE / script, *args], check=True)


def replay(section, output, digest, jobs):
    # The archived controller is used only for the local parsers and expected matrices.
    source = section / "accepted-series.json"
    need(sha(source) == digest, "wrong final evidence digest")
    final = read(source)
    need(not output.exists() and not output.is_symlink(), "new replay directory required")
    phase = section / transition.STAGE
    frozen = section.parent / "section-176f/rust01/export"
    need(sha(phase / "seal.json") == final["stage_sha256"]
         and sha(phase / "registration.json") == final["registration"]
         and sha(phase / "controller.py") == final["controller"]
         and all(sha(phase / path) == h for path, h in read(phase / "seal.json").items()), "stage seal")
    trial = read(section / "local-01.json")
    same(transition.replay(section), read(section / "transition.json"), "parent history")
    adapter, ctrl, _, link, _ = transition.compose(section, gates.HANDOFF, trial["inputs"])
    need(ctrl.__controller_bytes__ == (phase / "controller.py").read_bytes(), "controller")
    prefix = gates.history(section, link)
    env = transition.envelope(link)
    history = final["history"]
    expected = [r["position"] for r in history]
    need(tuple(expected) == transition.NAMES, "comparison scope")
    output.mkdir()
    observations = output / "observations"
    observations.mkdir()

    def check(entry):
        name = entry["position"]
        loc = section / "accepted" / name
        attempt = phase / "attempts" / name
        need(sha(loc / "closed.json") == entry["seal"], "closed digest")
        seal = read(loc / "closed.json")
        need(seal["files"] == transition.hashes(attempt)
             and all(sha(loc / k) == v for k, v in seal["reports"].items())
             and sha(section / "issued" / (name + ".json")) == seal["marker"], "evidence digests")
        dispatch.verify(section, name, adapter, env, seal, final["stage_sha256"])
        a = accept_comparison.precheck(adapter, ctrl, frozen, phase, name, env)
        same(a, read(loc / "primary.json"), "primary replay " + name)
        stops.check_cleanup(attempt, a["transfer"])
        b = independent_comparison.check_attempt(phase, name, loc / "pin.json", frozen,
                                         pin_sha256=sha(loc / "pin.json"), pending_file=loc / "pending.json",
                                         pending_sha256=sha(loc / "pending.json"),
                                         cleanup_sha256=sha(attempt / "journal/journal-disposal.json"))
        same(b, read(loc / "closed-reader.json"), "independent replay " + name)
        same(gates.same_reports(name, a, b, True), seal["checks"], "paired tests")
        run("periods_comparison.py", attempt, observations / name)
        same(transition.hashes(observations / name), transition.hashes(section / "observations" / name),
             "period replay " + name)
        print(name, "both readers and period tables agree", flush=True)
        return a["outcome"], b

    reports = transition.reports(section)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for a, b in pool.map(check, history):
            need(gates.decide(adapter.rows, prefix)["next_position"] == b["position"], "unexpected position")
            gates.chronology(reports, b)
            reports.append(b)
            prefix.append(a)
    same(gates.decide(adapter.rows, prefix), final["decision"], "stage verdict")
    run("summarize_comparison.py", section, output / "tables")
    run("export_decision.py", section, output / "tables")
    run("match_ids.py", section, output / "matched")
    same(transition.hashes(output / "matched"), transition.hashes(section / "matched-01"), "ID matching")
    run("residuals.py", output / "matched", output / "tables")
    print("PASS", len(history), "complete comparison positions, no issuance")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("section", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("digest", help="expected SHA-256 of accepted-series.json")
    cli.add_argument("--jobs", type=int, choices=range(1, 5), default=1)
    replay(**vars(cli.parse_args()))
