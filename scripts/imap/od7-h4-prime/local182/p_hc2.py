"""Join HC/2 dispatch, enqueue and response poll with one prepared recorder ticket."""
from p_install import old
once = old.once

def hc2(source):
    source = old.hc2(source)
    source = once(source, '''    static OD7_INVOCATION: (u64, u64);
}''', '''    static OD7_INVOCATION: (u64, u64);
    static OD7_WORK: Option<TraceWork>;
}

#[cfg(feature = "od7-read-trace")]
type TraceWork = Arc<hydracache_cluster_raft::od7_read_trace::Work>;

#[cfg(feature = "od7-read-trace")]
pub(crate) fn od7_record_typed(
    kind: &'static str, context: Option<[u8; 16]>,
    payload: hydracache_cluster_raft::od7_read_trace::Payload,
) {
    use hydracache_cluster_raft::od7_read_trace as trace;
    let mut event = Some(payload);
    if OD7_WORK.try_with(|work| trace::record_in_work(work.as_deref(), kind, context, event.take().unwrap())).is_err() {
        trace::record_typed(kind, context, event.take().unwrap());
    }
}''')
    source = once(source, "use hydracache_cluster_raft::od7_read_trace::{buffer_enabled, record_typed, InvocationFields, Payload};",
                  "use hydracache_cluster_raft::od7_read_trace::{buffer_enabled, InvocationFields, Payload};")
    source = once(source, "record_typed(stage, None, Payload::Invocation(generation, correlation, fields, true));",
                  "od7_record_typed(stage, None, Payload::Invocation(generation, correlation, fields, true));")
    source = once(source, "fn od7_response_stage(frame: &Result<ServerEnvelope, Status>, stage: &'static str) {",
                  "fn od7_response_stage(frame: &Result<ServerEnvelope, Status>, stage: &'static str, work: Option<&TraceWork>) {")
    source = once(source, "trace::record_typed(stage, None, trace::Payload::Invocation(",
                  "trace::record_in_work(work.map(Arc::as_ref), stage, None, trace::Payload::Invocation(")
    source = once(source, "    _byte_permit: Option<OwnedSemaphorePermit>,\n}", """    _byte_permit: Option<OwnedSemaphorePermit>,
    #[cfg(feature = "od7-read-trace")]
    work: Option<TraceWork>,
}""")
    source = once(source, """    async fn send(&self, frame: Result<ServerEnvelope, Status>) -> Result<(), Status> {
        let byte_permit""", """    async fn send(&self, frame: Result<ServerEnvelope, Status>) -> Result<(), Status> {
        self.send_inner(frame, #[cfg(feature = "od7-read-trace")] None).await
    }

    async fn send_inner(
        &self, frame: Result<ServerEnvelope, Status>,
        #[cfg(feature = "od7-read-trace")] work: Option<TraceWork>,
    ) -> Result<(), Status> {
        let byte_permit""")
    source = once(source, '''        od7_response_stage(&frame, "hc2_reply_enqueued");
        slot.send(QueuedResponse { frame, _byte_permit: byte_permit });''', '''        od7_response_stage(&frame, "hc2_reply_enqueued", work.as_ref());
        slot.send(QueuedResponse { frame, _byte_permit: byte_permit,
            #[cfg(feature = "od7-read-trace")]
            work,
        });''')
    source = once(source, 'od7_response_stage(&queued.frame, "hc2_reply_grpc_poll");',
                  'od7_response_stage(&queued.frame, "hc2_reply_grpc_poll", queued.work.as_ref());')
    source = once(source, """                #[cfg(feature = "od7-read-trace")]
                let dispatch = OD7_INVOCATION.scope(""", """                #[cfg(feature = "od7-read-trace")]
                let work = hydracache_cluster_raft::od7_read_trace::begin_work().map(Arc::new);
                #[cfg(feature = "od7-read-trace")]
                let dispatch = OD7_INVOCATION.scope(""")
    source = once(source, """                let mut response = dispatch.await?;""",
                  '''                #[cfg(feature = "od7-read-trace")]
                let dispatch = OD7_WORK.scope(work.clone(), dispatch);
                let mut response = dispatch.await?;''')
    source = once(source, '''                    .send(Ok(server_envelope(
                        identity,
                        envelope.correlation_id,
                        server_envelope::Message::Invocation(response),
                    )))''',
                  '''                    .send_inner(Ok(server_envelope(
                        identity,
                        envelope.correlation_id,
                        server_envelope::Message::Invocation(response),
                    )), #[cfg(feature = "od7-read-trace")] work)''')
    return source

def owner(source):
    return old.owner(source).replace("trace::record_typed(", "crate::hc2::od7_record_typed(")
