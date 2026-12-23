//! Diagnostic writer and typed input for the §181 archive replay.
use std::io::{self, Write};
use std::sync::Mutex;

#[derive(Clone, Copy, Debug)]
pub enum MessageType {
    MsgHeartbeat,
    MsgHeartbeatResponse,
    MsgReadIndex,
    MsgReadIndexResp,
}

const MESSAGES: [MessageType; 4] = [
    MessageType::MsgHeartbeat,
    MessageType::MsgHeartbeatResponse,
    MessageType::MsgReadIndex,
    MessageType::MsgReadIndexResp,
];

#[repr(u8)]
#[derive(Clone, Copy, Debug)]
pub enum Kind {
    Applied,
    Lock,
    Begin,
    ReadContext,
    Dispatch,
    DispatchDone,
    Quorum,
    Enqueued,
    Poll,
    IndexDone,
    Owner,
    ReadState,
    SendCancelled,
    SendFinished,
    SendStarted,
    Step,
}

const KINDS: [(Kind, &str, &str); 16] = [
    (Kind::Applied, "applied", "nn"),
    (Kind::Lock, "apply_lock", "nn"),
    (Kind::Begin, "begin", "bnnnnn"),
    (Kind::ReadContext, "h2_get_read_index_context", "nnh"),
    (Kind::Dispatch, "hc2_dispatch", "nne"),
    (Kind::DispatchDone, "hc2_dispatch_done", "nne"),
    (Kind::Quorum, "hc2_read_quorum", "nnn"),
    (Kind::Enqueued, "hc2_reply_enqueued", "nn"),
    (Kind::Poll, "hc2_reply_grpc_poll", "nn"),
    (Kind::IndexDone, "index_done", "n"),
    (Kind::Owner, "owner_read", "bnnnnnn"),
    (Kind::ReadState, "read_state", "nn"),
    (Kind::SendCancelled, "send_cancelled", "mnnw"),
    (Kind::SendFinished, "send_finished", "mnnbw"),
    (Kind::SendStarted, "send_started", "mnne"),
    (Kind::Step, "step", "mnnbnnnnn"),
];

impl Kind {
    pub fn name(self) -> &'static str {
        KINDS[self as usize].1
    }

    fn len(self) -> usize {
        const WIDTH: [usize; KINDS.len()] = {
            let mut width = [0; KINDS.len()];
            let mut kind = 0;
            while kind < width.len() {
                let schema = KINDS[kind].2.as_bytes();
                let mut field = 0;
                while field < schema.len() {
                    width[kind] += match schema[field] {
                        b'w' | b'h' => 2,
                        b'n' => 1,
                        _ => 0,
                    };
                    field += 1;
                }
                kind += 1;
            }
            width
        };
        WIDTH[self as usize]
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Event {
    pub ns: u128,
    pub context: u128,
    pub kind: Kind,
    words: [u64; 8],
    pub len: usize,
    // The enum discriminant and bool fit in the packet header.
    flags: u64,
}

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn words(value: u128) -> [u64; 2] {
    [value as u64, (value >> 64) as u64]
}
fn wide(low: u64, high: u64) -> u128 {
    (u128::from(high) << 64) | u128::from(low)
}

impl Event {
    pub fn parse(line: &str) -> io::Result<Self> {
        let line = line
            .strip_suffix('\n')
            .ok_or_else(|| invalid("incomplete TSV line"))?;
        let mut fields = line.split('\t');
        let ns = field(&mut fields)?.parse().map_err(|_| invalid("clock"))?;
        let name = field(&mut fields)?;
        let (kind, _, schema) = KINDS
            .iter()
            .find(|(_, label, _)| *label == name)
            .ok_or_else(|| invalid("unknown event shape"))?;
        let context = parse_hex(field(&mut fields)?)?;
        let mut event = Self {
            ns,
            context,
            kind: *kind,
            words: [0; 8],
            len: 0,
            flags: 0,
        };
        for token in schema.bytes() {
            let value = field(&mut fields)?;
            match token {
                b'n' => event.add(value.parse().map_err(|_| invalid("u64 field"))?),
                b'w' | b'h' => {
                    let value = if token == b'h' {
                        parse_hex(value)?
                    } else {
                        value.parse().map_err(|_| invalid("u128 field"))?
                    };
                    for word in words(value) {
                        event.add(word);
                    }
                }
                b'm' => {
                    event.flags |= match value {
                        "MsgHeartbeat" => 0,
                        "MsgHeartbeatResponse" => 1,
                        "MsgReadIndex" => 2,
                        "MsgReadIndexResp" => 3,
                        _ => return Err(invalid("message type")),
                    }
                }
                b'b' => {
                    event.flags |= match value {
                        "true" => 4,
                        "false" => 0,
                        _ => return Err(invalid("bool field")),
                    }
                }
                b'e' if value.is_empty() => {}
                _ => return Err(invalid("unexpected field")),
            }
        }
        if fields.next().is_some() {
            return Err(invalid("extra field"));
        }
        Ok(event)
    }

    fn add(&mut self, value: u64) {
        self.words[self.len] = value;
        self.len += 1;
    }

    pub fn payload(&self) -> Body<'_> {
        Body {
            kind: self.kind,
            data: &self.words[..self.len],
            flags: self.flags,
        }
    }
}

fn field<'a>(fields: &mut impl Iterator<Item = &'a str>) -> io::Result<&'a str> {
    fields.next().ok_or_else(|| invalid("missing field"))
}

fn parse_hex(value: &str) -> io::Result<u128> {
    if value.len() != 32
        || !value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(invalid("hex context"));
    }
    u128::from_str_radix(value, 16).map_err(|_| invalid("hex context"))
}

#[derive(Clone, Copy)]
pub struct Body<'a> {
    pub kind: Kind,
    pub data: &'a [u64],
    flags: u64,
}

impl Body<'_> {
    pub fn message(self) -> MessageType {
        MESSAGES[(self.flags & 3) as usize]
    }
    pub fn flag(self) -> bool {
        self.flags & 4 != 0
    }
    pub fn wide(self, offset: usize) -> u128 {
        wide(self.data[offset], self.data[offset + 1])
    }

    // Match the callers' typed format_args! rather than formatting pre-rendered TSV.
    pub fn with_args<T>(self, output: impl FnOnce(std::fmt::Arguments<'_>) -> T) -> T {
        use Kind::*;
        let d = self.data;
        let flag = self.flag();
        let msg = self.message();
        match self.kind {
            Applied | Lock | ReadState | Enqueued | Poll => {
                output(format_args!("{}\t{}", d[0], d[1]))
            }
            Begin => output(format_args!(
                "{flag}\t{}\t{}\t{}\t{}\t{}",
                d[0], d[1], d[2], d[3], d[4]
            )),
            ReadContext => output(format_args!("{}\t{}\t{:032x}", d[0], d[1], self.wide(2))),
            Dispatch | DispatchDone => output(format_args!("{}\t{}\t", d[0], d[1])),
            Quorum => output(format_args!("{}\t{}\t{}", d[0], d[1], d[2])),
            IndexDone => output(format_args!("{}", d[0])),
            Owner => output(format_args!(
                "{flag}\t{}\t{}\t{}\t{}\t{}\t{}",
                d[0], d[1], d[2], d[3], d[4], d[5]
            )),
            SendCancelled => output(format_args!(
                "{msg:?}\t{}\t{}\t{}",
                d[0],
                d[1],
                self.wide(2)
            )),
            SendFinished => output(format_args!(
                "{msg:?}\t{}\t{}\t{flag}\t{}",
                d[0],
                d[1],
                self.wide(2)
            )),
            SendStarted => output(format_args!("{msg:?}\t{}\t{}\t", d[0], d[1])),
            Step => output(format_args!(
                "{msg:?}\t{}\t{}\t{flag}\t{}\t{}\t{}\t{}\t{}",
                d[0], d[1], d[2], d[3], d[4], d[5], d[6]
            )),
        }
    }

    // Callers can pass numeric fields directly. Valueless trailing tabs are implicit in Kind.
    pub fn typed(kind: Kind, data: &[u64], message: MessageType, flag: bool) -> Option<Body<'_>> {
        (kind.len() == data.len()).then_some(Body {
            kind,
            data,
            flags: message as u64 | (u64::from(flag) << 2),
        })
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Fault {
    Epoch,
    Capacity,
    Unsupported,
    Write(io::ErrorKind),
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Record {
    Stored,
    Off,
    Failed(Fault),
}

const HEADER_WORDS: usize = 5;

pub struct Packed {
    state: Mutex<Window>,
}

struct Window {
    packet: Vec<u64>,
    active: u64,
    last: u64,
    rows: usize,
    max_rows: usize,
    max_words: usize,
    fault: Option<Fault>,
}

impl Window {
    fn fail(&mut self, reason: Fault) -> Fault {
        *self.fault.get_or_insert(reason)
    }
}

impl Packed {
    pub fn new(
        max_rows: usize,
        max_words: usize,
    ) -> Result<Self, std::collections::TryReserveError> {
        let mut packet = Vec::new();
        packet.try_reserve_exact(max_words)?;
        // Pay first-touch cost before the capture is opened. Reuse this
        // allocation at the next epoch after a successful close.
        packet.resize(max_words, 0);
        std::hint::black_box(packet.as_slice());
        packet.clear();
        Ok(Self {
            state: Mutex::new(Window {
                packet,
                active: 0,
                last: 0,
                rows: 0,
                max_rows,
                max_words,
                fault: None,
            }),
        })
    }

    pub fn open(&self, epoch: u64) -> Result<(), Fault> {
        let mut state = self.state.lock().unwrap();
        if let Some(reason) = state.fault {
            return Err(reason);
        }
        if epoch <= state.last || state.active != 0 {
            return Err(state.fail(Fault::Epoch));
        }
        state.active = epoch;
        state.last = epoch;
        Ok(())
    }

    pub fn reject_unsupported(&self) -> Record {
        let mut state = self.state.lock().unwrap();
        Record::Failed(state.fail(Fault::Unsupported))
    }

    pub fn record(
        &self,
        source: u64,
        prior: Option<u64>,
        ns: u128,
        context: u128,
        body: Body<'_>,
    ) -> Record {
        let mut state = self.state.lock().unwrap();
        if let Some(reason) = state.fault {
            return Record::Failed(reason);
        }
        let active = state.active;
        if source != active || prior.is_some_and(|epoch| epoch != active) {
            return Record::Failed(state.fail(Fault::Epoch));
        }
        if active == 0 {
            return Record::Off;
        }
        if state.rows == state.max_rows
            || HEADER_WORDS + body.data.len() > state.max_words - state.packet.len()
        {
            return Record::Failed(state.fail(Fault::Capacity));
        }
        let [ns_low, ns_high] = words(ns);
        let [context_low, context_high] = words(context);
        let header = body.kind as u64 | (body.flags << 8) | ((body.data.len() as u64) << 16);
        state
            .packet
            .extend_from_slice(&[header, ns_low, ns_high, context_low, context_high]);
        state.packet.extend_from_slice(body.data);
        state.rows += 1;
        Record::Stored
    }

    pub fn close(&self, epoch: u64, output: &mut dyn Write) -> Result<(usize, usize), Fault> {
        let mut state = self.state.lock().unwrap();
        if let Some(reason) = state.fault {
            return Err(reason);
        }
        if epoch == 0 || state.active != epoch {
            return Err(state.fail(Fault::Epoch));
        }
        state.active = 0;
        if let Err(error) = write_packets(&state.packet, output).and_then(|_| output.flush()) {
            return Err(state.fail(Fault::Write(error.kind())));
        }
        let stats = (state.rows, state.packet.len() * size_of::<u64>());
        state.packet.clear();
        state.rows = 0;
        Ok(stats)
    }
}

fn write_packets(mut packet: &[u64], output: &mut dyn Write) -> io::Result<()> {
    while let [header, ns_lo, ns_hi, context_lo, context_hi, fields @ ..] = packet {
        let ns = wide(*ns_lo, *ns_hi);
        let context = wide(*context_lo, *context_hi);
        let kind = KINDS[(header & 0xff) as usize].0;
        let name = kind.name();
        let (data, rest) = fields.split_at((header >> 16) as usize);
        let body = Body {
            kind,
            data,
            flags: (header >> 8) & 7,
        };
        body.with_args(|fields| writeln!(output, "{ns}\t{name}\t{context:032x}\t{fields}"))?;
        packet = rest;
    }
    assert!(packet.is_empty());
    Ok(())
}
