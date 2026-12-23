//! Startup admission for the clean diagnostic overlay. No hooks in the request or tick paths.
use serde_json::{json, Value};
use std::fs;
use std::io::{self, Read, Write};
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::OnceLock;

struct Start {
    dir: PathBuf,
    id: String,
    parent: u32,
}

static START: OnceLock<Start> = OnceLock::new();
static CHILDREN: OnceLock<Value> = OnceLock::new();

pub(super) fn begin(output: &Path) -> io::Result<()> {
    let dir = output.parent().ok_or_else(|| io::Error::other("no working directory"))?.join("s2");
    if !dir.is_absolute() || dir.parent().unwrap().canonicalize()? != dir.parent().unwrap() {
        return Err(io::Error::other("S2 requires a canonical private working directory"));
    }
    fs::DirBuilder::new().mode(0o700).create(&dir)?;
    let mut bytes = [0u8; 16];
    fs::File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    let id = format!("{:032x}", u128::from_be_bytes(bytes));
    START.set(Start { dir, id, parent: std::process::id() })
        .map_err(|_| io::Error::other("attempted to reuse a fixture"))
}

pub(super) fn prepare(cmd: &mut Command, slot: usize) {
    if let Some(start) = START.get() {
        cmd.env("HC_OD7_S2_DIR", &start.dir)
            .env("HC_OD7_S2_ID", &start.id)
            .env("HC_OD7_S2_SLOT", slot.to_string())
            .env("HC_OD7_S2_PARENT", start.parent.to_string());
    }
}

fn member(slot: usize, pid: u32, parent: u32) -> io::Result<Value> {
    let stat = fs::read_to_string(format!("/proc/{pid}/stat"))?;
    let fields = stat.rsplit_once(") ").ok_or_else(|| io::Error::other("bad proc stat"))?
        .1.split_whitespace().collect::<Vec<_>>();
    if fields.len() < 20 || matches!(fields[0], "Z" | "X" | "x") || fields[1] != parent.to_string() {
        return Err(io::Error::other("unexpected or terminated S2 child"));
    }
    let start = fields[19].parse::<u64>().map_err(io::Error::other)?;
    Ok(json!({"slot":slot, "pid":pid, "start":start}))
}

pub(super) fn publish(children: &[crate::ChildGuard]) -> io::Result<()> {
    let start = START.get().ok_or_else(|| io::Error::other("missing S2 activation"))?;
    let members = children.iter().enumerate()
        .map(|(slot, child)| member(slot, child.0.id(), start.parent))
        .collect::<Result<Vec<_>, _>>()?;
    if members.len() != 3 {
        return Err(io::Error::other("incomplete S2 group"));
    }
    let value = json!({"id":start.id, "parent":start.parent, "members":members});
    let stage = start.dir.join("roster.incoming");
    let mut f = fs::File::create_new(&stage)?;
    serde_json::to_writer(&mut f, &value)?;
    f.flush()?;
    drop(f);
    fs::hard_link(&stage, start.dir.join("roster.json"))?;
    fs::remove_file(stage)?;
    CHILDREN.set(value).map_err(|_| io::Error::other("duplicate S2 roster"))
}

fn read(path: &Path) -> Result<Value, String> {
    if !fs::symlink_metadata(path).map_err(|e| e.to_string())?.is_file() {
        return Err("invalid S2 admission file".into());
    }
    serde_json::from_slice(&fs::read(path).map_err(|e| e.to_string())?).map_err(|e| e.to_string())
}

pub(super) fn verified(children: &[crate::ChildGuard]) -> Result<Value, String> {
    let start = START.get().ok_or("missing S2 activation")?;
    let roster = CHILDREN.get().ok_or("missing S2 children")?;
    if read(&start.dir.join("roster.json"))? != *roster || children.len() != 3 {
        return Err("changed S2 roster".into());
    }
    let mut proofs = std::collections::BTreeMap::new();
    for (slot, child) in children.iter().enumerate() {
        let mut expected = member(slot, child.0.id(), start.parent).map_err(|e| e.to_string())?;
        if expected != roster["members"][slot] {
            return Err("S2 process identity changed".into());
        }
        expected["id"] = json!(start.id);
        expected["parent"] = json!(start.parent);
        let mut names = vec![format!("ready-{slot}.json"), format!("release-tick-{slot}.json")];
        if slot == 2 {
            names.push("release-campaign-2.json".to_owned());
        }
        for name in names {
            let value = read(&start.dir.join(&name))?;
            if value != expected {
                return Err(format!("invalid S2 witness {name}"));
            }
            proofs.insert(name, value);
        }
    }
    if fs::read_dir(&start.dir).map_err(|e| e.to_string())?.count() != 8 {
        return Err("unexpected S2 evidence".into());
    }
    Ok(json!({"roster":roster,"order":[2,0,1],"proofs":proofs,"profile":"clean-s2"}))
}

#[test]
fn s2_directory_cannot_be_reused() {
    let temp = tempfile::tempdir().unwrap();
    let output = temp.path().join("evidence");
    fs::create_dir(temp.path().join("s2")).unwrap();
    assert_eq!(begin(&output).unwrap_err().kind(), io::ErrorKind::AlreadyExists);
}
