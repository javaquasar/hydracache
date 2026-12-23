//! Typed records for the local OD-7 trace experiment.

use std::{io, io::Write, num::NonZeroU64};

use super::MessageType;

pub enum Payload {
    Empty,
    One(u64),
    Two(u64, u64),
    PairIndex(u64, NonZeroU64),
    Begin(bool, [u64; 4], usize),
    Owner(bool, [u64; 6]),
    Message(MessageType, u64, u64, MessageFields),
    Invocation(u64, u64, InvocationFields, bool),
    StreamError(&'static str, String),
}

#[derive(Clone, Copy)]
pub enum MessageFields {
    Started,
    Finished(bool, u128),
    Cancelled(u128),
    Step(bool, [u64; 5]),
}

#[derive(Clone, Copy)]
pub enum InvocationFields {
    Empty,
    Quorum(u64),
    ReadContext([u8; 16]),
}

impl Payload {
    fn write_to(self, out: &mut dyn Write) -> io::Result<()> {
        match self {
            Self::Empty => Ok(()),
            Self::One(a) => write!(out, "{a}"),
            Self::Two(a, b) => write!(out, "{a}\t{b}"),
            Self::PairIndex(a, b) => write!(out, "{a}\t{b}"),
            Self::Begin(f, [a, b, c, d], e) => write!(out, "{f}\t{a}\t{b}\t{c}\t{d}\t{e}"),
            Self::Owner(f, [a, b, c, d, e, g]) => write!(out, "{f}\t{a}\t{b}\t{c}\t{d}\t{e}\t{g}"),
            Self::Message(kind, source, target, fields) => {
                write!(out, "{kind:?}\t{source}\t{target}\t")?;
                match fields {
                    MessageFields::Started => Ok(()),
                    MessageFields::Finished(ok, ns) => write!(out, "{ok}\t{ns}"),
                    MessageFields::Cancelled(ns) => write!(out, "{ns}"),
                    MessageFields::Step(ok, [a, b, c, d, e]) => {
                        write!(out, "{ok}\t{a}\t{b}\t{c}\t{d}\t{e}")
                    }
                }
            }
            Self::Invocation(generation, correlation, fields, has_trailing_field) => {
                write!(out, "{generation}\t{correlation}")?;
                match fields {
                    InvocationFields::Empty if has_trailing_field => write!(out, "\t"),
                    InvocationFields::Empty => Ok(()),
                    InvocationFields::Quorum(ns) => write!(out, "\t{ns}"),
                    InvocationFields::ReadContext(context) => {
                        write!(out, "\t{:032x}", u128::from_be_bytes(context))
                    }
                }
            }
            Self::StreamError(code, message) => write!(out, "{code}\t{message:?}"),
        }
    }
}

pub(super) struct Row {
    pub ns: u128,
    pub kind: &'static str,
    pub context: u128,
    pub payload: Payload,
}

impl Row {
    pub(super) fn write_to(self, out: &mut dyn Write) -> io::Result<()> {
        write!(out, "{}\t{}\t{:032x}\t", self.ns, self.kind, self.context)?;
        self.payload.write_to(out)?;
        writeln!(out)
    }
}

pub(super) struct Rows {
    staged: Vec<Row>,
    limit: usize,
    error_bytes: usize,
}

const ERROR_BYTES_LIMIT: usize = 1 << 20;

#[derive(Debug, PartialEq, Eq)]
pub(super) enum Admission {
    Accept,
    Off,
    Stale,
}

pub(super) fn admission(source: u64, active: u64, prior: Option<u64>) -> Admission {
    if source != active || prior.is_some_and(|epoch| epoch != active) {
        Admission::Stale
    } else if active == 0 {
        Admission::Off
    } else {
        Admission::Accept
    }
}

impl Rows {
    pub(super) fn new(limit: usize) -> Self {
        Self {
            staged: Vec::with_capacity(limit),
            limit,
            error_bytes: 0,
        }
    }

    pub(super) fn push(&mut self, row: Row) -> bool {
        if self.staged.len() == self.limit {
            return false;
        }
        if let Payload::StreamError(_, ref detail) = row.payload {
            if detail.capacity() > ERROR_BYTES_LIMIT - self.error_bytes {
                return false;
            }
            self.error_bytes += detail.capacity();
        }
        self.staged.push(row);
        true
    }

    pub(super) fn drain(&mut self, out: &mut dyn Write) -> io::Result<()> {
        self.error_bytes = 0;
        for row in self.staged.drain(..) {
            row.write_to(out)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, Barrier, Mutex};

    #[test]
    fn typed_rows_match_original_tsv_with_two_writers() {
        let start = Arc::new(Barrier::new(2));
        let state = Mutex::new((Vec::<u8>::new(), Rows::new(256)));
        std::thread::scope(|scope| {
            for id in 1..=2u128 {
                let (state, start) = (&state, &start);
                scope.spawn(move || {
                    start.wait();
                    for i in 0..64u64 {
                        let ns = u128::from(i + 100);
                        let mut inner = state.lock().unwrap();
                        let fields = Payload::Invocation(42, i, InvocationFields::Empty, true);
                        writeln!(inner.0, "{ns}\thc2_dispatch\t{id:032x}\t42\t{i}\t").unwrap();
                        assert!(inner.1.push(Row { ns, kind: "hc2_dispatch", context: id, payload: fields }));
                    }
                });
            }
        });
        let (expected, mut rows) = state.into_inner().unwrap();
        let mut actual = Vec::new();
        rows.drain(&mut actual).unwrap();
        assert_eq!(actual, expected);
        rows.drain(&mut actual).unwrap();
        assert_eq!(actual, expected);
    }

    #[test]
    fn all_h4_field_shapes_match_original_spelling() {
        use InvocationFields as I;
        use MessageFields as M;
        let code = MessageType::MsgHeartbeat;
        let variants = [
            (Payload::Empty, "".into()),
            (Payload::One(47), "47".into()),
            (Payload::Two(2, 4), "2\t4".into()),
            (Payload::PairIndex(2, NonZeroU64::new(4).unwrap()), "2\t4".into()),
            (Payload::Begin(false, [1, 2, 3, 4], 5), "false\t1\t2\t3\t4\t5".into()),
            (Payload::Owner(true, [1, 2, 3, 4, 5, 6]), "true\t1\t2\t3\t4\t5\t6".into()),
            (Payload::Message(code, 1, 2, M::Started), format!("{code:?}\t1\t2\t")),
            (Payload::Message(code, 1, 2, M::Finished(false, u128::MAX)), format!("{code:?}\t1\t2\tfalse\t{}", u128::MAX)),
            (Payload::Message(code, 1, 2, M::Cancelled(50)), format!("{code:?}\t1\t2\t50")),
            (Payload::Message(code, 1, 2, M::Step(false, [1, 2, 3, 4, 5])), format!("{code:?}\t1\t2\tfalse\t1\t2\t3\t4\t5")),
            (Payload::Invocation(7, 9, I::Empty, false), "7\t9".into()),
            (Payload::Invocation(7, 9, I::Empty, true), "7\t9\t".into()),
            (Payload::Invocation(7, 9, I::Quorum(19), true), "7\t9\t19".into()),
            (Payload::Invocation(7, 9, I::ReadContext([13; 16]), true), format!("7\t9\t{:032x}", u128::from_be_bytes([13; 16]))),
            (Payload::StreamError("InvalidArgument", "a\tb\nc☃".into()), format!("InvalidArgument\t{:?}", "a\tb\nc☃")),
        ];
        for (fields, expected) in variants {
            let mut actual = Vec::new();
            fields.write_to(&mut actual).unwrap();
            assert_eq!(actual, expected.into_bytes());
        }
    }

    #[test]
    fn epoch_admission_refuses_late_producer_and_a_stale_operation() {
        assert_eq!(admission(3, 3, Some(3)), Admission::Accept);
        assert_eq!(admission(3, 3, None), Admission::Accept);
        assert_eq!(admission(0, 0, None), Admission::Off);
        assert_eq!(admission(3, 0, Some(3)), Admission::Stale);
        assert_eq!(admission(3, 5, None), Admission::Stale);
        assert_eq!(admission(5, 5, Some(3)), Admission::Stale);
        assert_eq!(admission(5, 5, Some(0)), Admission::Stale);
        assert_eq!(admission(0, 5, None), Admission::Stale);
    }

    #[test]
    fn error_bytes_are_bounded_and_reset_after_drain() {
        let mut rows = Rows::new(4);
        let row = || Row {
            ns: 1,
            kind: "stream_error",
            context: 0,
            payload: Payload::StreamError("Internal", "x".repeat(ERROR_BYTES_LIMIT)),
        };
        assert!(rows.push(row()));
        assert!(!rows.push(row()));
        rows.drain(&mut io::sink()).unwrap();
        assert!(rows.push(row()));
    }

    #[test]
    fn overflow_and_repeated_drain_cannot_duplicate_rows() {
        let mut rows = Rows::new(1);
        let row = || Row { ns: 1, kind: "cancel", context: 0, payload: Payload::Empty };
        assert!(rows.push(row()));
        assert!(!rows.push(row()));
        let mut out = Vec::new();
        rows.drain(&mut out).unwrap();
        rows.drain(&mut out).unwrap();
        assert_eq!(out.iter().filter(|&&b| b == b'\n').count(), 1);
        assert!(rows.push(row()));
        assert!(std::mem::size_of::<Row>() <= 128);
    }
}
