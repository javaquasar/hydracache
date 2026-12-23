"""Anchor the local server and transport observations."""

from patches import after, before, one


def grid(text):
    text = before(text, "use std::collections::{BTreeMap, BTreeSet};\n", """#[cfg(feature = "od7-read-trace")]
use hydracache_cluster_raft::od7_local_progress as progress;
""")
    text = before(text, "        sends.spawn(async move {\n            let _snapshot_sender_task", """        #[cfg(feature = "od7-read-trace")]
        let progress_peer = if progress::active() {
            let count = peer_messages.len() as u64;
            let ticket = progress::Ticket::new(progress::Meta::default());
            if let Some(ticket) = ticket {
                for (ordinal, message) in peer_messages.iter().enumerate() {
                    if let Some(meta) = progress::Meta::from_wire(message) {
                        ticket.mark_meta(progress::Kind::PeerMessage, meta, [meta.message_type, ordinal as u64, 0, 0]);
                    }
                }
                ticket.mark(progress::Kind::PeerSpawn, [progress::task_id(), _peer, count, 0]);
            }
            ticket
        } else { None };
""")
    text = one(text, "        sends.spawn(async move {\n            let _snapshot_sender_task", "        let send = async move {\n            let _snapshot_sender_task")
    text = one(text, "            errors\n        });\n    }\n\n    let mut last_error", """            errors
        };
        #[cfg(feature = "od7-read-trace")]
        sends.spawn(progress::observe_task(progress_peer, send));
        #[cfg(not(feature = "od7-read-trace"))]
        sends.spawn(send);
    }

    let mut last_error""")
    text = one(text, "    let (sender, mut queued) = mpsc::channel(RAFT_READ_TRANSPORT_QUEUE_BATCHES);\n",
               "    let (sender, mut queued) = mpsc::channel::<Vec<RaftWireMessage>>(RAFT_READ_TRANSPORT_QUEUE_BATCHES);\n")
    text = after(text, "                    let Some(batch) = batch else { break };\n", """                    #[cfg(feature = "od7-read-trace")]
                    let progress_batch = if progress::active() {
                        progress::queue_pop(&batch, queued.len(), sends.len())
                    } else { None };
""")
    text = one(text, """                    sends.spawn(async move {
                        let _ = send_raft_messages_with_diagnostics(&sink, batch, Some(&diagnostics)).await;
                    });
""", """                    let send = async move {
                        let _ = send_raft_messages_with_diagnostics(&sink, batch, Some(&diagnostics)).await;
                    };
                    #[cfg(feature = "od7-read-trace")]
                    sends.spawn(progress::observe_task(progress_batch, send));
                    #[cfg(not(feature = "od7-read-trace"))]
                    sends.spawn(send);
""")
    text = after(text, "    async fn send_http(&self, message: RaftWireMessage, is_snapshot: bool) -> CacheResult<()> {\n", """        #[cfg(feature = "od7-read-trace")]
        let progress_http = progress::message_ticket(&message);
""")
    prefix, send_http = text.split("    async fn send_http(", 1)
    send_http, suffix = send_http.split("\n    async fn ", 1)
    send_http = one(send_http, "        let response = self\n            .client\n            .post(format!(\n", """        #[cfg(feature = "od7-read-trace")]
        if let Some(ticket) = progress_http {
            ticket.mark(progress::Kind::HttpSubmit, [ticket.message_type(), progress::task_id(), 0, 0]);
        }
        let request = self
            .client
            .post(format!(
""")
    send_http = one(send_http, """            .body(body)
            .send()
            .await;
        #[cfg(feature = "od7-read-trace")]
        if let Some(message) = &observed {
""", """            .body(body)
            .send();
        #[cfg(feature = "od7-read-trace")]
        let response = progress::observe_http(progress_http, request).await;
        #[cfg(not(feature = "od7-read-trace"))]
        let response = request.await;
        #[cfg(feature = "od7-read-trace")]
        if let Some(ticket) = progress_http {
            let status = response.as_ref().map_or(0, |response| u64::from(response.status().as_u16()));
            ticket.mark(progress::Kind::HttpReturn, [status, progress::task_id(), 0, 0]);
        }
        #[cfg(feature = "od7-read-trace")]
        if let Some(message) = &observed {
""")
    text = prefix + "    async fn send_http(" + send_http + "\n    async fn " + suffix
    text = after(text, "        let authority_observation = wire_message.authority_observation()?;\n", """        #[cfg(feature = "od7-read-trace")]
        let progress_ingress = progress::message_ticket(&wire_message);
        #[cfg(feature = "od7-read-trace")]
        if let Some(ticket) = progress_ingress {
            ticket.mark(progress::Kind::HttpEnvelope, [ticket.message_type(), 0, 0, 0]);
        }
""")
    return one(text, """        let outbound = self.raft.step_with_read_transport_delivery(
            wire_message,
            || {
                self.read_transport.try_reserve().map_err(|error| {
                    let reason = format!("Raft ReadIndex transport queue cannot admit a batch: {error}");
                    self.drive_diagnostics.record_send_failure(reason.clone());
                    CacheError::Backend(reason)
                })
            },
            |permit, batch| permit.send(batch),
        )?;
""", """        let delivery = || self.raft.step_with_read_transport_delivery(
            wire_message,
            || {
                #[cfg(feature = "od7-read-trace")]
                if let Some(ticket) = progress_ingress {
                    ticket.mark(progress::Kind::ReserveTry, [self.read_transport.max_capacity() as u64, self.read_transport.capacity() as u64, 0, 0]);
                }
                let reservation = self.read_transport.try_reserve();
                #[cfg(feature = "od7-read-trace")]
                if let Some(ticket) = progress_ingress {
                    ticket.mark(progress::Kind::ReserveResult, [u64::from(reservation.is_ok()), self.read_transport.capacity() as u64, 0, 0]);
                }
                reservation.map_err(|error| {
                    let reason = format!("Raft ReadIndex transport queue cannot admit a batch: {error}");
                    self.drive_diagnostics.record_send_failure(reason.clone());
                    CacheError::Backend(reason)
                })
            },
            |permit, batch| {
                #[cfg(feature = "od7-read-trace")]
                if progress::active() {
                    let ingress = progress_ingress.map_or(0, progress::Ticket::id);
                    progress::queue_push(&batch, self.read_transport.max_capacity(), self.read_transport.capacity(), ingress);
                }
                permit.send(batch)
            },
        );
        #[cfg(feature = "od7-read-trace")]
        let outbound = progress::within_ingress(progress_ingress, delivery)?;
        #[cfg(not(feature = "od7-read-trace"))]
        let outbound = delivery()?;
""")


def main(text):
    return before(text, "    let config = ServerConfig::from_env()?;\n", """    #[cfg(feature = "od7-read-trace")]
    hydracache_cluster_raft::od7_local_progress::start_controller()?;
""")


def child(text):
    return before(text, "        if let Some(root) = &self.ax42_read_trace {\n", """        if let Some(root) = std::env::var_os("HYDRACACHE_OD7_LOCAL_PROGRESS_ROOT") {
            command.env(
                "HYDRACACHE_OD7_LOCAL_PROGRESS_MEMBER",
                Path::new(&root).join(format!("member-{index}")),
            );
        }
""")
