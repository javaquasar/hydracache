"""Recheck both sealed parents and compose only the four registered crossover positions."""
from pathlib import Path
import sys
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from order176d import matrix as m
from order176e import s2_adapter as ap, stops
from order176f import calibration as ca
from order176g import transition as previous, gates as prior_gates, verify_dispatch

SCOPE = "order176e-176h"
STAGE = SCOPE + "-comparison"
NAMES = ("comparison-1-original", "comparison-1-cap4", "comparison-2-cap4", "comparison-2-original")
PARENT = previous.STAGE
OWNER = "fc6cf3be863fba197cb84b709057a094c74411e980117885b248ed5be120b2e7"
MANIFEST = "1e57d8d36c4f9bc4c7f13e6c61ef0fe7effa819d3ffd414254b63d44756433b2"
FINAL = "d7edadf50aa0056e8f0bb85ff8f3cf073ae574f0287e83a9e11eeb36218234c2"
ROOT = previous.ROOT
read, need, sha, hashes = m.read, m.need, m.sha, previous.hashes


def pins(section):
    owner = section / "boundary.json"
    manifest = section / "coordinator/prior-manifest.json"
    need(sha(owner) == OWNER and sha(manifest) == MANIFEST, "changed owner or archive manifest")
    auth = read(owner)
    need(auth["scope"] == STAGE and auth["approved"] == list(NAMES)
         and auth["comparison"] is auth["stage_approval_only"] is True and auth["previous_sha256"] == FINAL
         and not any(auth[n] for n in ("qualification", "production_changes", "commit", "push")), "owner scope")
    parent = section.parent / "section-176g"
    phase = parent / PARENT
    need(sha(parent / "accepted-series.json") == FINAL and sha(phase / "seal.json") == auth["parent_seal_sha256"]
         and all(sha(phase / key) == value for key, value in read(phase / "seal.json").items()), "A/A seal")
    return section.parent / "section-176f", phase, auth


def reports(section):
    old = section.parent / "section-176f"
    prior = section.parent / "section-176g"
    data = [read(old / "tester" / (v + "-closed-01.json")) for v in ("original", "cap4")]
    data.extend(read(prior / "accepted" / n / "closed-reader.json") for n in previous.NAMES)
    return data


def history(section):
    old, phase, auth = pins(section)
    parent = phase.parent
    terminal = read(parent / "accepted-series.json")
    parent_link = read(parent / "transition.json")
    prior = prior_gates.history(parent, parent_link)
    signed = reports(section)[:2]
    evidence = list(parent_link["evidence"])
    need([r["position"] for r in terminal["history"]] == list(previous.NAMES), "A/A order")
    for i, record in enumerate(terminal["history"]):
        name = record["position"]
        loc = parent / "accepted" / name
        folder = phase / "attempts" / name
        need(sha(loc / "closed.json") == record["seal"], "closed digest")
        close = read(loc / "closed.json")
        need(close["previous"] == terminal["history"][:i] and close["result"] == "PASS"
             and all(sha(loc / key) == val for key, val in close["reports"].items())
             and sha(parent / "issued" / (name+".json")) == close["marker"], "changed parent record")
        primary = read(loc / "primary.json")
        second = read(loc / "closed-reader.json")
        checks = prior_gates.same_reports(name, primary, second, True)
        need(checks == close["checks"] and len(checks) == 6 and all(c["passed"] for c in checks), "A/A failure")
        prior_gates.chronology(signed, second)
        signed.append(second)
        stops.check_cleanup(folder, primary["transfer"])
        proof = dict(position=name, report=sha(loc / "closed-reader.json"), primary=sha(loc / "primary.json"),
                     cleanup=sha(folder / "journal/journal-disposal.json"), marker=close["marker"],
                     archive=sha(folder / "archive/evidence.tar.gz"), export=sha(folder / "archive/data/export-receipt.json"),
                     seal=record["seal"], s2_id=second["s2_id"])
        need(proof["archive"] == second["archive_sha256"] and proof["export"] == second["transfer_manifest_sha256"]
             and proof["cleanup"] == second["cleanup"]["receipt_sha256"], "parent archive or cleanup")
        evidence.append(proof)
        prior.append(primary["outcome"])
    need(len(evidence) == 10 and len(set(p["s2_id"] for p in evidence)) == 10, "incomplete prior series")
    return prior, evidence


def replay(section):
    old, phase, auth = pins(section)
    parent = phase.parent
    need(verify_dispatch.verify(parent, FINAL, True) == read(parent / "dispatch-verified.json"), "parent dispatch")
    prior, evidence = history(section)
    admission = read(parent / "transition.json")
    trial = read(parent / "local-01.json")
    adapter, ctrl, _, _, _ = previous.compose(parent, prior_gates.HANDOFF, trial["inputs"])
    need(ctrl.__controller_bytes__ == (phase / "controller.py").read_bytes()
         and adapter.protocol == trial["protocol"], "parent controller")
    terminal = read(parent / "accepted-series.json")
    previous_verdict = prior_gates.decide(adapter.rows, prior)
    need(previous_verdict == terminal["decision"] and previous_verdict["aa_passed"]
         and previous_verdict["next_position"] is None and not previous_verdict["authorized_for_comparison"],
         "parent closure")
    full = stops.decide(adapter.rows, prior)
    need(full["next_position"] == NAMES[0] and len(full["checks"]) == 48 and full["envelope"] == admission["forecast"],
         "no comparison successor")
    return dict(owner=OWNER, scope=STAGE, series=list(NAMES), qualification=False, comparison=True,
                prior_stage=sha(phase / "registration.json"), prior_seal=auth["parent_seal_sha256"],
                prior_controller=sha(phase / "controller.py"), prior_protocol=adapter.protocol, prior_decision=FINAL,
                global_registration=ap.digest(adapter.registration), matrix=m.MATRIX_SHA, map_sha256=m.MAP,
                build=admission["build"], source=ca.LOCK, overlay=admission["overlay"],
                forecast=admission["forecast"], evidence=evidence, checks=full["checks"], plan=auth["stage_plan_sha256"],
                parent_transition=prior_gates.HANDOFF)


def envelope(transition):
    forecast = transition["forecast"]
    return dict(budget=forecast["budget"], scratch=forecast["scratch"])


def compose(section, handoff, inputs):
    old, phase, owner = pins(section)
    frozen = old / "rust01/export"
    need(sha(section / "transition.json") == handoff, "transition SHA differs")
    transition = read(section / "transition.json")
    authority = read(phase / "authority.json")
    build = read(old / "build/build-receipt.json")
    need(transition["owner"] == OWNER and transition["plan"] == owner["stage_plan_sha256"]
         and transition["scope"] == STAGE and transition["series"] == list(NAMES)
         and transition["prior_stage"] == sha(phase / "registration.json")
         and transition["build"] == ap.digest(build) and transition["map_sha256"] == m.MAP
         and transition["source"] == ca.LOCK and transition["matrix"] == m.MATRIX_SHA, "wrong transition")
    module = ca.definition(old)
    module.OWNER_PIN = ap.digest(authority)
    module.SUFFIX = {"comparison": "comparison"}
    parent_pins = module.pins
    paths = [HERE / p for p in inputs] + [section / "transition.json", section / "boundary.json"]

    def dependencies():
        need(all(sha(HERE / n) == value for n,value in inputs.items()), "comparison inputs changed")
        return parent_pins() | {p.resolve().relative_to(ROOT).as_posix(): sha(p) for p in paths}

    module.pins = dependencies
    adapter = module.Adapter(frozen, old / "source-01", build, SCOPE)
    need(ap.digest(adapter.registration) == transition["global_registration"] == authority["registration_sha256"]
         and adapter.registration == read(phase / "global.json") and adapter.protocol != transition["prior_protocol"],
         "registration does not preserve build and matrix")
    code, specs = adapter.compose("comparison", **envelope(transition))
    need([s["attempt_id"] for s in specs] == list(NAMES) and [s["slot"] for s in specs] == list(range(10, 14))
         and all(s["scope"] == STAGE and s["stage"] == "policy_comparison" and s["sensors"] == "off"
                 and s["quickack_variant"] == "E" and s["operations_per_block"] == 12288
                 and s["warmup_operations"] == 1024 and s["map_sha256"] == m.MAP
                 and s["arm_a"] == s["arm_b"] == dict(generator="linux", marked=False) for s in specs),
         "comparison stage shape")
    path = section / STAGE / "controller.py"
    controller = ap.s2.module("_crossover_only", path.resolve(), code)
    controller.__controller_bytes__ = code.encode()
    controller.e_authority(dict(order176e_authority=authority))
    need(controller.TEST == ap.ISSUED and controller.REPEAT_ROWS == specs and
         controller.PRIME_SHA == adapter.protocol and ap.OWNER_PIN is None, "comparison controller changed")
    for spec in specs:
        controller.prime_inputs(spec, STAGE, build)
    return adapter, controller, specs, transition, authority
