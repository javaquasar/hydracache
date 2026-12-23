#[cfg(target_os = "linux")]
pub(crate) mod linux;

/// TCP QUICKACK policy of the Rust gRPC mTLS adapter on Linux.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum GrpcQuickAckPolicy {
    /// Use tonic's standard mTLS connector without observing HTTP/2 reads or arming QUICKACK.
    Standard,
    /// Use the observed Linux connector and skip all QUICKACK calls.
    Disabled,
    /// Re-arm after decoding a Value envelope.
    Value,
    /// Re-arm after a plaintext read of complete WINDOW_UPDATE frames alone.
    WindowUpdate,
    /// Apply both independent triggers. This is the Linux default.
    #[default]
    ValueAndWindowUpdate,
}

/// Cumulative observations of a single QUICKACK trigger.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct GrpcQuickAckTriggerSnapshot {
    /// Socket option calls, including unsuccessful calls.
    pub attempts: u64,
    /// Socket option calls accepted by the OS.
    pub successes: u64,
    /// Socket option calls rejected by the OS (`quickack_failures_total`).
    pub failures: u64,
    /// Eligible triggers for which the transport had no usable socket binding.
    pub unbound: u64,
    /// Matching observations excluded by policy, generation, read shape or retirement.
    pub skipped: u64,
}

/// Option call counts by trigger. The standard mTLS transport reports all zeros.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct GrpcQuickAckMetricsSnapshot {
    /// Counts for decoded Value envelopes.
    pub value: GrpcQuickAckTriggerSnapshot,
    /// Counts for plaintext reads containing WINDOW_UPDATE bytes.
    pub window_update: GrpcQuickAckTriggerSnapshot,
}
