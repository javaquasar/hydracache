"""Install the §163 controlled term-refusal input in a copy of early01."""
import argparse
import hashlib
import json
from pathlib import Path


FIXTURE = Path("crates/hydracache-server/tests/support/imap_od7_ax42.rs")
PIN = "c5104764f97d699f30154d9813c29704e530c5c078dfa0379fcc5d72f9d96e8b"
RECEIPT = "od7-local-term-probe-overlay.json"
SCOPE = '    assert!(cfg.local_diagnostic(), "this copy accepts local loopback diagnostics only");\n'
INITIAL = '            match admission.check("initial", &fixture.cluster, &[]).await {\n'
TERM_GUARD = '                if placement.leader.term != 1 {\n'
REFUSAL = '''                if placement.leader.term != 1 {
                    crate::od7_local_startup_harness::retain_refused_ticks(
                        "term", std::array::from_fn(|slot| fixture.cluster.daemons[slot].0.id()),
                    ).await;
                    return Err("local startup expected the first election term".into());
                }
'''
INPUT = '''                if initial_placement.leader.term != 1 || placement.leader.term != 1
                    || initial_placement != placement
                {
                    crate::od7_local_startup_harness::retain_refused_ticks(
                        "term-probe-input",
                        std::array::from_fn(|slot| fixture.cluster.daemons[slot].0.id()),
                    ).await;
                    return Err("term probe requires identical initial and stable term-1 placements".into());
                }
                let mut initial_probe = initial_placement.clone();
                let mut stable_probe = placement.clone();
                initial_probe.leader.term += 1;
                stable_probe.leader.term += 1;
                if initial_probe != stable_probe {
                    return Err("controlled placements differ".into());
                }
                write_json(&output.join("term-probe-163.json"), &json!({
                    "schema_version": 1,
                    "controlled_input": true,
                    "actual_initial_term": initial_placement.leader.term,
                    "actual_stable_term": placement.leader.term,
                    "initial_probe": initial_probe,
                    "stable_probe": stable_probe,
                    "member_pids": (0..3).map(|slot| fixture.cluster.daemons[slot].0.id())
                        .collect::<Vec<_>>(),
                }))?;
                let placement = stable_probe;
'''


def digest(data):
    return hashlib.sha256(data).hexdigest()


def substitute(text, needle, replacement):
    if text.count(needle) != 1:
        raise ValueError(f"unrecognized term probe anchor {needle.strip()!r}")
    return text.replace(needle, replacement)


def transform(source):
    if digest(source) != PIN:
        raise ValueError("term probe requires the byte-exact early01 fixture")
    text = source.decode("utf8")
    if text.count(REFUSAL) != 1:
        raise ValueError("expected the original bounded drain and term refusal")
    text = substitute(text, SCOPE, SCOPE + '''    assert!(
        crate::od7_local_startup_harness::enabled() && crate::od7_local_startup_harness::only(),
        "term probe requires its local startup-only mode"
    );
''')
    text = substitute(text, INITIAL, INITIAL.replace("match admission", "let initial_placement = match admission"))
    text = substitute(text, TERM_GUARD, INPUT + TERM_GUARD)
    if text.count(REFUSAL) != 1:
        raise ValueError("term refusal changed")
    return text.encode("utf8")


def install(source):
    source = source.resolve(strict=True)
    if source.name != "src" or (source / ".git").exists() or (source / RECEIPT).exists():
        raise ValueError("term probe requires a fresh extracted early01 tree named src")
    fixture = source / FIXTURE
    overlay = source / "od7-local-startup-v2-overlay.json"
    if any(path.resolve(strict=True) != path for path in (fixture, overlay)):
        raise ValueError("unexpected source link")
    if json.loads(overlay.read_bytes())["gate_placement"] != "before_timer":
        raise ValueError("term probe requires the early barrier")
    output = transform(fixture.read_bytes())
    fixture.write_bytes(output)
    pins = dict(schema_version=1, qualification=False, fixture=FIXTURE.as_posix(),
                input_sha256=PIN, output_sha256=digest(output),
                installer_sha256=digest(Path(__file__).read_bytes()))
    with (source / RECEIPT).open("x", encoding="utf-8", newline="\n") as result:
        json.dump(pins, result, indent=2, sort_keys=True)
        result.write("\n")
    return pins


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    print(json.dumps(install(cli.parse_args().source), sort_keys=True))
