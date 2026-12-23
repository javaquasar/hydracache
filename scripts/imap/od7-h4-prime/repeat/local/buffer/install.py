"""Install the local typed trace overlay on an exact disposable §161 source tree."""

import argparse
import hashlib
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
RAFT = "crates/hydracache-cluster-raft/src/"
SERVER = "crates/hydracache-server/src/"
TESTS = "crates/hydracache-server/tests/support/"
PINS = {
    RAFT + "lib.rs": "a63b6d1db5675169d6d53176f1c9509fc55a1f7ff6838148d081f63f81e9a6f2",
    RAFT + "od7_read_trace.rs": "3d86f537e897655d6b922d700164bba7f31560d8d772b7023d28167f4f333a9b",
    RAFT + "read_index.rs": "9fafa001275e1b20cec55bf26f7f8f6577bd4fb364502e44f5daa421c1b7f733",
    SERVER + "hc2.rs": "6e9257f536e25f8b8086a36b3f9b40b116e9e9dfcbb8e873fd54cd2fc12cd3de",
    SERVER + "imap_owner_read.rs": "a9f5da045cea9f9fef51fd8accfe7aa689c40e7fc5e6a0e6a933de1a7e945836",
    TESTS + "imap_od7_ax42.rs": "35a8238963a37fe8c7d60a7a77b0a5b972675009359d6dfef06320ca55734786",
    TESTS + "imap_od7_ax42_support.rs": "99945f59cba71342883ef9651969ce0bae458feca4a4b02e47b6b9ff4453e230",
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def once(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f"unmatched source anchor {old[:120]!r}")
    return source.replace(old, new)


def select(legacy, typed, check, indent):
    def indented(text):
        return "\n".join(f"    {line}" for line in text.split("\n"))
    return (f"{indent}if {check}::buffer_enabled() {{\n"
            f"{indented(typed)}\n{indent}}} else {{\n{indented(legacy)}\n{indent}}}")


def mark_call(source, prefix, name, replacement, indent, check=None):
    start = f'{indent}{prefix}(\n{indent}    "{name}",\n'
    end = f"\n{indent});"
    if source.count(start) != 1:
        raise ValueError(f"unmatched {prefix} call {name}")
    left, tail = source.split(start)
    body, right = tail.split(end, 1)
    if check:
        replacement = select(start + body + end, replacement, check, indent)
    return left + replacement + right


def driver(source):
    source = once(source, "atomic::{AtomicBool, Ordering}", "atomic::{AtomicBool, AtomicU64, Ordering}")
    source = once(source, "const MAX_ROWS: usize = 1_000_000;",
                  "const MAX_ROWS: usize = 1_000_000;\n\n" + (HERE / "capture_driver.rs").read_text("utf8").strip())
    source = once(source, "struct Capture {\n", "struct Capture {\n    buffer: Option<Buffer>,\n")
    source = once(source, "            let output = File::create_new(", """            let buffer = match std::env::var("HYDRACACHE_OD7_LOCAL_TRACE_BUFFER").as_deref() {
                Ok("1") => {
                    assert!(ax42.is_some() && std::env::var_os("HYDRACACHE_OD7_LANE_TEST_DIR").is_none(),
                            "typed capture is exclusive to the gated local H4 fixture");
                    BUFFER_ENABLED.store(true, Ordering::Release);
                    Some(Buffer::new(dir.clone()))
                }
                Ok("0") | Err(_) => None,
                Ok(_) => panic!("invalid local typed buffer mode"),
            };
            let output = File::create_new(""")
    source = once(source, "Some(Mutex::new(Capture {\n", "Some(Mutex::new(Capture {\n                buffer,\n")
    source = once(source, '                capture.output.flush().expect("flush marked trace");',
                  '''                BUFFER_EPOCH.store(0, Ordering::Release);
                let Capture { buffer, output, .. } = &mut *capture;
                if let Some(buffer) = buffer {
                    buffer.rows.drain(output.as_mut()).expect("drain typed trace");
                }
                capture.output.flush().expect("flush marked trace");''')
    source = once(source, "                let dropped = capture.dropped;",
                  "                let dropped = capture.dropped.max(usize::from(capture.buffer.as_ref().is_some_and(|b| b.invalid)));")
    source = once(source, '                drop(capture);\n                AX42_MARKED.store',
                  '''                if enabled == "1" && capture.buffer.is_some() {
                    BUFFER_EPOCH.store(epoch, Ordering::Release);
                }
                drop(capture);
                AX42_MARKED.store''')
    source = once(source, '        let mut capture = capture.lock().expect("OD-7 capture lock");\n        if capture.mono_origin',
                  '''        let mut capture = capture.lock().expect("OD-7 capture lock");
        if let Some(buffer) = capture.buffer.as_mut() {
            if buffer_epoch() != 0 {
                buffer.fail("untyped event in a typed window");
                capture.dropped += 1;
            }
            return;
        }
        if capture.mono_origin''')
    source = once(source, "pub struct Message {\n    pub context: Context,",
                  "pub struct Message {\n    epoch: u64,\n    pub context: Context,")
    source = once(source, "        let kind = message.get_msg_type();",
                  "        let epoch = buffer_epoch();\n        let kind = message.get_msg_type();")
    source = once(source, "        Some(Self {\n            context: bytes.try_into().ok()?,",
                  "        Some(Self {\n            epoch,\n            context: bytes.try_into().ok()?,")
    start = "    pub fn record(self, kind: &'static str, fields: fmt::Arguments<'_>) {"
    end = "\n}\n\npub struct Outbound"
    left, rest = source.split(start, 1)
    original_body, right = rest.split(end, 1)
    source = left + start + original_body + "\n\n" + """    pub fn record_typed(self, kind: &'static str, fields: MessageFields) {
        record_in_epoch(kind, Some(self.context),
                        Payload::Message(self.kind, self.source, self.target, fields), Some(self.epoch));
    }""" + end + right
    source = once(source, '        message.record("send_started", format_args!(""));',
                  '''        if buffer_enabled() {
            message.record_typed("send_started", MessageFields::Started);
        } else {
            message.record("send_started", format_args!(""));
        }''')
    source = mark_call(source, "self.message.record", "send_finished",
                       '''        self.message.record_typed(
            "send_finished", MessageFields::Finished(ok, self.sent_at.elapsed().as_nanos()),
        );''', "        ", check="self")
    source = mark_call(source, "self.message.record", "send_cancelled",
                       '''            self.message.record_typed(
                "send_cancelled", MessageFields::Cancelled(self.sent_at.elapsed().as_nanos()),
            );''', "            ", check="self")
    return source


def step(source):
    return mark_call(source, "message.record", "step", """            message.record_typed(
                "step",
                od7_read_trace::MessageFields::Step(accepted, [
                    lock_ns, step_ns, ready_ns, flushes - flush_before.0, flush_ns - flush_before.1,
                ]),
            );""", "            ", check="od7_read_trace")


def raft_reader(source):
    names = {
        "begin": ("            ", "trace::Payload::Begin(is_leader, [lock_ns, ready_ns, flushes - flush_before, flush_ns - flush_ns_before], outbound.len())", "context"),
        "apply_lock": ("            ", "trace::Payload::Two(lock_ns, snapshot_ns)", "self.context"),
        "read_state": ("                        ", "trace::Payload::PairIndex(trace::elapsed_ns(pending.issued_at), index)", "*context"),
        "applied": ("                    ", "trace::Payload::PairIndex(trace::elapsed_ns(pending.read_state_at), index)", "context"),
    }
    for kind, (indent, shape, ctx) in names.items():
        source = mark_call(source, "trace::record", kind,
                           f'{indent}trace::record_typed("{kind}", Some({ctx}), {shape});', indent, check="trace")
    legacy = '            trace::record("cancel", Some(*context), format_args!(""));'
    typed = '            trace::record_typed("cancel", Some(*context), trace::Payload::Empty);'
    return once(source, legacy, select(legacy, typed, "trace", "            "))


def hc2(source):
    locate = "#[cfg(feature = \"od7-read-trace\")]\nfn od7_response_stage"
    source = once(source, locate, """#[cfg(feature = "od7-read-trace")]
pub(crate) fn od7_invocation_typed(
    stage: &'static str,
    fields: hydracache_cluster_raft::od7_read_trace::InvocationFields,
) {
    use hydracache_cluster_raft::od7_read_trace::{buffer_enabled, record_typed, InvocationFields, Payload};
    if buffer_enabled() {
        let _ = OD7_INVOCATION.try_with(|&(generation, correlation)| {
            record_typed(stage, None, Payload::Invocation(generation, correlation, fields, true));
        });
    } else {
        match fields {
            InvocationFields::Empty => od7_invocation_stage(stage, format_args!("")),
            InvocationFields::Quorum(ns) => od7_invocation_stage(stage, format_args!("{ns}")),
            InvocationFields::ReadContext(context) => od7_invocation_stage(
                stage, format_args!("{:032x}", u128::from_be_bytes(context)),
            ),
        }
    }
}

""" + locate)
    for name in ("hc2_dispatch", "hc2_dispatch_done", "h2_dispatch_cancelled"):
        source = once(source, f'od7_invocation_stage("{name}", format_args!(""));',
                      f'od7_invocation_typed("{name}", hydracache_cluster_raft::od7_read_trace::InvocationFields::Empty);')
    source = once(source, '''            hydracache_cluster_raft::od7_read_trace::record(
                stage,
                None,
                format_args!("{}\\t{}", envelope.connection_generation, envelope.correlation_id),
            );''',
                  '''            use hydracache_cluster_raft::od7_read_trace as trace;
            if trace::buffer_enabled() {
                trace::record_typed(stage, None, trace::Payload::Invocation(
                    envelope.connection_generation, envelope.correlation_id, trace::InvocationFields::Empty, false,
                ));
            } else {
                trace::record(
                    stage,
                    None,
                    format_args!("{}\\t{}", envelope.connection_generation, envelope.correlation_id),
                );
            }''')
    return mark_call(source, "hydracache_cluster_raft::od7_read_trace::record", "stream_error",
                     """                hydracache_cluster_raft::od7_read_trace::record_stream_error(
                    status.code() as usize, status.message(),
                );""", "                ", check="hydracache_cluster_raft::od7_read_trace")


def owner(source):
    source = once(source, '''crate::hc2::od7_invocation_stage(
                "h2_get_read_index_context",
                format_args!("{:032x}", u128::from_be_bytes(context)),
            );''', '''crate::hc2::od7_invocation_typed(
                "h2_get_read_index_context", trace::InvocationFields::ReadContext(context),
            );''')
    source = once(source, 'crate::hc2::od7_invocation_stage("hc2_read_quorum", format_args!("{quorum_ns}"));',
                  'crate::hc2::od7_invocation_typed("hc2_read_quorum", trace::InvocationFields::Quorum(quorum_ns));')
    source = mark_call(source, "trace::record", "owner_read",
                       '''        trace::record_typed(
            "owner_read", Some(context),
            trace::Payload::Owner(result.is_ok(), [
                trace::elapsed_ns(started), routing_ns, quorum_ns, lane_ns, prefix_ns, lookup_ns,
            ]),
        );''', "        ", check="trace")
    legacy = '''        trace::record(
            stage,
            context,
            format_args!("{}", trace::elapsed_ns(wait_started)),
        );'''
    typed = '''        trace::record_typed(
            stage, context, trace::Payload::One(trace::elapsed_ns(wait_started)),
        );'''
    return once(source, legacy, select(legacy, typed, "trace", "        "))


def fixture_support(source):
    source = once(source, '    pub(super) fn off_receipt(&self) -> Result<Value, String> {',
                  '''    pub(super) fn buffer_faults(&self) -> Vec<Value> {
        self.directories.iter().enumerate().filter_map(|(slot, dir)| {
            match fs::read_to_string(dir.join("od7-local-buffer-fault")) {
                Ok(reason) => Some(json!({"slot":slot,"issue":reason.trim()})),
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
                Err(error) => Some(json!({"slot":slot,"issue":error.kind().to_string()})),
            }
        }).collect()
    }

    pub(super) fn off_receipt(&self) -> Result<Value, String> {
        if !self.buffer_faults().is_empty() {
            return Err("server marker buffer fault".into());
        }''')
    return once(source, "        let mut errors = Vec::new();\n        for (slot, dir) in self.directories",
                "        let mut errors = self.buffer_faults();\n        for (slot, dir) in self.directories")


def fixture_main(source):
    return once(source, "    stages.and(after_placement).and(fixed_final).and(cleanup)",
                '''    let buffer_status = if let Some(trace) = &server_trace {
        let faults = trace.buffer_faults();
        if faults.is_empty() {
            Ok(())
        } else {
            write_json(&output.join("local-buffer-faults.json"), &json!({"faults":faults}))?;
            Err("server marker buffer fault".into())
        }
    } else {
        Ok(())
    };
    stages.and(after_placement).and(fixed_final).and(cleanup).and(buffer_status)''')


def materialize(root):
    root = root.resolve(strict=True)
    live_root = HERE.parents[5]
    if root == live_root or (root / ".git").exists() or root in live_root.parents:
        raise ValueError("use a disposable source extraction")
    transforms = {
        RAFT + "lib.rs": step,
        RAFT + "od7_read_trace.rs": driver,
        RAFT + "read_index.rs": raft_reader,
        SERVER + "hc2.rs": hc2,
        SERVER + "imap_owner_read.rs": owner,
        TESTS + "imap_od7_ax42.rs": fixture_main,
        TESTS + "imap_od7_ax42_support.rs": fixture_support,
    }
    paths = {}
    for key, transform in transforms.items():
        file = root / key
        raw = file.read_bytes()
        if file.resolve() != file or sha(raw) != PINS[key]:
            raise ValueError(f"previous §161 shape differs for {key}")
        out = transform(raw.decode("utf8").replace("\r\n", "\n"))
        paths[key] = out.encode()
    added = RAFT + "od7_local_typed_buffer.rs"
    if (root / added).exists() or (root / added).resolve() != (root / added):
        raise ValueError("overlay destination must be absent and inside the disposable copy")
    paths[added] = (HERE / "capture.rs").read_bytes()
    receipt = root / "od7-local-buffer-overlay.json"
    if receipt.exists():
        raise ValueError("overlay receipt already present")
    for key, content in paths.items():
        (root / key).write_bytes(content)
    result = {"base": PINS, "overlay": {key: sha(body) for key, body in paths.items()}}
    with receipt.open("x", encoding="utf8") as file:
        json.dump(result, file, indent=2, sort_keys=True)
        file.write("\n")
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    args = cli.parse_args()
    print(json.dumps(materialize(args.source), sort_keys=True))
