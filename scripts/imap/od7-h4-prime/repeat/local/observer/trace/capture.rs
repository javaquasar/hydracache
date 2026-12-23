//! Diagnostic overlay. Rows are local and do not alter the Raft wire format.
use std::{
    array, cell::Cell, collections::HashMap, future::{Future, poll_fn},
    sync::{Arc, LazyLock, Mutex, atomic::{AtomicU64, Ordering}},
    task::{Context, Poll, Wake, Waker},
};

use super::{MessageType, RaftMessage, RaftWireMessage, StateRole};

#[path = "od7_progress_controller.rs"]
mod controller;
pub use controller::start_controller;

const SHARDS: usize = 16;
const ROW_LIMIT: usize = 524_288;
static ACTIVE: AtomicU64 = AtomicU64::new(0);
static NEXT_ID: AtomicU64 = AtomicU64::new(1);
static RINGS: LazyLock<[Mutex<Ring>; SHARDS]> = LazyLock::new(|| array::from_fn(|_| Mutex::new(Ring::default())));
static BATCHES: Mutex<Option<HashMap<usize, Ticket>>> = Mutex::new(None);

thread_local! {
    static TID: u64 = controller::tid();
    static TASK: Cell<u64> = const { Cell::new(0) };
    static INGRESS: Cell<Option<Ticket>> = const { Cell::new(None) };
}

#[repr(u64)]
#[derive(Clone, Copy)]
pub enum Kind {
    OwnerBegin = 1, OwnerReturn = 2,
    ReadBegin = 3, Ready = 4, ReadyState = 5, LockTry = 6, LockHeld = 7,
    ReserveTry = 8, ReserveResult = 9, Enqueue = 10, DispatchMember = 11, Dequeue = 12,
    BatchSpawn = 13, PeerSpawn = 14, PeerMessage = 15, TaskFirstPoll = 16,
    Poll = 17, Pending = 18, Wake = 19, FutureReady = 20, Cancel = 21,
    HttpSubmit = 22, HttpPoll = 23, HttpReturn = 24, HttpEnvelope = 25,
    Step = 26, AckStep = 27, QuorumResponse = 28, QuorumReadState = 29,
    ProofPoll = 30, ProofRelease = 31, ProofReleaseResult = 32, ProofResume = 33,
    HttpPool = 34, ReadyEnd = 35, LockEnd = 36,
}

#[derive(Clone, Copy, Default)]
pub struct Meta {
    pub context: [u8; 16],
    pub from: u64,
    pub to: u64,
    pub term: u64,
    pub index: u64,
    pub message_type: u64,
}

impl Meta {
    pub fn from_raft(message: &RaftMessage) -> Option<Self> {
        let kind = message.get_msg_type();
        let data: &[u8] = match kind {
            MessageType::MsgReadIndex | MessageType::MsgReadIndexResp => {
                let [entry] = message.entries.as_slice() else { return None };
                entry.data.as_ref()
            }
            MessageType::MsgHeartbeat | MessageType::MsgHeartbeatResponse => message.context.as_ref(),
            _ => return None,
        };
        Some(Self { context: data.try_into().ok()?, from: message.from, to: message.to,
            term: message.term, index: message.index, message_type: kind as u64 })
    }
    pub fn from_wire(message: &RaftWireMessage) -> Option<Self> {
        if !active() { return None; }
        message.decode().ok().as_ref().and_then(Self::from_raft)
    }
}

#[derive(Clone, Copy)]
pub struct Ticket { epoch: u64, id: u64, meta: Meta }

impl Ticket {
    pub fn id(self) -> u64 { self.id }
    pub fn message_type(self) -> u64 { self.meta.message_type }
    pub fn new(meta: Meta) -> Option<Self> {
        let epoch = ACTIVE.load(Ordering::Acquire);
        if epoch == 0 { return None; }
        let id = NEXT_ID.fetch_add(1, Ordering::Relaxed);
        Some(Self { epoch, id, meta })
    }
    pub fn mark(self, kind: Kind, fields: [u64; 4]) {
        self.mark_meta(kind, self.meta, fields);
    }
    pub fn mark_meta(self, kind: Kind, meta: Meta, fields: [u64; 4]) {
        if ACTIVE.load(Ordering::Acquire) != self.epoch { return; }
        let stamp = controller::ns();
        let tid = TID.with(|tid| *tid);
        let mut ring = RINGS[tid as usize % SHARDS].lock().expect("progress recorder lock");
        if ACTIVE.load(Ordering::Acquire) != self.epoch { return; }
        ring.attempted += 1;
        if let Some(ns) = stamp {
            if tid != 0 && ring.rows.len() < ROW_LIMIT {
                ring.rows.push(Row { ns, kind, id: self.id, tid, meta, fields });
            }
        }
    }
}

pub fn active() -> bool { ACTIVE.load(Ordering::Relaxed) != 0 }
pub fn active_time() -> Option<u64> { if active() { controller::ns() } else { None } }
pub fn task_id() -> u64 { TASK.with(Cell::get) }
pub fn ingress() -> Option<Ticket> { INGRESS.with(Cell::get) }
pub fn within_ingress<T>(ticket: Option<Ticket>, f: impl FnOnce() -> T) -> T {
    let Some(ticket) = ticket else { return f() };
    struct Reset(Option<Ticket>);
    impl Drop for Reset { fn drop(&mut self) { INGRESS.with(|slot| slot.set(self.0)); } }
    let _reset = Reset(INGRESS.with(|slot| slot.replace(Some(ticket))));
    f()
}

pub fn context_ticket(context: [u8; 16]) -> Option<Ticket> {
    Ticket::new(Meta { context, ..Meta::default() })
}
pub fn message_ticket(message: &RaftWireMessage) -> Option<Ticket> {
    Ticket::new(Meta::from_wire(message)?)
}
pub fn message_record(message: &RaftMessage, kind: Kind, fields: [u64; 4]) {
    if active() {
        if let Some(ticket) = Meta::from_raft(message).and_then(Ticket::new) {
            ticket.mark(kind, fields);
        }
    }
}

pub fn queue_push(batch: &[RaftWireMessage], capacity: usize, available: usize, ingress: u64) {
    if let Some(ticket) = Ticket::new(Meta::default()) {
        for (index, message) in batch.iter().enumerate() {
            if let Some(meta) = Meta::from_wire(message) {
                ticket.mark_meta(Kind::DispatchMember, meta, [meta.message_type, index as u64, 1, ingress]);
            }
        }
        let mut batches = BATCHES.lock().expect("progress batch lock");
        if ACTIVE.load(Ordering::Acquire) == ticket.epoch {
            batches.get_or_insert_with(HashMap::new).insert(batch.as_ptr() as usize, ticket);
        }
        drop(batches);
        ticket.mark(Kind::Enqueue, [batch.len() as u64, capacity as u64, available as u64, ingress]);
    }
}

pub fn queue_pop(batch: &[RaftWireMessage], waiting: usize, in_service: usize) -> Option<Ticket> {
    let epoch = ACTIVE.load(Ordering::Acquire);
    if epoch == 0 { return None; }
    let entry = BATCHES.lock().expect("progress batch lock").as_mut()?.remove(&(batch.as_ptr() as usize))?;
    if epoch != entry.epoch { return None; }
    entry.mark(Kind::Dequeue, [batch.len() as u64, waiting as u64, in_service as u64, 0]);
    entry.mark(Kind::BatchSpawn, [batch.len() as u64, 0, 0, 0]);
    Some(entry)
}

struct Row { ns: u64, kind: Kind, id: u64, tid: u64, meta: Meta, fields: [u64; 4] }
#[derive(Default)]
struct Ring { attempted: u64, rows: Vec<Row> }

#[path = "od7_progress_poll.rs"]
mod polling;
pub use polling::{observe_http, observe_proof, observe_task};

pub struct AckStep {
    ticket: Ticket,
    term: u64,
    message_offset: usize,
    read_offset: usize,
}
impl AckStep {
    pub fn begin<S: raft::Storage>(message: &RaftMessage, raft: &raft::Raft<S>) -> Option<Self> {
        if !active() || message.get_msg_type() != MessageType::MsgHeartbeatResponse { return None; }
        let meta = Meta::from_raft(message)?;
        if raft.state != StateRole::Leader || meta.term != raft.term || meta.to != raft.id
            || raft.prs().get(meta.from).is_none() { return None; }
        let ticket = Ticket::new(meta)?;
        ticket.mark(Kind::AckStep, [meta.message_type, ingress().map_or(0, Ticket::id), 0, 0]);
        Some(Self { ticket, term: raft.term, message_offset: raft.msgs.len(), read_offset: raft.read_states.len() })
    }

    pub fn finished<S: raft::Storage>(self, raft: &raft::Raft<S>) {
        if raft.state != StateRole::Leader || raft.term != self.term { return; }
        for message in raft.msgs.get(self.message_offset..).into_iter().flatten() {
            if message.get_msg_type() == MessageType::MsgReadIndexResp {
                if let Some(meta) = Meta::from_raft(message) {
                    self.ticket.mark_meta(Kind::QuorumResponse, meta, [meta.message_type, 0, 0, 0]);
                }
            }
        }
        for state in raft.read_states.get(self.read_offset..).into_iter().flatten() {
            if let Ok(context) = state.request_ctx.as_slice().try_into() {
                let meta = Meta { context, from: raft.id, term: self.term, index: state.index, ..Meta::default() };
                self.ticket.mark_meta(Kind::QuorumReadState, meta, [0; 4]);
            }
        }
    }
}
