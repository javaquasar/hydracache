"""Anchored additions for the frozen buffer03 sources."""


def one(text, needle, replacement):
    if text.count(needle) != 1:
        raise ValueError(f"observer anchor count {text.count(needle)}: {needle[:100]}")
    return text.replace(needle, replacement)


def before(text, needle, addition):
    return one(text, needle, addition + needle)


def after(text, needle, addition):
    return one(text, needle, needle + addition)


def raft(text):
    text = after(text, "pub mod od7_read_trace;\n", """#[cfg(feature = "od7-read-trace")]
#[doc(hidden)]
pub mod od7_local_progress;
#[cfg(feature = "od7-read-trace")]
use od7_local_progress as progress;
""")
    text = before(text, "        validate_inbound_metadata_snapshot(self.cluster.name(), &message)?;\n", """        #[cfg(feature = "od7-read-trace")]
        let progress_ingress = progress::ingress();
""")
    text = before(text, "        #[cfg(feature = \"od7-read-trace\")]\n        let lock_started = read_message", """        #[cfg(feature = "od7-read-trace")]
        if let Some(ticket) = progress_ingress {
            ticket.mark(progress::Kind::LockTry, [ticket.message_type(), 0, 0, 0]);
        }
""")
    text = before(text, "        #[cfg(feature = \"od7-read-trace\")]\n        let lock_ns = od7_read_trace::elapsed_ns(lock_started);", """        #[cfg(feature = "od7-read-trace")]
        if let Some(ticket) = progress_ingress {
            ticket.mark(progress::Kind::LockHeld, [ticket.message_type(), 0, 0, 0]);
        }
""")

    text = before(text, "        #[cfg(feature = \"od7-read-trace\")]\n        if let Some(message) = read_message {\n            let ready_ns", """        #[cfg(feature = "od7-read-trace")]
        if let Some(ticket) = progress_ingress {
            ticket.mark(progress::Kind::LockEnd, [ticket.message_type(), u64::from(accepted), 0, 0]);
        }
""")
    text = after(text, "            let mut ready = self.raw_node.ready();\n", """            #[cfg(feature = "od7-read-trace")]
            if progress::active() {
                let term = self.raw_node.raft.term;
                let origin = progress::ingress().map_or(0, progress::Ticket::id);
                for (layer, messages) in [(1, ready.messages()), (2, ready.persisted_messages())] {
                    for message in messages {
                        if let Some(meta) = progress::Meta::from_raft(message) {
                            if let Some(ticket) = progress::Ticket::new(meta) {
                                ticket.mark(progress::Kind::Ready, [meta.message_type, layer, term, origin]);
                            }
                        }
                    }
                }
                for state in ready.read_states() {
                    if let Ok(context) = state.request_ctx.as_slice().try_into() {
                        if let Some(ticket) = progress::context_ticket(context) {
                            ticket.mark(progress::Kind::ReadyState, [state.index, self.raw_node.raft.id, term, origin]);
                        }
                    }
                }
            }
""")
    return before(text, "            outbound.extend(light_ready.take_messages());\n", """            #[cfg(feature = "od7-read-trace")]
            if progress::active() {
                let origin = progress::ingress().map_or(0, progress::Ticket::id);
                for message in light_ready.messages() {
                    if let Some(meta) = progress::Meta::from_raft(message) {
                        if let Some(ticket) = progress::Ticket::new(meta) {
                            ticket.mark(progress::Kind::Ready, [meta.message_type, 3, self.raw_node.raft.term, origin]);
                        }
                    }
                }
            }
""")


def read_index(text):
    text = after(text, "use super::od7_read_trace as trace;\n", """#[cfg(feature = "od7-read-trace")]
use super::od7_local_progress as progress;
""")
    method, remainder = text.split("impl<'a, S: RaftLogStore> RaftReadIndexRequest<'a, S> {", 1)
    method = before(method, "        #[cfg(feature = \"od7-read-trace\")]\n        let lock_started = trace::start();\n", """        #[cfg(feature = "od7-read-trace")]
        let progress_read = progress::context_ticket(context);
        #[cfg(feature = "od7-read-trace")]
        if let Some(ticket) = progress_read {
            ticket.mark(progress::Kind::LockTry, [0, 1, 0, 0]);
        }
""")
    method = before(method, "        #[cfg(feature = \"od7-read-trace\")]\n        let lock_ns = trace::elapsed_ns(lock_started);", """        #[cfg(feature = "od7-read-trace")]
        if let Some(ticket) = progress_read {
            ticket.mark(progress::Kind::LockHeld, [0, 1, 0, 0]);
        }
""")
    text = method + "impl<'a, S: RaftLogStore> RaftReadIndexRequest<'a, S> {" + remainder
    text = before(text, "        state.raw_node.read_index(context.to_vec());\n", """        #[cfg(feature = "od7-read-trace")]
        if let Some(ticket) = progress_read {
            ticket.mark(progress::Kind::ReadBegin, [state.raw_node.raft.id, authority.leader, authority.term, authority.epoch.value()]);
        }
""")
    text = after(text, "        let outbound = state.drain_ready().map_err(RaftReadIndexError::Runtime)?;\n", """        #[cfg(feature = "od7-read-trace")]
        if let Some(ticket) = progress_read {
            ticket.mark(progress::Kind::ReadyEnd, [outbound.len() as u64, 0, 0, 0]);
            ticket.mark(progress::Kind::LockEnd, [0, 1, 0, 0]);
        }
""")
    text = one(text, "        let index = (&mut self.completed).await;\n", """        #[cfg(feature = "od7-read-trace")]
        let progress_proof = progress::context_ticket(self.context);
        #[cfg(feature = "od7-read-trace")]
        let index = progress::observe_proof(progress_proof, &mut self.completed).await;
        #[cfg(not(feature = "od7-read-trace"))]
        let index = (&mut self.completed).await;
        #[cfg(feature = "od7-read-trace")]
        if let Some(ticket) = progress_proof {
            ticket.mark(progress::Kind::ProofResume, [u64::from(index.is_ok()), 0, 0, 0]);
        }
""")
    step = "            self.raw_node.step(message).map_err(to_cache_error)?;\n"
    if text.count(step) != 2:
        raise ValueError("observer requires both RawNode read step call sites")
    text = text.replace(step, """            #[cfg(feature = "od7-read-trace")]
            if let Some(ticket) = progress::ingress() {
                ticket.mark(progress::Kind::Step, [ticket.message_type(), 0, 0, 0]);
            }
""" + step)
    text = after(text, "            let ack = trace::h6::AckStep::begin(&message, &self.raw_node.raft);\n", """            #[cfg(feature = "od7-read-trace")]
            let progress_ack = progress::AckStep::begin(&message, &self.raw_node.raft);
""")
    text = after(text, "                ack.finished(&self.raw_node.raft);\n            }\n", """            #[cfg(feature = "od7-read-trace")]
            if let Some(ack) = progress_ack {
                ack.finished(&self.raw_node.raft);
            }
""")
    text = before(text, "                    let delivered = pending.completed.send(index);\n", """                    #[cfg(feature = "od7-read-trace")]
                    let progress_proof = progress::context_ticket(context);
                    #[cfg(feature = "od7-read-trace")]
                    if let Some(ticket) = progress_proof {
                        ticket.mark(progress::Kind::ProofRelease, [index.get(), applied, pending.authority.term, 0]);
                    }
""")
    return after(text, "                    let delivered = pending.completed.send(index);\n", """                    #[cfg(feature = "od7-read-trace")]
                    if let Some(ticket) = progress_proof {
                        ticket.mark(progress::Kind::ProofReleaseResult, [u64::from(delivered.is_ok()), 0, 0, 0]);
                    }
""")


def owner(text):
    text = before(text, "pub(crate) async fn request_read_index<'a, S: RaftLogStore>(\n", """#[cfg(feature = "od7-read-trace")]
use hydracache_cluster_raft::od7_local_progress as progress;

""")
    text = before(text, "    let result = timeout_at(deadline, async {\n        #[cfg(feature = \"od7-read-trace\")]\n        let request_started", """    #[cfg(feature = "od7-read-trace")]
    let mut progress_wait = None;
""")
    text = before(text, "        let (pending, outbound) = raft.begin_read_index().map_err(|_| unavailable())?;\n", """        #[cfg(feature = "od7-read-trace")]
        let progress_invoked = progress::active_time();
""")
    text = after(text, "            let pending_context = pending.trace_context();\n", """            if let Some(ticket) = progress::context_ticket(pending_context) {
                let (generation, correlation) = crate::hc2::od7_invocation_identity().unwrap_or((0, 0));
                ticket.mark(progress::Kind::OwnerBegin, [generation, correlation, progress_invoked.unwrap_or(0), 0]);
                progress_wait = Some(ticket);
            }
""")
    return before(text, "        if let Some(context) = context {\n            trace::h6::event(\"owner_wait_return\"", """        if let Some(ticket) = progress_wait {
            let code = match &result { Ok(Ok(_)) => 1, Ok(Err(_)) => 2, Err(_) => 3 };
            ticket.mark(progress::Kind::OwnerReturn, [code, 0, 0, 0]);
        }
""")
