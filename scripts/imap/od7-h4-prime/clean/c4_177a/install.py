"""Install the C4 adapter in a disposable, verified S2 diagnostic tree."""
import argparse
import json
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from c4_177 import matrix, install as base


def install(source, evidence, output):
    matrix.need(__debug__ and not output.exists(), "fresh diagnostic tree required")
    matrix.verify_s2(source.parent)
    lock = json.loads((source.parent / "source-lock.json").read_bytes())["files"]
    with tarfile.open(source, "r:gz") as archive:
        members = archive.getmembers()
        matrix.need(len(members) == len(lock) == 1040 and {m.name for m in members} == set(lock),
                    "wrong archive member index")
        for member in members:
            meta = lock[member.name]
            matrix.need(member.isfile() and member.size == meta["bytes"] and member.mode == meta["mode"]
                        and matrix.digest(archive.extractfile(member).read()) == meta["sha256"],
                        f"altered member {member.name}")
    for name, digest in {
        "install.py": "0aa80dbc9d807edb0edd9b3e548de56b505e47a55aeaf01ccfedc9685ca382fb",
        "local.rs": "3d3033eb05fbf6aea2e794210f750dea89c16b8bcb6f75e3f05b24dac20d9157",
        "observe.rs": "849419a0893cabc9c8d3bafbf9cf420da6974d2293afe290fab93cb80c3dcc40",
    }.items():
        base.checked(base.HERE / name, digest)
    receipt = base.install(source, evidence, output)
    module = base.SUPPORT / "c4_177.rs"
    path = output / module
    text = path.read_text(encoding="utf-8")

    def change(before, after):
        nonlocal text
        matrix.need(text.count(before) == 1, "unexpected S2 template: " + before)
        text = text.replace(before, after)

    change("async fn c4_177_loopback()", "async fn c4_177a_adapted()")
    change('check.as_ref().is_ok_and(|value| value["passed"] == true)',
           'check.as_ref().is_ok_and(|value| value["passed"] == true && coherent_pages(value))')
    change("    let mut processes = vec![Process {", """    // Keep ownership publication after preload outside both C4 clocks.
    tokio::time::sleep(Duration::from_millis(500)).await;
    assert!(check("settled").await);
    let mut processes = vec![Process {""")
    change('"dispatch_scope":"planned_only","grid_verified":false',
           '"dispatch_scope":"planned_only","external_controls":"see resources.json","grid_verified":false')
    change("    let policy = cfg.quickack_variant.unwrap();",
           """    let native = load_issue(&output, &name, &cfg);
    let policy = cfg.quickack_variant.unwrap();""")
    change("    crate::od7_s2::begin(&output)", """    let marks = scratch.path().join("grid-witness");
    std::fs::create_dir(&marks).unwrap();
    let mut trace = ServerTrace::create(&marks, None).unwrap();
    crate::od7_s2::begin(&output)""")
    change("            artifact_root: Some(root.clone()),", """            artifact_root: Some(root.clone()),
            ax42_read_trace: Some(marks.clone()),""")
    change("        let after = contracts();", """        trace.gate(false).await.unwrap();
        write_json(&output.join("sensors-off.json"), &trace.off_receipt().unwrap()).unwrap();
        let after = contracts();""")
    change("    let initial = s2.unwrap();", """    let initial = s2.unwrap();
    let (placement, admitted_grid) = coordinate_placement(
        &cluster, Some(&output.join("request-before.json")), Some(&output.join("place-before.json")),
        true, &output.join("placement-threads-admission.json")
    ).await.unwrap();
    assert_eq!(placement["accepted"], true);""")
    change("stop: StopGuard::start(None),", 'stop: StopGuard::start(Some(output.parent().unwrap().join("stop"))),')
    change("        let before = contracts();", """        let before = contracts();
        assert_eq!(before, native["contracts"].as_array().unwrap()[2*index..2*index+2]);""")
    change("            let probe = FixedProbe {", """            gate(&output, index, name);
            let probe = FixedProbe {""")
    change('    write_json(\n        &output.join("closed.json"),', '''    let (post, final_grid) = coordinate_placement(
        &cluster, Some(&output.join("request-after.json")), Some(&output.join("place-after.json")),
        true, &output.join("placement-threads-post.json")
    ).await.unwrap();
    assert_eq!(post["accepted"], true);
    assert_eq!(admitted_grid, final_grid);
    write_json(
        &output.join("closed.json"),''')
    path.write_bytes(text.encode() + (HERE / "adapter.rs").read_bytes())
    receipt["test_files"][module.as_posix()] = base.sha(path)
    receipt.update(adapter="c4-177a", runtime="s2-loopback", profile="P",
                   generator="c4", policies=["B", "E"], placement="two_handshakes",
                   adapter_sha256=base.sha(HERE / "adapter.rs"), parent_overlay=base.sha(output / "c4-177.json"))
    manifest = output / "c4-177a.json"
    (output / "c4-177.json").rename(manifest)
    manifest.write_bytes((json.dumps(receipt, sort_keys=True, indent=2) + "\n").encode())
    return receipt


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "evidence", "output"):
        cli.add_argument(name, type=Path)
    print(json.dumps(install(**vars(cli.parse_args())), indent=2))
