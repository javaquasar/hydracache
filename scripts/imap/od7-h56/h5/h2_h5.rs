//! Independent receive-ready hook for the isolated OD-7 fixture.
use std::sync::OnceLock;

/// A receive observer on one HTTP/2 stream's queued DATA payloads.
pub type Observer = Box<dyn FnMut(&[u8]) + Send + Sync>;
type Factory = fn(&str) -> Option<Observer>;
static FACTORY: OnceLock<Factory> = OnceLock::new();

/// Install a path-filtered receive observer before the listener starts.
pub fn install(factory: Factory) {
    assert!(
        FACTORY.set(factory).is_ok(),
        "duplicate OD-7 H5 h2 observer"
    );
}

pub(crate) fn for_path(path: &str) -> Option<Observer> {
    (FACTORY.get()?)(path)
}
