"""Install the clean H4' startup fixture in a fresh copy of the sealed plain §175 source."""
import argparse
import ast
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONTROLS = HERE.parents[1] / "repeat/local/owner_controls.py"
LOCK = "5da65bd14e488de1cf65823206f5fcd54798dd61affa56260ad48239c47a6b9e"
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
PREFIX = "crates/hydracache-server/"
H = PREFIX + "tests/hc2_daemon_process.rs"
A = PREFIX + "tests/support/imap_od7_ax42.rs"
F = PREFIX + "tests/support/imap_od7_fixed_owners.rs"
G = PREFIX + "src/grid_host.rs"
NEW = [PREFIX+"src/od7_s2_gate.rs", PREFIX+"tests/support/od7_s2.rs"]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def once(text, anchor, value):
    require(text.count(anchor) == 1, "wrong anchor: " + anchor[:80])
    return text.replace(anchor, value)


def launcher(text):
    anchor = '        if let Some(fault) = &self.outbound_faults[index] {'
    text = once(text, anchor, '        od7_s2::prepare(&mut command, index);\n'+anchor)
    anchor = '            repeat_start_daemons(|slot| spec.spawn(slot))'
    text = once(text, anchor, '''            let children = repeat_start_daemons(|slot| spec.spawn(slot));
            od7_s2::publish(&children).expect("S2 publication failed");
            children''')
    return text + '''
#[path = "support/od7_s2.rs"]
mod od7_s2;

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "explicit S2 startup-only diagnostic, no workload"]
async fn od7_s2_local() {
    let _guard = async_daemon_process_guard().await;
    imap_od7::h4_ax42::run_s2_local().await;
}
'''


def admission(text):
    # A self-consistent reference with the wrong leader or a different map is insufficient.
    text = once(text, '            || reference.leader_slot >= 3',
                '            || reference.leader_slot != 2\n'
                f'            || reference.map_sha256 != "{MAP}"')
    anchor = '        if let Some(previous) = &self.previous {'
    text = once(text, anchor, '''        if observed.placement.leader.term != 1 {
            return Err("stale or changed term, S2 requires term 1".into());
        }
''' + anchor)
    require(sha(CONTROLS)=="e1835485067a387110dd73c9dedad619780638aef85c891684eb527366a85601",
            "changed negative controls")
    method, = [ast.literal_eval(node.value) for node in ast.parse(CONTROLS.read_bytes()).body
               if isinstance(node, ast.Assign) and node.targets[0].id=="METHOD"]
    method = once(method, 'exercise_owner_controls(&self)', 'exercise_owner_controls(&mut self)')
    anchor = '        sample.placement.leader.term -= 1;'
    method = once(method, anchor, '''        let saved = self.previous.take();
        let initial = self.compare(&sample);
        self.previous = saved;
        if !matches!(initial, Err(reason) if reason.contains("S2 requires term 1")) {
            return Err("wrong initial term was not rejected by the absolute check".into());
        }
''' + anchor)
    method = once(method, '"changed_term_rejected":true,', '"initial_term_rejected":true,"changed_term_rejected":true,')
    return text + method


def fixture(text):
    anchor = '    fn cpu_evidence(&self) -> bool {'
    text = once(text, anchor, '''    fn s2_local(&self) -> bool {
        matches!(self.network, Network::LocalLoopback)
            && std::env::var("HC_OD7_S2_LOCAL").as_deref() == Ok("startup-only")
            && self.schema_version == 2 && self.kind == Kind::OwnerGet
            && self.stage == Stage::Aa && self.observation_sensors == Some(Sensors::Off)
    }

''' + anchor)
    text = once(text, 'self.schema_version == 2 && self.network.isolated()',
                '(self.schema_version == 2 && self.network.isolated()) || self.s2_local()')
    text = once(text, '"grid_cpus":self.network.isolated().then_some',
                '"grid_cpus":(self.network.isolated() || self.s2_local()).then_some')
    text = once(text, '|| (!self.network.isolated() && !short)',
                '|| (!self.network.isolated() && !short && !self.s2_local())')
    text = once(text, 'if cfg.network.isolated() {\n                let identities = grid_admission',
                'if cfg.network.isolated() || cfg.s2_local() {\n                let identities = grid_admission')
    anchor = '        write_json(&output.join("placement-admission.json"), &receipt)?;'
    text = once(text, anchor, anchor + '''
        let s2 = crate::od7_s2::verified(&fixture.cluster.daemons)?;
        write_json(&output.join("s2-admission.json"), &s2)?;''')
    anchor = '    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0));'
    text = once(text, anchor, '''    if !cfg.network.isolated() {
        if !cfg.s2_local() || placement.is_none() {
            return Err("S2 local run missing placement".into());
        }
        let negative = fixed.as_mut().ok_or("missing S2 admission")?.exercise_owner_controls()?;
        write_json(&output.join("owner-controls.json"), &negative)?;
        return write_json(&output.join("startup-only.json"),
            &json!({"profile":"clean-s2","qualification":false,"preload_operations":0,
                    "warmup_gets":0,"planned_gets":0,"observation_sensors":"off",
                    "variant":cfg.quickack_variant,"generator":cfg.arm_a.generator}));
    }
''' + anchor)
    text = once(text, 'pub(crate) async fn run() {', '''pub(crate) async fn run() {
    run_mode(false).await
}

pub(crate) async fn run_s2_local() {
    run_mode(true).await
}

async fn run_mode(local: bool) {''')
    anchor = '    cfg.validate().expect("H4 AX42 preflight");'
    text = once(text, anchor, '''    assert_eq!(cfg.network.isolated(), !local, "S2 entry and network differ");
    assert_eq!(cfg.s2_local(), local, "S2 startup-only proof required for loopback");
    assert_eq!(std::env::var_os("HC_OD7_S2_LOCAL").is_some(), local);
    assert!(matches!(cfg.quickack_variant, Some(Variant::B | Variant::E)));
    assert_eq!(cfg.observation_sensors, Some(Sensors::Off));
    assert!(matches!(cfg.stage, Stage::Calibration | Stage::Aa | Stage::PolicyComparison));
    assert_eq!(cfg.arm_a, cfg.arm_b);
    assert!(!cfg.arm_a.marked);
    for (key, _) in std::env::vars_os() {
        let key = key.to_string_lossy();
        assert!(!key.starts_with("HC_OD7_LOCAL_STARTUP")
              && !key.starts_with("HYDRACACHE_OD7_LOCAL_TRACE")
              && !key.starts_with("HC_OD7_S2_") || (local && key == "HC_OD7_S2_LOCAL"),
              "unregistered instrumentation or S2 override");
    }
''' + anchor + '''
    crate::od7_s2::begin(&cfg.evidence_dir).expect("S2 requires a fresh directory");''')
    anchor = '    if cfg.network.isolated() {\n        // The namespace coordinator'
    text = once(text, anchor, '    if cfg.network.isolated() || local {\n        // The namespace coordinator')
    text = once(text, '        let _ = scratch.keep();',
                '        if !local { let _ = scratch.keep(); }')
    return text


def validate(src, lock):
    require(src.name == "src" and src.resolve() == src and not (src / ".git").exists()
            and src != HERE.parents[4], "only a disposable canonical src is supported")
    require(sha(lock) == LOCK, "incorrect source lock")
    files = json.loads(lock.read_bytes())["files"]
    require(len(files) == 1038, "wrong source count")
    actual = set()
    for path in src.rglob("*"):
        require(not path.is_symlink() and path.resolve() == path, "source link")
        if path.is_file():
            name = path.relative_to(src).as_posix()
            require(path.stat().st_nlink == 1 and name in files and sha(path) == files[name]["sha256"],
                    "wrong source bytes or link " + name)
            actual.add(name)
    require(actual == set(files), "incomplete source")
    return files


def install(src, lock):
    files = validate(src, lock)
    import server
    texts = {name: fn((src/name).read_text(encoding="utf8"))
             for name,fn in [(A,fixture),(F,admission),(H,launcher)]}
    server.install(src)
    for name,value in texts.items():
        (src/name).write_bytes(value.encode())
    (src/NEW[1]).write_bytes((HERE/"harness.rs").read_bytes())
    changed = {p.relative_to(src).as_posix(): sha(p) for p in src.rglob('*') if p.is_file()
               and sha(p) != files.get(p.relative_to(src).as_posix(),{}).get("sha256")}
    require(set(changed) == {H,A,F,G,*NEW} and all((src/p).is_file() for p in files), "unexpected overlay")
    # Keep the actual block runner, public transport and workload preparation byte-identical.
    for name, anchor, end in [(A,'    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0));',
                              'pub(crate) async fn run() {'), (G,'fn spawn_admission_drive(',None)]:
        import tarfile
        with tarfile.open(lock.with_name('source.tar.gz')) as bundle:
            old = bundle.extractfile(name).read().decode()
        new = (src/name).read_text(encoding="utf8")
        def region(body):
            start = body.index(anchor)
            return body[start:body.index(end,start) if end else None]
        require(region(old) == region(new), "measured path differs " + name)
    receipt = dict(profile="clean-s2", source_lock_sha256=LOCK, inputs=len(files), files=changed,
                   tools={p.name:sha(p) for p in [HERE/"install.py",HERE/"harness.rs",
                          HERE/"server.py",HERE/"gate.rs",CONTROLS]})
    with (src/"od7-s2.json").open("x",encoding="utf8") as f:
        json.dump(receipt,f,sort_keys=True,indent=2)
    print("verified source",len(files),"changed diagnostic Rust files",len(changed))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("src",type=Path)
    cli.add_argument("--source-lock",type=Path,required=True)
    opt = cli.parse_args()
    install(opt.src.absolute(),opt.source_lock)
