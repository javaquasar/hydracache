# HydraCache HC/2 Rust client (preview)

This crate is the production-shaped, transport-neutral Rust SDK for the
generated HC/2 contract. It is a preview: the gRPC+mTLS adapter is independently
interoperable with the production daemon and the transport-neutral recovery owner provides bounded
reconnect, conservative subscription repair, duplicate suppression, and
fail-loud fenced-session loss. The real-process gate covers data, push,
fenced-session, mTLS identity, clean close, and bounded daemon drain.

The stable HC/1 request/reply SDK remains the separate `hydracache-client`
crate. No HC/1 endpoint, frame, identity, or fallback is accepted here.

## Linux acknowledgments

On Linux, `GrpcMtlsAdapter::new` defaults to
`GrpcQuickAckPolicy::ValueAndWindowUpdate`. It requests an immediate TCP
acknowledgment after each decoded invocation Value of the expected generation
and once for a decrypted read consisting entirely of one or more complete
HTTP/2 WINDOW_UPDATE frames. Mixed or fragmented reads do not trigger the
second rule. The connection still requires trusted mutual TLS and ALPN `h2`.
A successful option call does not guarantee when the kernel sends an ACK.

Use `with_quickack_policy` on the adapter before connecting.
`Standard` selects tonic's standard mTLS connector without a read observer
or socket duplication. `Disabled` keeps the observed Linux connector and skips
all QUICKACK calls. `Value` and `WindowUpdate` enable the individual triggers.
The Value trigger includes a GET miss represented by a decoded Value with
`found=false`. The client reports the selected connection's error if it fails.
`quickack_policy()` reports the effective mode. Other operating systems use
`Standard` and report zero counts.

`adapter.quickack_metrics()` returns separate `value` and `window_update`
counters shared across connections and clones with the same policy.
Changing the policy starts a separate set of metrics. Construct independent
adapters for independent measurements. After traffic drains,
compare `attempts` with `successes + failures`. Inspect `unbound` for a missing
socket binding and `skipped` for excluded observations. A failed socket
option increments the failure counter and emits a rate-limited warning.
It neither retries an invocation nor changes its result. The public protocol
and persistent formats are unchanged.
