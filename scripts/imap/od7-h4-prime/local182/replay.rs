//! Serial replay of preserved timestamps. No cluster, live transport or latency verdict.
#![allow(dead_code)]
mod marker;
mod typed_buffer;
#[path = "p_window.rs"]
mod window;

use marker::{Event, Kind, MessageType};
use std::io::{self, BufRead, BufReader, BufWriter};
use std::fs::{File, OpenOptions};
use std::num::NonZeroU64;
use std::path::Path;
use typed_buffer::{InvocationFields as I, MessageFields as M, Payload as P, Row};

fn convert(event: &Event) -> io::Result<Row> {
    use Kind::*;
    let body = event.payload();
    let d = body.data;
    let payload = match event.kind {
        Applied | ReadState => P::PairIndex(d[0], NonZeroU64::new(d[1])
            .ok_or_else(|| io::Error::other("zero Raft index"))?),
        Lock => P::Two(d[0], d[1]),
        Begin => P::Begin(body.flag(), [d[0], d[1], d[2], d[3]], d[4].try_into().unwrap()),
        ReadContext => P::Invocation(d[0], d[1], I::ReadContext(body.wide(2).to_be_bytes()), true),
        Dispatch | DispatchDone => P::Invocation(d[0], d[1], I::Empty, true),
        Quorum => P::Invocation(d[0], d[1], I::Quorum(d[2]), true),
        Enqueued | Poll => P::Invocation(d[0], d[1], I::Empty, false),
        IndexDone => P::One(d[0]),
        Owner => P::Owner(body.flag(), d.try_into().unwrap()),
        SendStarted => P::Message(body.message(), d[0], d[1], M::Started),
        SendCancelled => P::Message(body.message(), d[0], d[1], M::Cancelled(body.wide(2))),
        SendFinished => P::Message(body.message(), d[0], d[1], M::Finished(body.flag(), body.wide(2))),
        Step => P::Message(body.message(), d[0], d[1], M::Step(body.flag(), d[2..].try_into().unwrap())),
    };
    Ok(Row { ns: event.ns, kind: event.kind.name(), context: event.context, payload })
}

fn main() -> io::Result<()> {
    // One instance per historical slot, four epochs per instance. Concurrent
    // producer tests are separate from this exact order / byte comparison.
    let argv: Vec<_> = std::env::args().skip(1).collect();
    if argv.len() != 14 {
        return Err(io::Error::other("usage: replay input_dir output_dir (epoch file rows) x 4"));
    }
    let engine = window::Window::new(1_000_000)?;
    let mut total = 0u64;
    let mut previous = 0u64;
    for args in argv[2..].chunks_exact(3) {
        let epoch: u64 = args[0].parse().map_err(io::Error::other)?;
        let name = &args[1];
        let count: usize = args[2].parse().map_err(io::Error::other)?;
        if epoch <= previous || !name.ends_with(".tsv") || name.contains(['/', '\\', ':'])
            || count == 0 || count > 1_000_000 || engine.begin().is_some() {
            return Err(io::Error::other("invalid epoch, name, count or initial admission"));
        }
        let mut input = BufReader::with_capacity(524288, File::open(Path::new(&argv[0]).join(name))?);
        let mut out = BufWriter::with_capacity(524288, OpenOptions::new().create_new(true).write(true)
            .open(Path::new(&argv[1]).join(name))?);
        engine.open(epoch)?;
        let mut line = String::new();
        let mut rows = 0;
        while input.read_line(&mut line)? != 0 {
            let item = Event::parse(&line)?;
            let row = convert(&item)?;
            engine.record(row)?;
            rows += 1;
            line.clear();
        }
        if rows != count || engine.close(epoch, &mut out)? != count || engine.begin().is_some() {
            return Err(io::Error::other("row accounting or OFF after close"));
        }
        engine.healthy()?;
        let bytes = out.get_ref().metadata()?.len();
        total += bytes;
        println!("{name}\t{epoch}\t{rows}\t{bytes}\t{total}");
        previous = epoch;
    }
    Ok(())
}
