// Installed into the S2 integration-test harness, only for the isolated entry.
#[cfg(target_os = "linux")]
pub(crate) mod stand {
    use std::fs::{self, File, OpenOptions};
    use std::io::{self, Read, Write};
    use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
    use std::path::{Path, PathBuf};
    use std::sync::OnceLock;
    use std::sync::atomic::{AtomicBool, AtomicU32, Ordering::Relaxed};

    use rustix::time::{ClockId, clock_gettime};
    use serde_json::json;

    const GATE_FILES: [&str; 8] = [
        "roster.json",
        "ready-0.json",
        "ready-1.json",
        "ready-2.json",
        "release-tick-0.json",
        "release-tick-1.json",
        "release-tick-2.json",
        "release-campaign-2.json",
    ];
    const MAX_GATE_BYTES: u64 = 4096;

    struct Evidence {
        root: PathBuf,
        gate: PathBuf,
        pids: [AtomicU32; 3],
        stop_capture_failed: AtomicBool,
    }

    static EVIDENCE: OnceLock<Evidence> = OnceLock::new();

    pub(crate) fn begin(output: &Path, private: &Path) -> io::Result<()> {
        let root = PathBuf::from(
            std::env::var_os("HC_OD7_STAND_S2_DIR")
                .ok_or_else(|| io::Error::other("missing stand S2 evidence directory"))?,
        );
        let parent = root
            .parent()
            .ok_or_else(|| io::Error::other("missing stand S2 parent"))?;
        let name = root
            .file_name()
            .ok_or_else(|| io::Error::other("missing stand S2 name"))?;
        let gate = output
            .parent()
            .ok_or_else(|| io::Error::other("missing evidence parent"))?
            .join("s2");
        if !root.is_absolute()
            || parent.canonicalize()?.join(name).as_os_str() != root.as_os_str()
            || root.starts_with(private.canonicalize()?)
            || root.starts_with(output.canonicalize()?)
            || root.starts_with(&gate)
        {
            return Err(io::Error::other(
                "stand S2 requires a canonical separate evidence directory",
            ));
        }
        fs::DirBuilder::new().mode(0o700).create(&root)?;
        for folder in ["gate", "boundaries"] {
            fs::DirBuilder::new()
                .mode(0o700)
                .create(root.join(folder))?;
        }
        EVIDENCE
            .set(Evidence {
                root,
                gate,
                pids: Default::default(),
                stop_capture_failed: AtomicBool::new(false),
            })
            .map_err(|_| io::Error::other("reused stand S2 capture"))?;
        active()?.snapshot("start", None)
    }

    pub(crate) fn log(slot: usize) -> io::Result<Option<File>> {
        EVIDENCE
            .get()
            .map(|evidence| {
                OpenOptions::new()
                    .append(true)
                    .create_new(true)
                    .mode(0o600)
                    .open(evidence.log_path(slot))
            })
            .transpose()
    }

    pub(crate) fn spawned(slot: usize, pid: u32) {
        if let Some(evidence) = EVIDENCE.get() {
            evidence.pids[slot].store(pid, Relaxed);
        }
    }

    pub(crate) fn admitted() -> Result<(), String> {
        let evidence = active().map_err(|error| error.to_string())?;
        evidence
            .snapshot("admitted", None)
            .and_then(|_| evidence.copy_gate(true))
            .map_err(|error| format!("stand S2 admission evidence: {error}"))
    }

    pub(crate) fn stop_before(pid: u32) -> Option<usize> {
        let evidence = EVIDENCE.get()?;
        let slot = evidence
            .pids
            .iter()
            .position(|known| known.load(Relaxed) == pid)?;
        evidence.stop_snapshot(slot, "before");
        Some(slot)
    }

    pub(crate) fn stop_after(slot: Option<usize>) {
        if let (Some(evidence), Some(slot)) = (EVIDENCE.get(), slot) {
            evidence.stop_snapshot(slot, "after");
        }
    }

    pub(crate) fn finish() -> Result<(), String> {
        let evidence = active().map_err(|error| error.to_string())?;
        let snapshot = evidence.snapshot("finished", None);
        let gate = evidence.copy_gate(false);
        snapshot
            .and(gate)
            .map_err(|error| format!("stand S2 final evidence: {error}"))?;
        if evidence.stop_capture_failed.load(Relaxed) {
            return Err("stand S2 missing process stop boundary".into());
        }
        Ok(())
    }

    fn active() -> io::Result<&'static Evidence> {
        EVIDENCE
            .get()
            .ok_or_else(|| io::Error::other("stand S2 capture was not started"))
    }

    fn monotonic_ns() -> u64 {
        let time = clock_gettime(ClockId::Monotonic);
        time.tv_sec as u64 * 1_000_000_000 + time.tv_nsec as u64
    }

    fn publish(path: &Path, bytes: &[u8]) -> io::Result<()> {
        let incoming = path.with_extension("incoming");
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&incoming)?;
        file.write_all(bytes)?;
        file.flush()?;
        drop(file);
        fs::rename(incoming, path)
    }

    impl Evidence {
        fn log_path(&self, slot: usize) -> PathBuf {
            self.root.join(format!("member-{slot}.log"))
        }

        fn snapshot(&self, boundary: &str, target_slot: Option<usize>) -> io::Result<()> {
            let before = monotonic_ns();
            let mut members = Vec::new();
            for (slot, pid) in self.pids.iter().enumerate() {
                let pid = pid.load(Relaxed);
                let bytes = match self.log_path(slot).symlink_metadata() {
                    Ok(meta) if meta.is_file() => Some(meta.len()),
                    Err(error) if error.kind() == io::ErrorKind::NotFound && pid == 0 => None,
                    Err(error) => return Err(error),
                    Ok(_) => return Err(io::Error::other("invalid stand S2 member journal")),
                };
                members.push(
                    json!({"slot":slot,"pid":(pid != 0).then_some(pid),"visible_bytes":bytes}),
                );
            }
            let value = json!({
                "schema_version":1,
                "boundary":boundary,
                "parent_pid":std::process::id(),
                "target_slot":target_slot,
                "observed_before_mono_ns":before,
                "observed_after_mono_ns":monotonic_ns(),
                "members":members,
                "buffered_event_time":"unknown",
            });
            publish(
                &self
                    .root
                    .join("boundaries")
                    .join(format!("{boundary}.json")),
                &serde_json::to_vec(&value)?,
            )
        }

        fn stop_snapshot(&self, slot: usize, side: &str) {
            let boundary = format!("stop-{slot}-{side}");
            if let Err(error) = self.snapshot(&boundary, Some(slot)) {
                self.stop_capture_failed.store(true, Relaxed);
                eprintln!("stand S2 boundary {boundary}: {error}");
            }
        }

        fn copy_gate(&self, require_all: bool) -> io::Result<()> {
            if self.gate.canonicalize()? != self.gate {
                return Err(io::Error::other("stand S2 gate directory changed"));
            }
            let mut first_error = Ok(());
            for name in GATE_FILES {
                let result = self.copy_gate_file(name);
                if matches!(&result, Err(error) if !require_all && error.kind() == io::ErrorKind::NotFound)
                {
                    continue;
                }
                first_error = first_error.and(result);
            }
            first_error
        }

        fn copy_gate_file(&self, name: &str) -> io::Result<()> {
            let source = self.gate.join(name);
            let metadata = source.symlink_metadata()?;
            if !metadata.is_file() || metadata.len() > MAX_GATE_BYTES {
                return Err(io::Error::other(format!("invalid S2 gate file {name}")));
            }
            let file = File::open(source)?;
            let opened = file.metadata()?;
            if (opened.dev(), opened.ino()) != (metadata.dev(), metadata.ino()) {
                return Err(io::Error::other(format!("S2 gate file changed: {name}")));
            }
            let mut bytes = Vec::new();
            file.take(MAX_GATE_BYTES + 1).read_to_end(&mut bytes)?;
            if bytes.len() as u64 > MAX_GATE_BYTES {
                return Err(io::Error::other(format!("oversized S2 gate file {name}")));
            }
            let target = self.root.join("gate").join(name);
            match fs::read(&target) {
                Ok(previous) if previous == bytes => Ok(()),
                Ok(_) => Err(io::Error::other(format!(
                    "stand S2 gate capture changed: {name}"
                ))),
                Err(error) if error.kind() == io::ErrorKind::NotFound => publish(&target, &bytes),
                Err(error) => Err(error),
            }
        }
    }
}
