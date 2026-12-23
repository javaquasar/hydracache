use prost::Message;
use rustls::od7_h5::OutboundChunks;

const PREFACE: &[u8] = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n";
const MAX_GRPC: usize = 8 * 1024 * 1024;

#[derive(Clone, Copy, Debug, serde::Serialize, PartialEq, Eq)]
pub(super) struct Identity {
    pub generation: u64,
    pub correlation: u64,
}

// Project identity and the tag for Get (request) or Value (reply).
// Prost skips other fields, including keys and values.
#[derive(Message)]
struct Metadata {
    #[prost(uint64, tag = "2")]
    generation: u64,
    #[prost(uint64, tag = "3")]
    correlation: u64,
    #[prost(message, optional, tag = "17")]
    invocation: Option<Invocation>,
}

#[derive(Message)]
struct Invocation {
    #[prost(message, optional, tag = "101")]
    target: Option<Empty>,
}

#[derive(Message)]
struct Empty {}

#[derive(Debug, serde::Serialize)]
pub(super) struct MessageRange {
    pub identity: Identity,
    pub first_frame: u64,
    pub last_frame: u64,
    pub target: bool,
}

#[derive(Default)]
pub(super) struct Grpc {
    header: [u8; 5],
    have: usize,
    first_frame: u64,
    remaining: usize,
    partial: Vec<u8>,
}

impl Grpc {
    pub(super) fn feed(
        &mut self,
        mut data: &[u8],
        frame: u64,
        mut message: impl FnMut(MessageRange),
    ) -> Result<(), &'static str> {
        while !data.is_empty() {
            if self.have < self.header.len() {
                if self.have == 0 {
                    self.first_frame = frame;
                }
                let n = (self.header.len() - self.have).min(data.len());
                self.header[self.have..self.have + n].copy_from_slice(&data[..n]);
                self.have += n;
                data = &data[n..];
                if self.have < self.header.len() {
                    break;
                }
                self.remaining = u32::from_be_bytes(self.header[1..].try_into().unwrap()) as usize;
                if self.header[0] != 0 || self.remaining > MAX_GRPC {
                    return Err("unsupported_grpc_framing");
                }
            }
            if data.len() < self.remaining {
                self.partial.extend_from_slice(data);
                self.remaining -= data.len();
                break;
            }
            let (last, rest) = data.split_at(self.remaining);
            let decoded = if self.partial.is_empty() {
                Metadata::decode(last)
            } else {
                self.partial.extend_from_slice(last);
                let decoded = Metadata::decode(self.partial.as_slice());
                self.partial.fill(0);
                self.partial.clear();
                decoded
            };
            let decoded = decoded.map_err(|_| "undecodable_grpc_message")?;
            message(MessageRange {
                identity: Identity {
                    generation: decoded.generation,
                    correlation: decoded.correlation,
                },
                first_frame: self.first_frame,
                last_frame: frame,
                target: decoded
                    .invocation
                    .is_some_and(|invocation| invocation.target.is_some()),
            });
            self.have = 0;
            self.remaining = 0;
            data = rest;
        }
        Ok(())
    }
}

impl Drop for Grpc {
    fn drop(&mut self) {
        self.partial.fill(0);
    }
}

#[derive(Debug, serde::Serialize)]
pub(super) struct Frame {
    pub frame: u64,
    pub lo: u64,
    pub hi: u64,
    pub ty: u8,
    pub flags: u8,
    pub stream: u32,
    pub length: usize,
}

#[derive(Debug)]
pub(super) enum Parsed {
    Frame(Frame),
    Message(MessageRange),
    Error(&'static str),
}

pub(super) struct Frames {
    preface: usize,
    frame: u64,
    header: [u8; 9],
    have: usize,
    lo: u64,
    remaining: usize,
    length: usize,
    grpc: Grpc,
    last_hi: u64,
    frame_failed: bool,
    grpc_failed: bool,
}

impl Frames {
    pub(super) fn new(client: bool) -> Self {
        Self {
            preface: if client { 0 } else { PREFACE.len() },
            frame: 1,
            header: [0; 9],
            have: 0,
            lo: 0,
            remaining: 0,
            length: 0,
            grpc: Grpc::default(),
            last_hi: 0,
            frame_failed: false,
            grpc_failed: false,
        }
    }

    fn stream(&self) -> u32 {
        u32::from_be_bytes(self.header[5..9].try_into().unwrap()) & 0x7fff_ffff
    }

    fn feed(
        &mut self,
        mut data: &[u8],
        lo: u64,
        hi: u64,
        emit: &mut impl FnMut(Parsed),
    ) -> Result<(), &'static str> {
        if self.preface < PREFACE.len() {
            let n = (PREFACE.len() - self.preface).min(data.len());
            if data[..n] != PREFACE[self.preface..self.preface + n] {
                return Err("invalid_h2_preface");
            }
            self.preface += n;
            data = &data[n..];
        }
        while !data.is_empty() {
            if self.have < self.header.len() {
                if self.have == 0 {
                    self.lo = lo;
                }
                let n = (self.header.len() - self.have).min(data.len());
                self.header[self.have..self.have + n].copy_from_slice(&data[..n]);
                self.have += n;
                data = &data[n..];
                if self.have < self.header.len() {
                    break;
                }
                self.length =
                    u32::from_be_bytes([0, self.header[0], self.header[1], self.header[2]])
                        as usize;
                self.remaining = self.length;
            }
            let n = self.remaining.min(data.len());
            let stream = self.stream();
            if self.header[3] == 0 && stream == 1 && !self.grpc_failed {
                let result = if self.header[4] & 8 == 0 {
                    self.grpc.feed(&data[..n], self.frame, |message| {
                        emit(Parsed::Message(message))
                    })
                } else {
                    Err("padded_h2_data")
                };
                if let Err(reason) = result {
                    self.grpc_failed = true;
                    self.grpc = Grpc::default();
                    emit(Parsed::Error(reason));
                }
            }
            self.remaining -= n;
            data = &data[n..];
            if self.remaining == 0 {
                emit(Parsed::Frame(Frame {
                    frame: self.frame,
                    lo: self.lo,
                    hi,
                    ty: self.header[3],
                    flags: self.header[4],
                    stream,
                    length: self.length,
                }));
                self.have = 0;
                self.frame += 1;
            }
        }
        Ok(())
    }

    pub(super) fn record(
        &mut self,
        data: &OutboundChunks<'_>,
        lo: u64,
        hi: u64,
        tls13: bool,
        mut emit: impl FnMut(Parsed),
    ) {
        if self.frame_failed {
            return;
        }
        if !tls13 || lo < self.last_hi || hi.checked_sub(lo) != Some(data.len() as u64 + 22) {
            self.frame_failed = true;
            self.grpc = Grpc::default();
            emit(Parsed::Error("unsupported_tls_record_boundary"));
            return;
        }
        self.last_hi = hi;
        let mut consume = |slice: &[u8]| {
            if !self.frame_failed {
                if let Err(reason) = self.feed(slice, lo, hi, &mut emit) {
                    self.frame_failed = true;
                    emit(Parsed::Error(reason));
                }
            }
        };
        match *data {
            OutboundChunks::Single(bytes) => consume(bytes),
            OutboundChunks::Multiple { chunks, start, end } => {
                let mut offset = 0;
                for chunk in chunks {
                    let a = start.saturating_sub(offset).min(chunk.len());
                    let b = end.saturating_sub(offset).min(chunk.len());
                    if a < b {
                        consume(&chunk[a..b]);
                    }
                    offset += chunk.len();
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn grpc() -> Vec<u8> {
        // generation=1, correlation=2, invocation with field 101 and empty body.
        let protobuf = [16, 1, 24, 2, 138, 1, 3, 170, 6, 0];
        let mut bytes = vec![0, 0, 0, 0, protobuf.len() as u8];
        bytes.extend(protobuf);
        bytes
    }

    fn h2(ty: u8, stream: u8, data: &[u8]) -> Vec<u8> {
        let mut frame = vec![0, 0, data.len() as u8, ty, 0, 0, 0, 0, stream];
        frame.extend(data);
        frame
    }

    fn record(parser: &mut Frames, output: &mut Vec<Parsed>, bytes: &[u8], lo: u64) -> u64 {
        let hi = lo + bytes.len() as u64 + 22;
        parser.record(&OutboundChunks::Single(bytes), lo, hi, true, |event| {
            output.push(event)
        });
        hi
    }

    #[test]
    fn split_preface_and_frame_header_preserve_co_resident_unknown_frame() {
        let mut parser = Frames::new(true);
        let mut output = Vec::new();
        let origin = 123;
        let lo = record(&mut parser, &mut output, &PREFACE[..10], origin);
        let mut second = PREFACE[10..].to_vec();
        let flow = h2(8, 0, &[0, 0, 0, 42]);
        second.extend(&flow[..4]);
        let third_lo = record(&mut parser, &mut output, &second, lo);
        let mut third = flow[4..].to_vec();
        third.extend(h2(27, 0, &[]));
        let hi = record(&mut parser, &mut output, &third, third_lo);
        assert!(
            matches!(&output[..], [Parsed::Frame(a), Parsed::Frame(b)] if
            (a.ty, a.lo, a.hi) == (8, lo, hi) && (b.ty, b.lo, b.hi) == (27, third_lo, hi))
        );
    }

    #[test]
    fn fragmented_grpc_joins_first_and_last_data_frame() {
        let mut parser = Frames::new(false);
        let mut output = Vec::new();
        let bytes = grpc();
        let hi = record(&mut parser, &mut output, &h2(0, 1, &bytes[..7]), 10);
        let hi = record(&mut parser, &mut output, &h2(8, 0, &[0, 0, 0, 1]), hi);
        record(&mut parser, &mut output, &h2(0, 1, &bytes[7..]), hi);
        let messages: Vec<_> = output
            .iter()
            .filter_map(|row| match row {
                Parsed::Message(message) => Some(message),
                _ => None,
            })
            .collect();
        assert_eq!(messages.len(), 1);
        let message = messages[0];
        assert_eq!(
            message.identity,
            Identity {
                generation: 1,
                correlation: 2
            }
        );
        assert_eq!(
            (message.first_frame, message.last_frame, message.target),
            (1, 3, true)
        );
    }

    #[test]
    fn zero_length_frame_and_multiple_chunks_finish_at_same_record() {
        let mut parser = Frames::new(false);
        let mut output = Vec::new();
        let bytes = h2(4, 0, &[]);
        let chunks: &[&[u8]] = &[&bytes[..4], &bytes[4..], &[]];
        let record = OutboundChunks::Multiple {
            chunks,
            start: 0,
            end: bytes.len(),
        };
        parser.record(&record, 20, 51, true, |event| output.push(event));
        assert!(
            matches!(&output[..], [Parsed::Frame(frame)] if frame.ty == 4 && frame.lo == 20 && frame.hi == 51)
        );
    }

    #[test]
    fn unsupported_tls_reports_a_fault_and_does_not_invent_frames() {
        let mut parser = Frames::new(false);
        let mut output = Vec::new();
        parser.record(&OutboundChunks::Single(&[0; 9]), 20, 51, false, |event| {
            output.push(event)
        });
        record(&mut parser, &mut output, &h2(0, 1, &grpc()), 51);
        assert!(matches!(
            &output[..],
            [Parsed::Error("unsupported_tls_record_boundary")]
        ));
    }
}
