# OD-7 §156 H5 instrumentation

Use the frozen H4 source-06 archive with SHA-256 `21d5ccb684cfe6488588654a53ba7e7c80ca4954d69bc4b7825bc1866747c769`. Extract it into a disposable tree and apply the §156 fixture overlay before H5. The fixture overlay supplies the window clock receipts required by replay. A standalone H5 installation against source-06 also supports building and checking the hooks.

```text
python -B scripts/imap/od7-h56/h5/install.py --source COPIED_SOURCE --registry-src OFFLINE_REGISTRY_SRC
cargo check --offline --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process
cargo test --offline --locked -p hydracache-client-hc2 --features od7-stream-trace --lib od7_h5::frames::tests
```

Run Cargo from `COPIED_SOURCE`. The installer copies rustls 0.23.46, h2 0.4.19 and tonic 0.14.6 to `vendor/od7-h5/`, adds local Cargo patches and updates the pinned lock entries. A failed installation should be discarded and retried from a fresh extraction. Set `HYDRACACHE_OD7_H5_DIR` to the absolute existing diagnostic directory for instrumented processes. Omit the variable for the plain invocation. The original TCP connector, accepted listener stream and TLS policy are used. H5 observes both arms of an instrumented process throughout the connection lifetime. The native H4 mark gate continues to distinguish the arms.

Tonic associates rustls with the actual local and peer socket addresses before the initial connection write. Both endpoints must be loopback. The upstream h2 receive mark is taken after DATA is queued and before notification on the registered RPC path. A metadata projection identifies complete request messages independently of the application's next receive poll. It recognizes the frozen gRPC identity and Get/Value tags. Payload may be held transiently for fragmented gRPC framing. No payload, key, credential or TLS secret is emitted.

Each process creates `h5-<pid>.jsonl`. The start row records the Linux boot UUID, time namespace, clock name and `CLOCK_MONOTONIC` bracket. Rows can interleave by recording thread, so replay uses their timestamps. Each `socket` event supplies a process-local number, side and actual addresses. `io` gives a positive write or read, the before and after poll clock, and a half-open offset range from the first TCP data byte in that direction. Server read offsets include the ClientHello consumed before the tuple is attached. `frame` gives the H2 ordinal, type, flags, stream, length and the enclosing TLS ciphertext range. Frame ranges may overlap when records are shared. `message` identifies the generation, correlation and the first and last frame occupied by that gRPC envelope. An unsupported TLS or gRPC boundary is a `fault` and the affected parser stops attribution. A fixture `submit` connects `(block, id)` to the measured GET's generation and correlation. `stage` supplies client poll and decode, server ready, dispatch, dispatch completion and reply poll.

The measured phase asks each fixture PID to flush after resource collection and drain. It publishes `h5-<pid>.flush` with the block index and awaits `h5-<pid>.receipt`. The process appends a checkpoint with cumulative rows and dropped events before publishing the receipt. More than 262,144 pending rows in a process increment the loss count. A failed phase before its flush can leave events buffered when its process exits and makes that block ineligible for replay.

```text
python -B scripts/imap/od7-h56/h5/analyze.py --diag DATA/diag --evidence DATA/evidence --tcp DATA/tcp.tsv --tcp-meta DATA/tcp.json --out JOIN --gzip
python -B scripts/imap/od7-h56/h5/report.py --ledger JOIN/gets.jsonl.gz --out TAIL
python -B -m unittest discover -s scripts/imap/od7-h56/h5 -p 'test_*.py' -v
```

The TCP input has tab-separated columns `mono_lo_ns`, `mono_hi_ns`, `sport`, `dport`, `seq`, `ack`, `length`, `flags`. Ports are on IPv4 loopback, sequence and ACK use raw unsigned 32-bit wire values, and `-1` means absent. TCP metadata must attest zero loss and the same clock identity as the processes and fixture. The packet history must include SYN and SYN-ACK for each interpreted socket. Replay unwraps offsets relative to SYN+1 and accepts streams shorter than half the TCP sequence space. `gets.jsonl.gz` enumerates registered measured requests, including unresolved and unissued IDs, and retains boundary witnesses for each joined direction. `summary.json` records per-block counts, parser faults and input digests. A globally invalid capture produces `failure.json` and a failing exit status. Missing joins and partial or mixed frames remain explicit in the ledger.

The outstanding byte class describes the interval still unacknowledged immediately before the first positive socket write covering the target reply's TLS range. ACK uncertainty at that boundary, bytes shared by frames, unexpected frame types and incomplete boundaries limit attribution. The tail report keeps A and B separate, uses nearest rank with ties ordered by block and ID, and retains the actual and planned neighbors within the same block and generation. It reports the descriptive 877 µs, 888 µs and 7 ms cutoffs and interval bounds for the same IDs. Causal attribution, observer admission and a changed socket policy require separate controlled evidence.

TCP packets may appear out of sequence order. Replay retains pending ranges across gaps and records two clock brackets. `first_tx_covering_ns` is the first captured packet containing the final byte. `tx_prefix_completed_ns` is the bracket for contiguous coverage through that byte. A missing prefix blocks attribution even with a visible terminal packet. A complete prefix observed definitely after a covering ACK or a successful read yields an explicit causal inconsistency.

```text
python -B scripts/imap/od7-h56/h5/delivery.py --ledger JOIN/gets.jsonl.gz --receipt JOIN/summary.json --tcp DATA/tcp.tsv --out DELIVERY
```

The supplementary replay checks covering ACK, terminal packet and contiguous prefix witnesses against the captured TCP rows. For the strict same-packet observation, the target response's positive write has completed, the next request has been polled, and the first covering ACK for the previous frame carries the next request's terminal byte in that request's first covering packet. That ACK must precede the target response's terminal packet. The output retains the byte relationship to the successor, including full range, terminal byte, overlap or ambiguity, and the signed intervals between the poll, ACK, write, TX and read.

If the native fixture receipt verifies but the TCP capture fails validation, use the independent application-stage replay to preserve time-order observations that share the fixture's monotonic clock.

```text
python -B scripts/imap/od7-h56/h5/staged.py --diag DATA/diag --evidence DATA/evidence --outcome ATTEMPT/outcome.json --out STAGED
```

`staged.py` uses H4 fixture and H5 process receipts. It validates the physical slot, generation, correlation, checkpoint counts, clock identities and same-ID causal order. It reads no TCP capture or TCP clock bridge. The ledger records readiness relative to the preceding measured dispatch's completion and current dispatch, actual neighboring client polls, plan neighbors, and the post-reply-poll duration. The summary gives nearest-rank tails, latency-cut cohorts, and post shares for A and B. Ready-before-previous-done means the request was already queued at the h2 observation point while the previous dispatch remained active. Ready-after-previous-done leaves the time before the h2 mark unpartitioned. An invalid TCP replay still provides no frame or ACK attribution.
