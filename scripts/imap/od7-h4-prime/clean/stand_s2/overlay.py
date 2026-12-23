"""Install isolated S2 evidence collection over a fresh, verified S2 source copy."""

import argparse
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCK = "5da65bd14e488de1cf65823206f5fcd54798dd61affa56260ad48239c47a6b9e"
PREFIX = "crates/hydracache-server/"
LAUNCHER = PREFIX + "tests/hc2_daemon_process.rs"
FIXTURE = PREFIX + "tests/support/imap_od7_ax42.rs"
HARNESS = PREFIX + "tests/support/od7_s2.rs"
S2_FILES = {
    LAUNCHER,
    FIXTURE,
    HARNESS,
    PREFIX + "tests/support/imap_od7_fixed_owners.rs",
    PREFIX + "src/grid_host.rs",
    PREFIX + "src/od7_s2_gate.rs",
}
BASE_RECEIPT = "od7-s2.json"
RECEIPT = "od7-stand-s2.json"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def replace_once(text, anchor, after):
    require(text.count(anchor) == 1, "wrong stand S2 anchor: " + anchor[:80])
    return text.replace(anchor, after)


def launcher(text):
    anchor = "        if self.0.try_wait().ok().flatten().is_none() {"
    text = replace_once(text, anchor, '''        #[cfg(target_os = "linux")]
        let stand_slot = od7_s2::stand::stop_before(self.0.id());
''' + anchor)
    anchor = "            let _ = self.0.wait();\n        }\n    }\n}"
    text = replace_once(text, anchor, '''            let _ = self.0.wait();
        }
        #[cfg(target_os = "linux")]
        od7_s2::stand::stop_after(stand_slot);
    }
}''')
    anchor = '''        let log = std::fs::File::options()
            .create(true)
            .append(true)
            .open(self.root.join(format!("member-{index}.log")))
            .unwrap();'''
    text = replace_once(text, anchor, '''        #[cfg(target_os = "linux")]
        let stand_log = od7_s2::stand::log(index).expect("stand S2 member journal");
        #[cfg(not(target_os = "linux"))]
        let stand_log: Option<std::fs::File> = None;
        let log = stand_log.unwrap_or_else(|| {
            std::fs::File::options()
                .create(true)
                .append(true)
                .open(self.root.join(format!("member-{index}.log")))
                .unwrap()
        });''')
    anchor = '''        ChildGuard(
            command
                .env("HYDRACACHE_CLIENT_API_ENABLED", "false")'''
    text = replace_once(text, anchor, anchor.replace("        ChildGuard(", "        let child = ChildGuard("))
    anchor = '''                .stdout(Stdio::from(log.try_clone().unwrap()))
                .stderr(Stdio::from(log))
                .spawn()
                .unwrap(),
        )'''
    return replace_once(text, anchor, '''                .stdout(Stdio::from(log.try_clone().unwrap()))
                .stderr(Stdio::from(log))
                .spawn()
                .unwrap(),
        );
        #[cfg(target_os = "linux")]
        od7_s2::stand::spawned(index, child.0.id());
        child''')


def fixture(text):
    anchor = '        write_json(&output.join("s2-admission.json"), &s2)?;'
    text = replace_once(text, anchor, anchor + '''
        if cfg.network.isolated() {
            crate::od7_s2::stand::admitted()?;
        }''')
    anchor = '    crate::od7_s2::begin(&cfg.evidence_dir).expect("S2 requires a fresh directory");'
    text = replace_once(text, anchor, '''    if !local {
        crate::od7_s2::stand::begin(&cfg.evidence_dir, &cfg.private_root)
            .expect("stand S2 evidence preflight");
    }
''' + anchor)
    anchor = '    .unwrap_or(Err("fixture panicked; see private diagnostic log".into()));'
    revised = replace_once(text, anchor, anchor + '''
    let result = if local {
        result
    } else {
        match (result, crate::od7_s2::stand::finish()) {
            (Err(fixture), Err(evidence)) => Err(format!("{fixture}; {evidence}")),
            (result, evidence) => result.and(evidence),
        }
    };''')
    first = "    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0));"
    last = "pub(crate) async fn run() {"
    require(text[text.index(first):text.index(last)] == revised[revised.index(first):revised.index(last)],
            "stand S2 changed the measured region")
    return revised


def regular_bytes(root, name):
    path = root / name
    require(path.is_file() and not path.is_symlink() and path.resolve() == path
            and path.stat().st_nlink == 1, "stand S2 expected a regular source file " + name)
    return path.read_bytes()


def install(src):
    require(src.name == "src" and src.resolve() == src and src != HERE.parents[4]
            and not (src / ".git").exists(), "stand S2 requires a disposable canonical src")
    receipt = src / RECEIPT
    require(not receipt.exists() and not receipt.is_symlink(), "stand S2 source was already overlaid")
    base_bytes = regular_bytes(src, BASE_RECEIPT)
    base = json.loads(base_bytes)
    require(base["profile"] == "clean-s2" and base["source_lock_sha256"] == LOCK
            and base["inputs"] == 1038 and set(base["files"]) == S2_FILES, "wrong S2 base receipt")
    inputs = {name: regular_bytes(src, name) for name in S2_FILES}
    require({name: sha(data) for name, data in inputs.items()} == base["files"],
            "S2 source differs from its receipt")
    support = (HERE / "evidence.rs").read_bytes().replace(b"\r\n", b"\n")
    changes = {
        LAUNCHER: launcher(inputs[LAUNCHER].decode()).encode(),
        FIXTURE: fixture(inputs[FIXTURE].decode()).encode(),
        HARNESS: inputs[HARNESS] + support,
    }
    for name, data in changes.items():
        (src / name).write_bytes(data)
    result = {
        "profile": "clean-s2-stand-evidence",
        "source_lock_sha256": LOCK,
        "base_receipt_sha256": sha(base_bytes),
        "files": {name: sha(data) for name, data in changes.items()},
        "tools": {name: sha((HERE / name).read_bytes()) for name in ("overlay.py", "evidence.rs")},
    }
    with receipt.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(result, out, sort_keys=True, indent=2)
        out.write("\n")
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("src", type=Path)
    options = cli.parse_args()
    result = install(options.src.absolute())
    print("verified S2 base, added stand evidence to", len(result["files"]), "diagnostic Rust files")
