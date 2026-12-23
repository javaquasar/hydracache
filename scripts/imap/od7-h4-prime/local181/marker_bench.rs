//! Standalone timing for the original, §162 and packed §181 collectors.
#[allow(dead_code)]
#[path = "../repeat/local/buffer/capture.rs"]
mod capture;
mod marker;

use marker::{Event, Kind, MessageType, Packed, Record};
use std::fs::{File, OpenOptions};
use std::hint::black_box;
use std::io::{self, BufRead, BufReader, BufWriter, Write};
use std::path::Path;
use std::sync::Mutex;
use std::time::Instant;

const MAX_ROWS: usize = 1_000_000;
const SAMPLE_STRIDE: usize = 32;

struct Legacy {
    output: Box<dyn Write + Send>,
    rows: usize,
    dropped: usize,
    origin: Instant,
    marked: bool,
}

// Active monotonic branch of od7_read_trace.rs::record. The archive timestamp
// replaces the clock result only after reading the same clock before the lock.
#[inline(never)]
fn legacy_record(
    capture: &Mutex<Legacy>,
    archived_ns: u128,
    kind: &'static str,
    context: Option<[u8; 16]>,
    fields: std::fmt::Arguments<'_>,
) {
    let pair_time = Instant::now();
    let mut capture = capture.lock().expect("OD-7 capture lock");
    if !capture.marked {
        return;
    }
    if capture.rows == MAX_ROWS {
        capture.dropped += 1;
        return;
    }
    assert!(capture.rows < MAX_ROWS, "OD-7 capture capacity exhausted");
    let context = context.map_or(0, u128::from_be_bytes);
    black_box(
        pair_time
            .saturating_duration_since(capture.origin)
            .as_nanos(),
    );
    let ns = archived_ns;
    writeln!(capture.output, "{ns}\t{kind}\t{context:032x}\t{fields}").expect("write OD-7 capture");
    capture.rows += 1;
}

#[inline(never)]
fn buffer162_record(rows: &Mutex<capture::Rows>, epoch: u64, origin: Instant, event: &Event) {
    use Kind::*;
    use capture::{InvocationFields as I, MessageFields as M, Payload as P};
    let body = event.payload();
    let d = body.data;
    let payload = match event.kind {
        Applied | Lock | ReadState => P::Two(d[0], d[1]),
        Begin => P::Begin(
            body.flag(),
            [d[0], d[1], d[2], d[3]],
            d[4].try_into().unwrap(),
        ),
        ReadContext => P::Invocation(d[0], d[1], I::ReadContext(body.wide(2).to_be_bytes()), true),
        Dispatch | DispatchDone => P::Invocation(d[0], d[1], I::Empty, true),
        Quorum => P::Invocation(d[0], d[1], I::Quorum(d[2]), true),
        Enqueued | Poll => P::Invocation(d[0], d[1], I::Empty, false),
        IndexDone => P::One(d[0]),
        Owner => P::Owner(body.flag(), d.try_into().unwrap()),
        SendStarted => P::Message(body.message(), d[0], d[1], M::Started),
        SendCancelled => P::Message(body.message(), d[0], d[1], M::Cancelled(body.wide(2))),
        SendFinished => P::Message(
            body.message(),
            d[0],
            d[1],
            M::Finished(body.flag(), body.wide(2)),
        ),
        Step => P::Message(
            body.message(),
            d[0],
            d[1],
            M::Step(body.flag(), d[2..].try_into().unwrap()),
        ),
    };
    let pair_time = Instant::now();
    let mut queue = rows.lock().expect("OD-7 capture lock");
    assert_eq!(
        capture::admission(epoch, black_box(epoch), Some(epoch)),
        capture::Admission::Accept
    );
    black_box(pair_time.saturating_duration_since(origin).as_nanos());
    let row = capture::Row {
        ns: event.ns,
        kind: event.kind.name(),
        context: event.context,
        payload,
    };
    assert!(queue.push(row));
}

#[inline(never)]
fn packed_record(queue: &Packed, epoch: u64, origin: Instant, event: &Event) {
    let payload = event.payload();
    let Some(payload) = marker::Body::typed(
        payload.kind,
        payload.data,
        payload.message(),
        payload.flag(),
    ) else {
        panic!("invalid packet: {:?}", queue.reject_unsupported());
    };
    black_box(Instant::now().saturating_duration_since(origin).as_nanos());
    assert_eq!(
        queue.record(
            black_box(epoch),
            Some(epoch),
            event.ns,
            event.context,
            payload
        ),
        Record::Stored
    );
}

fn measure(events: &[Event], rotation: usize, mut call: impl FnMut(&Event)) -> (u128, Vec<u128>) {
    let mut samples = Vec::with_capacity(events.len().div_ceil(SAMPLE_STRIDE));
    let mut batch_ns = 0;
    let mut start = 0;
    let mut random = 0x94d0_49bb_1331_11ebu64 ^ rotation as u64;
    for block in (0..events.len()).step_by(SAMPLE_STRIDE) {
        // One deterministic sample per group, avoiding an alignment with page
        // boundaries. Each collector sees the same indices within a round.
        random ^= random << 13;
        random ^= random >> 7;
        random ^= random << 17;
        let pos = block + random as usize % SAMPLE_STRIDE.min(events.len() - block);
        let batch = Instant::now();
        for event in &events[start..pos] {
            call(event);
        }
        batch_ns += batch.elapsed().as_nanos();
        let sample = Instant::now();
        call(&events[pos]);
        let elapsed = sample.elapsed().as_nanos();
        batch_ns += elapsed;
        samples.push(elapsed);
        start = pos + 1;
    }
    let batch = Instant::now();
    for event in &events[start..] {
        call(event);
    }
    batch_ns += batch.elapsed().as_nanos();
    (batch_ns, samples)
}

fn save_stats(
    mode: &str,
    steps: (u128, Vec<u128>),
    times: (u128, u128),
    rows: usize,
    memory: (usize, usize),
    output: &Path,
) -> io::Result<()> {
    let (hot_ns, mut samples) = steps;
    let (setup_ns, drain_ns) = times;
    let (staging_bytes, reserve_bytes) = memory;
    // Keep unsorted samples so a reader can independently reduce tails.
    let mut sample_file = BufWriter::new(
        OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(output.with_extension("samples"))?,
    );
    for sample in &samples {
        writeln!(sample_file, "{sample}")?;
    }
    sample_file.flush()?;
    samples.sort_unstable();
    let p99 = samples[(samples.len() * 99).div_ceil(100) - 1];
    println!(
        "{mode}\t{rows}\t{hot_ns}\t{drain_ns}\t{}\t{p99}\t{staging_bytes}\t{setup_ns}\t{reserve_bytes}",
        samples.len()
    );
    Ok(())
}

fn replay(
    mode: &str,
    events: &[Event],
    epoch: u64,
    rotation: usize,
    path: &Path,
) -> io::Result<()> {
    let setup_start = Instant::now();
    let file = OpenOptions::new().create_new(true).write(true).open(path)?;
    let output = BufWriter::new(file);
    let origin = Instant::now();
    let (steps, setup, drain, bytes, reserve) = match mode {
        "legacy" => {
            let capture = Mutex::new(Legacy {
                output: Box::new(output),
                rows: 0,
                dropped: 0,
                origin,
                marked: true,
            });
            let setup = setup_start.elapsed().as_nanos();
            let steps = measure(events, rotation, |event| {
                event.payload().with_args(|fields| {
                    legacy_record(
                        &capture,
                        event.ns,
                        event.kind.name(),
                        (event.context != 0).then(|| event.context.to_be_bytes()),
                        fields,
                    )
                });
            });
            let mut capture = capture.into_inner().unwrap();
            assert_eq!(capture.rows, events.len());
            assert_eq!(capture.dropped, 0);
            let start = Instant::now();
            capture.output.flush()?;
            (steps, setup, start.elapsed().as_nanos(), 0, 0)
        }
        "buffer162" => {
            let mut output = output;
            let rows = Mutex::new(capture::Rows::new(MAX_ROWS));
            let setup = setup_start.elapsed().as_nanos();
            let steps = measure(events, rotation, |event| {
                buffer162_record(&rows, epoch, origin, event)
            });
            let mut rows = rows.into_inner().unwrap();
            let start = Instant::now();
            rows.drain(&mut output)?;
            output.flush()?;
            (
                steps,
                setup,
                start.elapsed().as_nanos(),
                events.len() * size_of::<capture::Row>(),
                MAX_ROWS * size_of::<capture::Row>(),
            )
        }
        "packed" => {
            let mut output = output;
            // Same row cap as the original and a worst-case word cap for the known shapes.
            let queue = Packed::new(MAX_ROWS, 13 * MAX_ROWS).map_err(io::Error::other)?;
            queue.open(epoch).unwrap();
            let setup = setup_start.elapsed().as_nanos();
            let steps = measure(events, rotation, |event| {
                packed_record(&queue, epoch, origin, event)
            });
            let start = Instant::now();
            let (rows, bytes) = queue.close(epoch, &mut output).unwrap();
            let drain = start.elapsed().as_nanos();
            let words = events.iter().map(|event| 5 + event.len).sum::<usize>();
            assert_eq!((rows, bytes), (events.len(), words * size_of::<u64>()));
            (steps, setup, drain, bytes, 13 * MAX_ROWS * size_of::<u64>())
        }
        _ => return Err(io::Error::other("unknown benchmark mode")),
    };
    save_stats(
        mode,
        steps,
        (setup, drain),
        events.len(),
        (bytes, reserve),
        path,
    )
}

fn main() -> io::Result<()> {
    // Input files represent exactly one slot/window. Parsing stays outside all timings.
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [input, epoch, out, order @ ..] = args.as_slice() else {
        return Err(io::Error::other(
            "usage: marker_bench input epoch output-directory mode ...",
        ));
    };
    let epoch = epoch.parse::<u64>().map_err(io::Error::other)?;
    let mut reader = BufReader::new(File::open(input)?);
    let mut line = String::new();
    let mut events = Vec::new();
    while reader.read_line(&mut line)? != 0 {
        events.push(Event::parse(&line)?);
        line.clear();
    }
    if events.len() < SAMPLE_STRIDE || events.len() > MAX_ROWS || order.is_empty() {
        return Err(io::Error::other("invalid replay size or missing order"));
    }
    for (index, mode) in order.iter().enumerate() {
        replay(
            mode,
            &events,
            epoch,
            index / 3,
            &Path::new(out).join(format!("{index}-{mode}.tsv")),
        )?;
    }
    Ok(())
}
