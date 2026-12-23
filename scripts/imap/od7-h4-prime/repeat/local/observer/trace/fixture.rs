use super::{Duration, PathBuf, Value, fs, json, monotonic_ns, write_json};

pub(super) struct ProgressGate {
    pub(super) root: PathBuf,
    observe_b: bool,
    members: [u32; 3],
    window: Option<Window>,
}

struct Window {
    index: usize,
    arm: char,
    on: bool,
    opening: Value,
}

impl ProgressGate {
    pub(super) fn prepare(local: bool) -> Result<Option<Self>, String> {
        let Some(root) = std::env::var_os("HYDRACACHE_OD7_LOCAL_PROGRESS_ROOT") else { return Ok(None) };
        if !local { return Err("progress observer requires the local diagnostic fixture".into()); }
        let root = PathBuf::from(root);
        if !root.is_absolute() { return Err("progress observer root must be absolute".into()); }
        let observe_b = match std::env::var("HYDRACACHE_OD7_LOCAL_PROGRESS").as_deref() {
            Ok("0") => false,
            Ok("1") => true,
            _ => return Err("progress mode must be 0 or 1".into()),
        };
        fs::create_dir_all(&root).map_err(|error| error.to_string())?;
        if fs::read_dir(&root).map_err(|error| error.to_string())?.next().is_some() {
            return Err("progress observer root is not empty".into());
        }
        for slot in 0..3 {
            fs::create_dir(root.join(format!("member-{slot}"))).map_err(|error| error.to_string())?;
        }
        Ok(Some(Self { root, observe_b, members: [0; 3], window: None }))
    }

    pub(super) fn bind(&mut self, members: [u32; 3]) { self.members = members; }

    pub(super) fn on_for(&self, arm: char) -> bool { self.observe_b && arm == 'B' }

    async fn command(&self, command: &str, epoch: usize, on: bool) -> (Value, Option<String>) {
        use super::Instant;
        let mode = u8::from(on);
        let requested_ns = monotonic_ns();
        let mut acknowledgements = Vec::new();
        let result: Result<(), String> = async {
            for slot in 0..3 {
                let root = self.root.join(format!("member-{slot}"));
                let incoming = root.join("request.incoming");
                fs::write(&incoming, format!("{command}\t{epoch}\t{mode}")).map_err(|error| error.to_string())?;
                fs::rename(incoming, root.join("request")).map_err(|error| error.to_string())?;
            }
            let deadline = Instant::now() + Duration::from_secs(10);
            let mut observed = [false; 3];
            loop {
                for (slot, good) in observed.iter_mut().enumerate() {
                    if *good { continue; }
                    let root = self.root.join(format!("member-{slot}"));
                    if let Ok(error) = fs::read_to_string(root.join("progress.error")) {
                        return Err(format!("progress member {slot} controller: {error}"));
                    }
                    let pid = self.members[slot];
                    let expected = format!("{command}\t{epoch}\t{mode}\t{pid}");
                    if fs::read_to_string(root.join("ack")).as_deref().is_ok_and(|value| value == expected) {
                        acknowledgements.push(json!({"slot":slot, "pid":pid, "received_ns":monotonic_ns()}));
                        *good = true;
                    }
                }
                if observed.iter().all(|good| *good) { return Ok(()); }
                if Instant::now() >= deadline { return Err(format!("progress {command} gate timed out")); }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        }.await;
        let issue = result.err();
        (json!({"requested_ns":requested_ns, "confirmed_ns":monotonic_ns(),
                "acknowledgements":acknowledgements, "issue":issue}), issue)
    }

    pub(super) async fn open(&mut self, index: usize, arm: char) -> Result<(), String> {
        let on = self.on_for(arm);
        if self.members.contains(&0) || self.window.is_some() {
            return Err("progress window requires bound members and no active block".into());
        }
        self.window = Some(Window { index, arm, on, opening: Value::Null });
        let (receipt, issue) = self.command("open", index + 1, on).await;
        self.window.as_mut().expect("active progress window").opening = receipt;
        issue.map_or(Ok(()), Err)
    }

    pub(super) async fn close(&mut self) -> Result<(), String> {
        let Some(window) = self.window.take() else { return Ok(()) };
        let epoch = window.index + 1;
        let (receipt, issue) = self.command("close", epoch, window.on).await;
        let members: Vec<_> = self.members.iter().enumerate()
            .map(|(slot, pid)| json!({"slot":slot, "pid":pid})).collect();
        write_json(&self.root.join(format!("block-{:03}.json", window.index)), &json!({
            "schema_version":1, "index":window.index, "epoch":epoch, "arm":window.arm,
            "phase":"measurement", "on":window.on, "members":members,
            "open":window.opening, "close":receipt,
        }))?;
        issue.map_or(Ok(()), Err)
    }
}
