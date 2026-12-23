"""Install the local-only OD-7 test entry in an extracted diagnostic source copy."""
import argparse
import hashlib
import json
from pathlib import Path


def replace(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"expected exactly one anchor: {old}")
    return text.replace(old, new)


def apply(root):
    root = root.resolve()
    live = Path(__file__).resolve().parents[5]
    if root == live or (root / ".git").exists() or root.name != "src":
        raise ValueError("use a disposable source copy named src")
    base = root / "crates/hydracache-server/tests"
    harness = base / "hc2_daemon_process.rs"
    fixture = base / "support/imap_od7_ax42.rs"
    t = fixture.read_text("utf8")
    main = harness.read_text("utf8")
    main = replace(main, 'explicit H4 diagnostic in an isolated AX42 fixture',
                   'local loopback only, unreleasable OD-7 162 diagnostic')
    main = replace(main, 'async fn od7_h4_ax42_pair() {', 'async fn od7_local_162() {')
    t = replace(t, '    fn cpu_evidence(&self) -> bool {', '''    fn local_diagnostic(&self) -> bool {
        matches!(self.network, Network::LocalLoopback)
            && self.schema_version == 2
            && self.kind == Kind::OwnerGet
            && self.observation_sensors.is_some()
            && std::env::var("HC_OD7_LOCAL_162").as_deref() == Ok("local_loopback")
    }

    fn cpu_evidence(&self) -> bool {''')
    t = replace(t, 'self.schema_version == 2 && self.network.isolated()',
                '(self.schema_version == 2 && self.network.isolated()) || self.local_diagnostic()')
    t = replace(t, '|| (!self.network.isolated() && !short)',
                '|| (!self.network.isolated() && !short && !self.local_diagnostic())')
    t = replace(t, '"grid_cpus":self.network.isolated().then_some',
                '"grid_cpus":(self.network.isolated() || self.local_diagnostic()).then_some')
    t = replace(t, 'if cfg.network.isolated() {\n                let identities = grid_admission',
                'if cfg.network.isolated() || cfg.local_diagnostic() {\n                let identities = grid_admission')
    t = replace(t, 'cfg.validate().expect("H4 AX42 preflight");', '''assert!(cfg.local_diagnostic(), "this copy accepts local loopback diagnostics only");
    cfg.validate().expect("local loopback preflight");''')
    t = replace(t, '        "tcp_wire":null', '        "tcp_wire":null, "qualification":false, "local_experiment":162')
    # Keep only trace files for the offline reader. The private storage root remains ephemeral.
    t = replace(t, '    let attempted_blocks = fs::read_dir(&cfg.evidence_dir)',
                '''    if cfg.local_diagnostic() {
        if let Some(traces) = trace_root {
            let _ = traces.keep();
        }
    }
    let attempted_blocks = fs::read_dir(&cfg.evidence_dir)''')
    t = replace(t, '    if cfg.network.isolated() {\n        // The namespace coordinator',
                '    let mut trace_root = trace_root;\n    if cfg.network.isolated() {\n        // The namespace coordinator')
    t = replace(t, 'if let Some(trace_root) = trace_root {\n            let _ = trace_root.keep();',
                'if let Some(trace_root) = trace_root.take() {\n            let _ = trace_root.keep();')
    changes = {}
    for path, data in [(fixture, t), (harness, main)]:
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        path.write_bytes(data.encode())
        changes[path.relative_to(root).as_posix()] = [before, hashlib.sha256(path.read_bytes()).hexdigest()]
    return changes


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    print(json.dumps(apply(cli.parse_args().root), sort_keys=True))
