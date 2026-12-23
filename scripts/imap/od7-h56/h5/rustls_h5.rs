//! Connection-local metadata observer for the isolated OD-7 fixture.
use std::net::SocketAddr;
use std::sync::OnceLock;

pub use crate::msgs::message::OutboundChunks;

/// A directional peer pair captured from the actual TCP stream.
pub type Socket = (SocketAddr, SocketAddr);

/// Called only on explicitly selected HC/2 fixture sockets.
pub trait Observer: Send + Sync {
    /// Bounds of one outgoing application TLS record before any socket flush.
    fn record(&mut self, data: &OutboundChunks<'_>, lo: u64, hi: u64, tls13: bool);
    /// Sample the common monotonic clock immediately before the socket poll.
    fn now(&self) -> u64;
    /// Log a positive read or write and its exact connection-relative byte interval.
    fn io(&mut self, write: bool, lo: u64, hi: u64, began: u64);
}

type Factory = fn(bool, Socket) -> Option<alloc::boxed::Box<dyn Observer>>;
static FACTORY: OnceLock<Factory> = OnceLock::new();

/// Install the fixture's connection-local observer factory.
pub fn install(factory: Factory) {
    assert!(FACTORY.set(factory).is_ok(), "duplicate OD-7 H5 observer");
}

pub(crate) fn make(client: bool, socket: Socket) -> Option<alloc::boxed::Box<dyn Observer>> {
    (FACTORY.get()?)(client, socket)
}
