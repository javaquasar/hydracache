use std::fs::File;

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use super::*;
use crate::wire::{InvocationResponse, MutationResult, ValueResult};

const WINDOW: [u8; 13] = [0, 0, 4, WINDOW_UPDATE, 0, 0, 0, 0, 0, 0, 0, 0, 1];
const GENERATIONS: (u32, u64) = (6, 12);

fn value_envelope() -> ServerEnvelope {
    ServerEnvelope {
        generation: GENERATIONS.0,
        connection_generation: GENERATIONS.1,
        message: Some(server_envelope::Message::Invocation(InvocationResponse {
            result: Some(invocation_response::Result::Value(ValueResult::default())),
            ..InvocationResponse::default()
        })),
        ..ServerEnvelope::default()
    }
}

async fn tcp_pair() -> (TcpStream, TcpStream) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let (client, server) = tokio::join!(
        TcpStream::connect(listener.local_addr().unwrap()),
        listener.accept(),
    );
    (client.unwrap(), server.unwrap().0)
}

#[test]
fn standalone_requires_complete_window_updates_and_never_treats_payload_as_frames() {
    let mut frames = FrameReads::default();
    let accepted = ReadObservation {
        standalone: true,
        skipped: 0,
    };
    let rejected = ReadObservation {
        standalone: false,
        skipped: 1,
    };
    let mut stream_window = WINDOW;
    stream_window[8] = 1;
    stream_window[9] = 0x80;
    assert_eq!(frames.observe(&WINDOW), accepted);
    assert_eq!(frames.observe(&[WINDOW, stream_window].concat()), accepted);

    let mut data = vec![0, 0, 13, 0, 0, 0, 0, 0, 1];
    data.extend(WINDOW);
    assert_eq!(frames.observe(&data), ReadObservation::default());
    assert_eq!(frames.observe(&[data, WINDOW.to_vec()].concat()), rejected);
    assert_eq!(frames.observe(&WINDOW[..9]), rejected);
    assert_eq!(frames.observe(&[&WINDOW[9..], &WINDOW].concat()), rejected);
    assert_eq!(frames.observe(&WINDOW), accepted);

    let mut bad_length = WINDOW.to_vec();
    bad_length[2] = 3;
    bad_length.pop();
    assert_eq!(frames.observe(&bad_length), rejected);
    let mut zero_increment = WINDOW;
    zero_increment[9] = 0x80;
    zero_increment[12] = 0;
    assert_eq!(frames.observe(&zero_increment), rejected);
    assert_eq!(frames.observe(&WINDOW), accepted);
}

#[test]
fn every_split_boundary_is_skipped_and_parser_recovers_without_double_counting() {
    for split in 1..WINDOW.len() {
        let mut frames = FrameReads::default();
        let first = frames.observe(&WINDOW[..split]);
        let second = frames.observe(&WINDOW[split..]);
        assert!(!first.standalone && !second.standalone, "split at {split}");
        assert_eq!(first.skipped + second.skipped, 2, "split at {split}");
        assert!(frames.observe(&WINDOW).standalone, "split at {split}");
    }
    let mut frames = FrameReads::default();
    let mut skipped = 0;
    for byte in WINDOW.chunks_exact(1) {
        let observation = frames.observe(byte);
        assert!(!observation.standalone);
        skipped += observation.skipped;
    }
    assert_eq!(skipped, WINDOW.len() as u64);
    let both = [&WINDOW[..], &WINDOW[..1]].concat();
    assert_eq!(frames.observe(&both).skipped, 1);
    assert_eq!(frames.observe(&WINDOW[1..]).skipped, 1);
    assert!(frames.observe(&WINDOW).standalone);
}

#[tokio::test]
async fn observing_io_preserves_bytes_and_counts_only_one_call_per_standalone_read() {
    let (tcp, _peer) = tcp_pair().await;
    let metrics = Arc::new(Metrics::default());
    let binding = Arc::new(SocketBinding::new(
        tcp.as_fd().try_clone_to_owned(),
        GrpcQuickAckPolicy::WindowUpdate,
        Arc::clone(&metrics),
    ));
    let (io, mut sender) = tokio::io::duplex(128);
    let mut observed = ObservedRead::new(io, Arc::clone(&binding));
    let frames = [WINDOW, WINDOW].concat();
    let mut buffer = [0u8; 64];
    sender.write_all(&frames).await.unwrap();
    let len = observed.read(&mut buffer).await.unwrap();
    assert_eq!(&buffer[..len], frames);
    assert_eq!(metrics.snapshot().window_update.attempts, 1);
    assert_eq!(metrics.snapshot().window_update.successes, 1);

    for chunk in WINDOW.chunks(7) {
        sender.write_all(chunk).await.unwrap();
        let len = observed.read(&mut buffer).await.unwrap();
        assert_eq!(&buffer[..len], chunk);
    }
    assert_eq!(metrics.snapshot().window_update.skipped, 2);
    assert_eq!(metrics.snapshot().window_update.attempts, 1);
    assert_eq!(
        metrics.snapshot().value,
        GrpcQuickAckTriggerSnapshot::default()
    );
    drop(observed);
    assert!(matches!(
        *binding.state.lock().unwrap(),
        SocketState::Retired
    ));
}

#[tokio::test]
async fn value_arms_before_inbound_capacity_and_ignores_other_results_and_generations() {
    let (tcp, _peer) = tcp_pair().await;
    let metrics = Arc::new(Metrics::default());
    let binding = SocketBinding::new(
        tcp.as_fd().try_clone_to_owned(),
        GrpcQuickAckPolicy::Value,
        Arc::clone(&metrics),
    );
    let (tx, mut rx) = mpsc::channel(1);
    let value = value_envelope();
    let mut mutation = value.clone();
    mutation.message = Some(server_envelope::Message::Invocation(InvocationResponse {
        result: Some(invocation_response::Result::Mutation(
            MutationResult::default(),
        )),
        ..InvocationResponse::default()
    }));
    assert!(
        binding
            .forward_envelope(&tx, mutation.clone(), GENERATIONS)
            .await
    );
    assert_eq!(
        metrics.snapshot().value,
        GrpcQuickAckTriggerSnapshot::default()
    );
    let pending = binding.forward_envelope(&tx, value.clone(), GENERATIONS);
    tokio::pin!(pending);
    assert!(futures_util::poll!(&mut pending).is_pending());
    assert_eq!(metrics.snapshot().value.attempts, 1);
    assert_eq!(metrics.snapshot().value.successes, 1);
    assert_eq!(rx.recv().await.unwrap().unwrap(), mutation);
    assert!(pending.await);
    assert_eq!(rx.recv().await.unwrap().unwrap(), value);

    let mut stale = value.clone();
    stale.connection_generation -= 1;
    for envelope in [value.clone(), stale, value] {
        assert!(
            binding
                .forward_envelope(&tx, envelope.clone(), GENERATIONS)
                .await
        );
        assert_eq!(rx.recv().await.unwrap().unwrap(), envelope);
    }
    let mut parser = FrameReads::default();
    binding.observe_read(parser.observe(&WINDOW));
    assert_eq!(metrics.snapshot().value.attempts, 3);
    assert_eq!(metrics.snapshot().value.successes, 3);
    assert_eq!(metrics.snapshot().value.skipped, 1);
    assert_eq!(metrics.snapshot().window_update.skipped, 1);
    assert_eq!(metrics.snapshot().window_update.attempts, 0);
}

#[tokio::test]
async fn retired_reader_cannot_rearm_or_keep_old_tcp_open() {
    let (first, mut old_peer) = tcp_pair().await;
    let (second, _second_peer) = tcp_pair().await;
    let metrics = Arc::new(Metrics::default());
    let policy = GrpcQuickAckPolicy::ValueAndWindowUpdate;
    let old = Arc::new(SocketBinding::new(
        first.as_fd().try_clone_to_owned(),
        policy,
        Arc::clone(&metrics),
    ));
    let concurrent = SocketBinding::new(
        second.as_fd().try_clone_to_owned(),
        policy,
        Arc::clone(&metrics),
    );
    let old_owner = RetireBinding(Arc::clone(&old));

    let first_socket = SockRef::from(&first);
    let second_socket = SockRef::from(&second);
    first_socket.set_tcp_quickack(false).unwrap();
    second_socket.set_tcp_quickack(false).unwrap();
    old.observe_value(&value_envelope(), GENERATIONS);
    assert!(first_socket.tcp_quickack().unwrap());
    assert!(!second_socket.tcp_quickack().unwrap());
    concurrent.observe_value(&value_envelope(), GENERATIONS);
    assert!(second_socket.tcp_quickack().unwrap());
    second_socket.set_tcp_quickack(false).unwrap();

    drop(first);
    drop(old_owner);
    let mut probe = [0];
    let read = tokio::time::timeout(Duration::from_secs(2), old_peer.read(&mut probe)).await;
    assert_eq!(read.unwrap().unwrap(), 0);

    let (replacement_stream, _replacement_peer) = tcp_pair().await;
    let replacement = SocketBinding::new(
        replacement_stream.as_fd().try_clone_to_owned(),
        policy,
        Arc::clone(&metrics),
    );
    let replacement_socket = SockRef::from(&replacement_stream);
    replacement_socket.set_tcp_quickack(false).unwrap();
    old.observe_value(&value_envelope(), GENERATIONS);
    assert!(!second_socket.tcp_quickack().unwrap());
    assert!(!replacement_socket.tcp_quickack().unwrap());
    let mut parser = FrameReads::default();
    replacement.observe_read(parser.observe(&WINDOW));
    assert!(!second_socket.tcp_quickack().unwrap());
    assert!(replacement_socket.tcp_quickack().unwrap());
    let snapshot = metrics.snapshot();
    assert_eq!(snapshot.value.successes, 2);
    assert_eq!(snapshot.value.skipped, 1);
    assert_eq!(snapshot.window_update.successes, 1);
}

#[tokio::test]
async fn option_error_and_missing_binding_are_counted_without_changing_delivery() {
    let metrics = Arc::new(Metrics::default());
    let policy = GrpcQuickAckPolicy::ValueAndWindowUpdate;
    let file = File::open("/dev/null").unwrap();
    let failed = SocketBinding::new(
        file.as_fd().try_clone_to_owned(),
        policy,
        Arc::clone(&metrics),
    );
    let missing = SocketBinding::new(
        Err(io::Error::other("test duplication failure")),
        policy,
        Arc::clone(&metrics),
    );
    let (tx, mut rx) = mpsc::channel(1);
    let value = value_envelope();
    for binding in [&failed, &missing] {
        assert!(
            binding
                .forward_envelope(&tx, value.clone(), GENERATIONS)
                .await
        );
        assert_eq!(rx.recv().await.unwrap().unwrap(), value);
        binding.observe_read(FrameReads::default().observe(&WINDOW));
    }
    for trigger in [metrics.snapshot().value, metrics.snapshot().window_update] {
        assert_eq!(trigger.attempts, 1);
        assert_eq!(trigger.successes, 0);
        assert_eq!(trigger.failures, 1);
        assert_eq!(trigger.unbound, 1);
        assert_eq!(trigger.skipped, 0);
    }
}

#[test]
fn warnings_are_limited_independently_for_each_operation() {
    let metrics = Metrics::default();
    let now = Instant::now();
    assert!(metrics.bind_warning.allow(now));
    assert!(metrics.value.warning.allow(now));
    assert!(metrics.window_update.warning.allow(now));
    assert!(!metrics.value.warning.allow(now));
    assert!(!metrics
        .value
        .warning
        .allow(now + WARNING_INTERVAL - Duration::from_secs(1)));
    assert!(metrics.value.warning.allow(now + WARNING_INTERVAL));
}

#[tokio::test]
async fn stale_reader_cannot_change_a_reused_descriptor_number() {
    use std::os::fd::AsRawFd;
    // Open/close in other libtest threads can race the kernel's lowest-free-fd
    // rule. Run only this test in a child so the reuse assertion is deterministic.
    const CHILD: &str = "HC2_QUICKACK_REUSE_CHILD";
    if std::env::var_os(CHILD).is_none() {
        let result = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                std::thread::current().name().unwrap(),
                "--nocapture",
            ])
            .env(CHILD, "1")
            .output()
            .unwrap();
        let log = String::from_utf8_lossy(&result.stderr);
        assert!(
            result.status.success() && log.contains("HC2_QUICKACK_FD_REUSED"),
            "{log}"
        );
        eprint!("{log}");
        return;
    }
    let (a, _peer_a) = tcp_pair().await;
    let (b, _peer_b) = tcp_pair().await;
    let old_fd = a.as_fd().try_clone_to_owned().unwrap();
    let number = old_fd.as_raw_fd();
    let metrics = Arc::new(Metrics::default());
    let old = SocketBinding::new(Ok(old_fd), GrpcQuickAckPolicy::Value, Arc::clone(&metrics));
    old.retire();
    let next = b.as_fd().try_clone_to_owned().unwrap();
    assert_eq!(next.as_raw_fd(), number);
    let current = SocketBinding::new(Ok(next), GrpcQuickAckPolicy::Value, Arc::clone(&metrics));
    let socket = SockRef::from(&b);
    socket.set_tcp_quickack(false).unwrap();
    old.observe_value(&value_envelope(), GENERATIONS);
    assert!(!socket.tcp_quickack().unwrap());
    assert_eq!(metrics.snapshot().value.skipped, 1);
    current.observe_value(&value_envelope(), GENERATIONS);
    assert!(socket.tcp_quickack().unwrap());
    assert_eq!(metrics.snapshot().value.successes, 1);
    eprintln!("HC2_QUICKACK_FD_REUSED old_retired=1 stale_skipped=1 current_succeeded=1");
}
