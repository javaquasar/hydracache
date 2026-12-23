"""Adapt the original §162 transformations to the prepared window and sealed S2."""
from pathlib import Path
from p_install import old

HERE = Path(__file__).resolve().parent
once = old.once

def prepared_trace(source):
    source = once(source, "struct Capture {", (HERE / "p_driver.rs").read_text("utf8") + "\nstruct Capture {")
    source = once(source, "                AX42_CONTROLLED.store(true, Ordering::Release);", '''                let origin = h6::capture_origin();
                match std::env::var("HYDRACACHE_OD7_LOCAL_TRACE_BUFFER").as_deref() {
                    Ok("1") => {
                        assert!(std::env::var_os("HYDRACACHE_OD7_LANE_TEST_DIR").is_none(),
                                "prepared capture cannot run with a lane test");
                        let recorder = Prepared {
                            origin,
                            fault_file: dir.join("od7-local-buffer-fault"),
                            window: Window::new(MAX_ROWS).expect("prepare recorder capacity"),
                        };
                        assert!(PREPARED.set(recorder).is_ok());
                    }
                    Ok("0") | Err(_) => {}
                    Ok(_) => panic!("invalid local typed buffer mode"),
                }
                AX42_CONTROLLED.store(true, Ordering::Release);''')
    source = once(source, "(Box::new(BufWriter::new(output)), Some(h6::capture_origin()))",
                          "(Box::new(BufWriter::new(output)), Some(origin))")
    source = once(source, "fn watch_ax42(dir: PathBuf) {", (HERE / "p_gate.rs").read_text("utf8") +
                  "\nfn watch_ax42(dir: PathBuf) {\n    let mut active = None;")
    source = once(source, '                assert!(epoch.parse::<u64>().is_ok() && matches!(enabled, "0" | "1"));',
                  '''                let epoch = epoch.parse::<u64>().expect("OD-7 trace epoch");
                assert!(matches!(enabled, "0" | "1"));
                if let Some(prepared) = PREPARED.get() {
                    let capture = CAPTURE.get().and_then(Option::as_ref).expect("prepared capture");
                    let (rows, dropped) = prepared_gate(prepared, capture, &mut active, epoch, enabled == "1");
                    let bytes = std::fs::metadata(dir.join("od7-read-trace.tsv"))
                        .expect("OD-7 trace file size").len();
                    std::fs::write(&incoming, format!("{value}\\t{rows}\\t{dropped}\\t{bytes}"))
                        .expect("prepared trace acknowledgement");
                    std::fs::rename(&incoming, &ack).expect("publish prepared trace acknowledgement");
                    previous = value;
                    continue;
                }''')
    source = once(source, '                let epoch = epoch.parse().expect("AX42 trace epoch");\n', '')
    source = once(source, '    if let Some(capture) = capture() {\n        let pair_time',
                  '''    let writer = capture();
    if let Some(prepared) = PREPARED.get() {
        if let Some(_work) = begin_work() {
            retain_fault(prepared, &prepared.window.reject("untyped event in a typed window"));
        }
        return;
    }
    if let Some(capture) = writer {
        let pair_time''')
    source = once(source, "pub struct Outbound {\n    message: Message,", '''impl Message {
    pub fn record_typed(self, work: Option<&Work>, kind: &'static str, fields: MessageFields) {
        record_in_work(work, kind, Some(self.context), Payload::Message(self.kind, self.source, self.target, fields));
    }
}

pub struct Outbound {
    work: Option<Work>,
    message: Message,''')
    source = once(source, '''        let message = Message::from_wire(wire)?;
        message.record("send_started", format_args!(""));
        Some(Self {
            message,''', '''        let work = begin_work();
        let message = if work.is_some() {
            Message::read(&wire.decode().ok()?)?
        } else {
            Message::from_wire(wire)?
        };
        if buffer_enabled() {
            work.as_ref()?;
            message.record_typed(work.as_ref(), "send_started", MessageFields::Started);
        } else {
            message.record("send_started", format_args!(""));
        }
        Some(Self {
            work,
            message,''')
    for kind, field, indent in [
        ("send_finished", "MessageFields::Finished(ok, self.sent_at.elapsed().as_nanos())", "        "),
        ("send_cancelled", "MessageFields::Cancelled(self.sent_at.elapsed().as_nanos())", "            "),
    ]:
        source = old.mark_call(source, "self.message.record", kind,
            f'{indent}self.message.record_typed(self.work.as_ref(), "{kind}", {field});', indent, check="self")
    return source

def raft_step(source):
    source = old.step(source)
    source = once(source, '''        #[cfg(feature = "od7-read-trace")]
        let read_message =
            od7_read_trace::start().and_then(|_| od7_read_trace::Message::read(&message));''',
        '''        #[cfg(feature = "od7-read-trace")]
        let prepared = od7_read_trace::buffer_enabled();
        #[cfg(feature = "od7-read-trace")]
        let work = od7_read_trace::begin_work();
        #[cfg(feature = "od7-read-trace")]
        let read_message = if prepared {
            work.as_ref().and_then(|_| od7_read_trace::Message::read(&message))
        } else {
            od7_read_trace::start().and_then(|_| od7_read_trace::Message::read(&message))
        };''')
    source = once(source, 'message.record_typed(\n                    "step",',
                          'message.record_typed(\n                    work.as_ref(), "step",')
    source = source.replace("read_message.and_then(|_| od7_read_trace::start())",
                            "read_message.map(|_| std::time::Instant::now())")
    start = source.index("        let reservation = reserve(&state, &message)?;", source.index("    fn step_inbound"))
    end = source.index("        result\n    }", start)
    body = source[start:end]
    trailing = "        result\n    }"
    assert source[end:].startswith(trailing)
    wrapped = "        let run_step = || {\n" + "".join("    " + line if line.strip() else line for line in body.splitlines(True))
    wrapped += """            result
        };
        #[cfg(feature = "od7-read-trace")]
        let result = od7_read_trace::with_thread_work(work.as_ref(), run_step);
        #[cfg(not(feature = "od7-read-trace"))]
        let result = run_step();
        result
    }"""
    return source[:start] + wrapped + source[end + len(trailing):]
