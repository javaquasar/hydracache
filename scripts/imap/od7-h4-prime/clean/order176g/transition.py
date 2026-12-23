"""Validate the immutable calibration history and choose at most one A/A row. No I/O to the stand."""
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from order176d import matrix as m
from order176e import s2_adapter as ap, stops
from order176f import accept, calibration as ca, independent, summarize

SCOPE = "order176e-176g"
STAGE = SCOPE + "-aa"
NAMES = ("aa-1-original", "aa-1-cap4", "aa-2-cap4", "aa-2-original",
         "aa-3-cap4", "aa-3-original", "aa-4-original", "aa-4-cap4")
PARENT = "order176e-176f-cal"
OWNER = "86111a943b6d287602b0aad45b2525b37cae809ba6d62d52b42ec99eb44ef9f6"
MANIFEST = "f2a2f53242b7718faa385db8c09d440608141cc2ff3500636c127fcec5184722"
ROOT = ap.s2.ctl.ROOT
read, need, sha = m.read, m.need, m.sha


def hashes(folder):
    result = {}
    base = folder.resolve()
    for item in sorted(folder.rglob("*")):
        need(not item.is_symlink() and item.resolve().is_relative_to(base), "unexpected indirect path")
        if item.is_file():
            result[item.relative_to(folder).as_posix()] = sha(item)
    return result


def pins(section):
    boundary = section / "boundary.json"
    manifest = section / "coordinator/prior-manifest.json"
    need(sha(boundary) == OWNER and sha(manifest) == MANIFEST, "changed owner or archive manifest")
    owner, prior = read(boundary), read(manifest)
    need(owner["scope"] == STAGE and owner["approved"] == list(NAMES) and owner["stage_approval_only"] is True
         and not any(owner[n] for n in ("comparison", "qualification", "production_changes", "commit", "push")),
         "unapproved stage scope")
    old = section.parent / "section-176f"
    phase = old / PARENT
    fixed = [old / n for n in ("forecast-02.json", "original-accepted.json", "cap4-accepted.json",
             "candidate-02.json", "session.txt", "source-01/source-lock.json", "source-01/source.tar.gz",
             "build/build-receipt.json", "developer/postprocess.py", "tester/forecast-01.json")]
    fixed += [phase / n for n in ("global.json", "authority.json", "controller.py", "registration.json",
                                  "seal.json", "anchors.json", "preflight.json", "launcher-check.json")]
    for name in ca.fix.SLOTS:
        fixed += [old / "issued" / (name+".json"), old / "developer" / name / "pin.json",
                  old / "developer" / name / "closed.json", old / "developer" / name / "precheck.json",
                  old / "tester" / (name.split("-")[-1]+"-closed-01.json")]
    need(all(sha(p) == prior[p.resolve().relative_to(ROOT).as_posix()] for p in fixed),
         "changed calibration evidence")
    need({p.stem for p in (old / "issued").iterdir()} == set(ca.fix.SLOTS)
         and {p.name for p in (phase / "attempts").iterdir()} == set(ca.fix.SLOTS)
         and sha(phase / "seal.json") == owner["parent_seal_sha256"]
         and all(sha(phase / n) == h for n,h in read(phase / "seal.json").items()), "calibration seal")
    return old, phase, owner


def replay(section):
    """Use the accepted controller and the two independent closed-report hashes without rewriting them."""
    old, phase, owner = pins(section)
    frozen = old / "rust01/export"
    lock = ca.source_check(old / "source-01")
    build = read(old / "build/build-receipt.json")
    module = ca.definition(old)
    need(module.pins() == read(old / "candidate-02.json")["inputs"], "old inputs differ")
    authority = read(phase / "authority.json")
    module.OWNER_PIN = ap.digest(authority)
    adapter = module.Adapter(frozen, old / "source-01", build, ca.SCOPE)
    code, specs = ca.shape(adapter)
    path = phase / "controller.py"
    need(code.encode() == path.read_bytes() and adapter.registration == read(phase / "global.json")
         and adapter.protocol == read(phase / "anchors.json")["protocol"], "old controller differs")
    ctl = ap.s2.module("_accepted_calibrations", path.resolve(), code)
    ctl.__controller_bytes__ = code.encode()
    ctl.e_authority({"order176e_authority": authority})
    post = old / "developer/postprocess.py"
    reader = ap.s2.module("_prior_reader", post.resolve(), post.read_text("utf8"))
    results, reports, evidence = [], [], []
    for i, spec in enumerate(specs):
        name = spec["attempt_id"]
        report = old / "tester" / (name.split("-")[-1] + "-closed-01.json")
        marker = old / "issued" / (name+".json")
        folder = phase / "attempts" / name
        dev = old / "developer" / name
        datum = reader.rechecked_position(adapter, ctl, frozen, phase, name, marker)
        signed = reader.independent_report(name, datum, report, summarize.SHA[i], closed=True)
        args = {} if not i else dict(prior_file=reports[0], prior_sha256=summarize.SHA[0])
        need(independent.attempt(phase, name, dev / "pin.json", frozen, **args) == signed,
             "old independent replay differs")
        native = stops.receive(folder, ctl, frozen, datum["pin"], datum["identity"], datum["transfer"])
        closed = read(dev / "closed.json")
        cleanup = sha(folder / "journal/journal-disposal.json")
        need(closed == native | dict(independent_report_sha256=sha(report), cleanup_receipt_sha256=cleanup)
             and signed["cleanup"]["receipt_sha256"] == cleanup and signed["can_advance"] is True,
             "old native acceptance differs")
        results.append(native)
        reports.append(report)
        evidence.append(dict(position=name, report=sha(report), primary=sha(dev / "closed.json"),
                             marker=sha(marker), export=signed["transfer_manifest_sha256"],
                             archive=signed["archive_sha256"], cleanup=cleanup, s2_id=signed["s2_id"],
                             child_incarnations=signed["s2_child_incarnations"], cleanup_utc=signed["cleanup_utc"]))
    expected = independent.forecast(reports, summarize.SHA)
    forecast = stops.forecast(results)
    prior = read(old / "forecast-02.json")
    need(expected == read(old / "tester/forecast-01.json") == prior["forecast"]
         and all(expected[k] == v for k,v in forecast.items()) and all(expected["gates"].values())
         and prior["control_implementation"] == forecast and prior["remaining_authority"] == 0
         and prior["aa_registered"] is prior["execution_authorized"] is prior["qualification"] is False,
         "forecast or prior closure changed")
    need(stops.decide(adapter.rows, results)["next_position"] == NAMES[0], "no A/A successor")
    return dict(owner=OWNER, scope=STAGE, series=list(NAMES), qualification=False, comparison=False,
                prior_stage=sha(phase / "registration.json"), prior_seal=owner["parent_seal_sha256"],
                prior_controller=sha(path), prior_protocol=adapter.protocol, prior_decision=sha(old / "forecast-02.json"),
                global_registration=ap.digest(adapter.registration), matrix=m.MATRIX_SHA, map_sha256=m.MAP,
                build=ap.digest(build), source=ca.LOCK, overlay=lock["diagnostic"]["overlay_sha256"],
                forecast=forecast, evidence=evidence, checks=48, plan=owner["stage_plan_sha256"])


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
    module.SUFFIX = {"aa": "aa"}
    parent_pins = module.pins
    paths = [HERE / p for p in inputs] + [section / "transition.json", section / "boundary.json"]

    def dependencies():
        need(all(sha(HERE / n) == value for n,value in inputs.items()), "A/A inputs changed")
        return parent_pins() | {p.resolve().relative_to(ROOT).as_posix(): sha(p) for p in paths}

    module.pins = dependencies
    adapter = module.Adapter(frozen, old / "source-01", build, SCOPE)
    need(ap.digest(adapter.registration) == transition["global_registration"] == authority["registration_sha256"]
         and adapter.registration == read(phase / "global.json") and adapter.protocol != transition["prior_protocol"],
         "registration does not preserve build and matrix")
    code, specs = adapter.compose("aa", **envelope(transition))
    need([s["attempt_id"] for s in specs] == list(NAMES) and [s["slot"] for s in specs] == list(range(2, 10))
         and all(s["scope"] == STAGE and s["stage"] == "aa" and s["sensors"] == "off"
                 and s["quickack_variant"] == "E" and s["operations_per_block"] == 12288
                 and s["warmup_operations"] == 1024 and s["map_sha256"] == m.MAP
                 and s["arm_a"] == s["arm_b"] == dict(generator="linux", marked=False) for s in specs),
         "A/A stage shape")
    path = section / STAGE / "controller.py"
    controller = ap.s2.module("_aa_only", path.resolve(), code)
    controller.__controller_bytes__ = code.encode()
    controller.e_authority(dict(order176e_authority=authority))
    need(controller.TEST == ap.ISSUED and controller.REPEAT_ROWS == specs and
         controller.PRIME_SHA == adapter.protocol and ap.OWNER_PIN is None, "A/A controller changed")
    for spec in specs:
        controller.prime_inputs(spec, STAGE, build)
    return adapter, controller, specs, transition, authority
