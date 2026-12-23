"""Exercise the actual Admission::compare on a clone after a stable S2 start."""
import argparse
import hashlib
from pathlib import Path


METHOD = '''
impl Admission {
    pub(super) fn exercise_owner_controls(&self) -> Result<Value, String> {
        let baseline = self.previous.as_ref().ok_or("missing stable admission")?;
        self.compare(baseline)?;
        if baseline.owners.len() != PARTITIONS || PARTITIONS != 271 {
            return Err("wrong role-control population".into());
        }
        let mut sample = baseline.clone();
        let mut rejected = Vec::new();
        for index in 0..PARTITIONS {
            let pair = sample.owners[index];
            sample.owners[index] = Pair { primary: pair.backup, backup: pair.primary };
            let Err(reason) = self.compare(&sample) else {
                return Err(format!("accepted swapped roles at {index}"));
            };
            if !reason.contains("primary/backup role map differs") {
                return Err(format!("wrong cause at {index}"));
            }
            rejected.push(index);
            sample.owners[index] = pair;
        }
        let mut leaders = Vec::new();
        for slot in 0..3 {
            if slot == baseline.leader_slot {
                continue;
            }
            sample.leader_slot = slot;
            let Err(reason) = self.compare(&sample) else {
                return Err(format!("accepted leader {slot}"));
            };
            if !reason.starts_with("different leader slot") {
                return Err(format!("wrong leader refusal for {slot}"));
            }
            leaders.push(slot);
        }
        sample.leader_slot = baseline.leader_slot;
        sample.placement.leader.term += 1;
        let Err(reason) = self.compare(&sample) else {
            return Err("accepted changed term".into());
        };
        if !reason.contains("stale or changed term") {
            return Err("wrong term refusal".into());
        }
        sample.placement.leader.term -= 1;
        self.compare(&sample)?;
        Ok(json!({"schema_version":1,"control":"cloned_stable_observation",
                  "role_swaps_rejected":rejected,"alternate_leaders_rejected":leaders,
                  "changed_term_rejected":true,"restored_accepted":true}))
    }
}
'''


def install(source):
    source = source.resolve(strict=True)
    if source.name != "src" or (source / ".git").exists() or not (source / "od7-local-startup-v2-overlay.json").is_file():
        raise ValueError("use an extracted S2 tree only")
    base = source / "crates/hydracache-server/tests/support"
    owner = base / "imap_od7_fixed_owners.rs"
    fixture = base / "imap_od7_ax42.rs"
    if any(p.resolve(strict=True) != p for p in (fixture, owner)):
        raise ValueError("unexpected path")
    digest = hashlib.sha256(owner.read_bytes()).hexdigest()
    if digest != "d17f80f86b997f8e0e7609c8672036490a5d6a8563c9a3e8200b65752c9b5e9e":
        raise ValueError("unapproved owner comparator")
    text = fixture.read_text("utf8")
    anchor = '        write_json(&output.join("startup-only.json"),'
    if text.count(anchor) != 1:
        raise ValueError("unexpected S2 entry")
    text = text.replace(anchor, '''        let negatives = fixed.as_ref().ok_or("missing admission")?.exercise_owner_controls()?;
        write_json(&output.join("owner-controls-162.json"), &negatives)?;
''' + anchor)
    owner.write_bytes(owner.read_bytes() + METHOD.encode())
    fixture.write_bytes(text.encode())


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    install(cli.parse_args().source)
