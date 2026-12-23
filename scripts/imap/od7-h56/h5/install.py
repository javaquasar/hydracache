"""Install the H5 hooks in a disposable, unpacked source-06 tree."""

import argparse
from pathlib import Path
import re
import shutil


HERE = Path(__file__).resolve().parent
CLIENT = "crates/hydracache-client-hc2"
SERVER = "crates/hydracache-server"
DEPS = {"rustls": "0.23.46", "h2": "0.4.19", "tonic": "0.14.6"}


def edit(path, old, new):
    text = path.read_text(encoding="utf-8")
    if text.count(old) != 1:
        raise ValueError(f"expected one anchor in {path}: {old!r}")
    path.write_text(text.replace(old, new), encoding="utf-8", newline="\n")


def rustls(src):
    shutil.copyfile(HERE / "rustls_h5.rs", src / "od7_h5.rs")
    edit(src / "lib.rs", "mod common_state;", "mod common_state;\n#[doc(hidden)]\n#[cfg(feature = \"std\")]\npub mod od7_h5;")
    common = src / "common_state.rs"
    edit(common, "    pub(crate) sendable_tls: ChunkVecBuffer,", """    pub(crate) sendable_tls: ChunkVecBuffer,
    #[cfg(feature = "std")]
    pub(crate) od7_h5: Option<Box<dyn crate::od7_h5::Observer>>,
    #[cfg(feature = "std")]
    pub(crate) od7_h5_tx: u64,
    #[cfg(feature = "std")]
    pub(crate) od7_h5_rx: u64,""")
    edit(common, "            sendable_tls: ChunkVecBuffer::new(Some(DEFAULT_BUFFER_LIMIT)),", """            sendable_tls: ChunkVecBuffer::new(Some(DEFAULT_BUFFER_LIMIT)),
            #[cfg(feature = "std")]
            od7_h5: None,
            #[cfg(feature = "std")]
            od7_h5_tx: 0,
            #[cfg(feature = "std")]
            od7_h5_rx: 0,""")
    edit(common, "    /// Like send_msg_encrypt,", """    #[cfg(feature = "std")]
    /// Attach the OD-7 fixture observer to the actual TCP endpoints before I/O.
    #[doc(hidden)]
    pub fn od7_h5_bind(&mut self, client: bool, socket: crate::od7_h5::Socket) {
        self.od7_h5 = crate::od7_h5::make(client, socket);
    }

    /// Like send_msg_encrypt,""")
    edit(common, "            sent += m.payload.len();\n            self.send_single_fragment(m);", """            sent += m.payload.len();
            #[cfg(feature = "std")]
            let od7 = (self.od7_h5.is_some() && self.alpn_protocol() == Some(b"h2"))
                .then(|| (m.payload.clone(), self.od7_h5_tx + self.sendable_tls.len() as u64,
                    self.protocol_version() == Some(ProtocolVersion::TLSv1_3)));
            self.send_single_fragment(m);
            #[cfg(feature = "std")]
            if let Some((observer, (plain, lo, tls13))) = self.od7_h5.as_mut().zip(od7) {
                let hi = self.od7_h5_tx + self.sendable_tls.len() as u64;
                observer.record(&plain, lo, hi, tls13);
            }""")
    conn = src / "conn.rs"
    edit(conn, "        let res = self\n            .deframer_buffer\n            .read(rd, self.core.hs_deframer.is_active());", """        let began = self.od7_h5.as_ref().map(|observer| observer.now());
        let res = self
            .deframer_buffer
            .read(rd, self.core.hs_deframer.is_active());
        if let Ok(n) = res {
            if n > 0 {
                // Acceptor reads the ClientHello before tonic supplies the TCP tuple.
                let lo = self.od7_h5_rx;
                let hi = lo + n as u64;
                self.od7_h5_rx = hi;
                if let Some((observer, began)) = self.od7_h5.as_mut().zip(began) {
                    observer.io(false, lo, hi, began);
                }
            }
        }""")
    edit(conn, "    pub fn write_tls(&mut self, wr: &mut dyn io::Write) -> Result<usize, io::Error> {\n        self.sendable_tls.write_to(wr)\n    }", """    pub fn write_tls(&mut self, wr: &mut dyn io::Write) -> Result<usize, io::Error> {
        let began = self.od7_h5.as_ref().map(|observer| observer.now());
        let result = self.sendable_tls.write_to(wr);
        if let (Ok(n), Some(began)) = (result.as_ref(), began) {
            if *n > 0 {
                let lo = self.od7_h5_tx;
                let hi = lo + *n as u64;
                self.od7_h5_tx = hi;
                self.od7_h5.as_mut().unwrap().io(true, lo, hi, began);
            }
        }
        result
    }""")


def h2(src):
    shutil.copyfile(HERE / "h2_h5.rs", src / "od7_h5.rs")
    with (src / "lib.rs").open("a", encoding="utf-8") as file:
        file.write("\n#[doc(hidden)]\npub mod od7_h5;\n")
    proto = src / "proto/streams"
    edit(proto / "stream.rs", "pub(super) struct Stream {", "pub(super) struct Stream {\n    pub od7_h5: Option<crate::od7_h5::Observer>,")
    edit(proto / "stream.rs", "        Stream {\n            id,", "        Stream {\n            od7_h5: None,\n            id,")
    recv = proto / "recv.rs"
    edit(recv, "        let stream_id = frame.stream_id();\n        let (pseudo, fields) = frame.into_parts();", """        let stream_id = frame.stream_id();
        let (pseudo, fields) = frame.into_parts();
        if counts.peer().is_server() {
            stream.od7_h5 = pseudo.path.as_ref()
                .and_then(|path| crate::od7_h5::for_path(path.as_str()));
        }""")
    edit(recv, "        let is_budgeted = !frame.is_end_stream();", """        let od7_data = stream.od7_h5.as_ref().map(|_| frame.payload().clone());
        let is_budgeted = !frame.is_end_stream();""")
    edit(recv, "        // Push the frame onto the recv buffer\n        stream.pending_recv.push_back(&mut self.buffer, event);", """        // Push the frame onto the recv buffer
        stream.pending_recv.push_back(&mut self.buffer, event);
        if let (Some(observe), Some(data)) = (&mut stream.od7_h5, od7_data) {
            observe(&data);
        }""")


def tonic(src):
    root = src / "transport"
    edit(root / "channel/endpoint.rs", "    /// Create a channel from this config.\n    pub async fn connect(&self) -> Result<Channel, Error> {", """    /// Connect the isolated OD-7 fixture using the original HTTP/TCP connector.
    #[doc(hidden)]
    #[cfg(feature = "_tls-any")]
    pub async fn od7_h5_connect(&self) -> Result<Channel, Error> {
        Channel::connect(self.http_connector().od7_h5(), self.clone()).await
    }

    /// Create a channel from this config.
    pub async fn connect(&self) -> Result<Channel, Error> {""")
    connector = root / "channel/service/connector.rs"
    edit(connector, "    inner: C,", "    inner: C,\n    #[cfg(feature = \"_tls-any\")]\n    od7_h5: bool,")
    edit(connector, "            inner,", "            inner,\n            #[cfg(feature = \"_tls-any\")]\n            od7_h5: false,")
    edit(connector, "impl<C> Connector<C> {", """impl<C> Connector<C> {
    #[cfg(feature = "_tls-any")]
    pub(crate) fn od7_h5(mut self) -> Self {
        self.od7_h5 = true;
        self
    }
""")
    edit(connector, "        let tls = self.tls.clone();", "        let tls = self.tls.clone();\n        #[cfg(feature = \"_tls-any\")]\n        let od7_h5 = self.od7_h5;")
    edit(connector, "                        let io = tls.connect(TokioIo::new(io)).await?;", """                        let socket = if od7_h5 {
                            let tcp = (&io as &dyn std::any::Any)
                                .downcast_ref::<TokioIo<tokio::net::TcpStream>>()
                                .ok_or_else(|| std::io::Error::other("H5 expected the default TCP connector"))?
                                .inner();
                            Some((tcp.local_addr()?, tcp.peer_addr()?))
                        } else { None };
                        let io = tls.connect(TokioIo::new(io), socket).await?;""")
    tls = root / "channel/service/tls.rs"
    edit(tls, "pub(crate) async fn connect<I>(&self, io: I)", "pub(crate) async fn connect<I>(&self, io: I, socket: Option<tokio_rustls::rustls::od7_h5::Socket>)")
    edit(tls, "RustlsConnector::from(self.config.clone()).connect(self.domain.as_ref().to_owned(), io);", """RustlsConnector::from(self.config.clone()).connect_with(self.domain.as_ref().to_owned(), io, |session| {
                if let Some(socket) = socket { session.od7_h5_bind(true, socket); }
            });""")
    tls = root / "server/service/tls.rs"
    edit(tls, "IO: AsyncRead + AsyncWrite + Unpin,", "IO: AsyncRead + AsyncWrite + Unpin + 'static,")
    edit(tls, "        let accept_fut = acceptor.accept(io);", """        let socket = (&io as &dyn std::any::Any).downcast_ref::<tokio::net::TcpStream>()
            .and_then(|tcp| tcp.local_addr().ok().zip(tcp.peer_addr().ok()));
        let accept_fut = acceptor.accept_with(io, |session| {
            if let Some(socket) = socket { session.od7_h5_bind(false, socket); }
        });""")


def workspace(source):
    client = source / CLIENT
    server = source / SERVER
    hooks = client / "src/od7_h5"
    hooks.mkdir()
    shutil.copyfile(HERE / "runtime.rs", hooks / "mod.rs")
    shutil.copyfile(HERE / "frames.rs", hooks / "frames.rs")
    edit(client / "Cargo.toml", "[dependencies]", """[dependencies]
h2.workspace = true
rustls = { version = "=0.23.46", default-features = false, features = ["std", "ring"] }
serde.workspace = true
serde_json.workspace = true""")
    cargo = client / "Cargo.toml"
    edit(cargo, "[build-dependencies]", "[target.'cfg(target_os = \"linux\")'.dependencies]\nlibc = \"=0.2.186\"\n\n[build-dependencies]")
    edit(cargo, "[dev-dependencies]\nhydracache-client-plane-spike = { path = \"../hydracache-client-plane-spike\" }\nserde_json.workspace = true",
         "[dev-dependencies]\nhydracache-client-plane-spike = { path = \"../hydracache-client-plane-spike\" }")
    edit(client / "src/lib.rs", "mod grpc;", "mod grpc;\n#[doc(hidden)]\npub mod od7_h5;")
    grpc = client / "src/grpc.rs"
    edit(grpc, "        let channel: Channel = endpoint\n            .connect()\n            .await", """        crate::od7_h5::install();
        let channel: Channel = if crate::od7_h5::enabled() {
            endpoint.od7_h5_connect().await
        } else {
            endpoint.connect().await
        }""")
    edit(grpc, "        #[cfg(feature = \"od7-stream-trace\")]\n        let request_stream", """        let request_stream = request_stream.inspect(|envelope: &crate::wire::ClientEnvelope| {
            crate::od7_h5::stage("client_poll", envelope.connection_generation, envelope.correlation_id);
        });
        #[cfg(feature = "od7-stream-trace")]
        let request_stream""")
    edit(grpc, "                    Ok(Some(envelope)) => {", """                    Ok(Some(envelope)) => {
                        crate::od7_h5::stage("client_decode", envelope.connection_generation, envelope.correlation_id);""")
    edit(client / "src/client.rs", "        let mut guard = PendingGuard::invocation(runtime, correlation);", """        let mut guard = PendingGuard::invocation(runtime, correlation);
        crate::od7_h5::submit(runtime.config.connection_generation, correlation);""")
    hc2 = server / "src/hc2.rs"
    edit(hc2, "    Server::builder()\n        .tls_config(tls.0)?", """    hydracache_client_hc2::od7_h5::listen(listener.local_addr()?);
    Server::builder()
        .tls_config(tls.0)?""")
    edit(hc2, "            ReceiverStream::new(receiver).map(|queued| {", """            ReceiverStream::new(receiver).map(|queued| {
                if let Ok(frame) = &queued.frame {
                    hydracache_client_hc2::od7_h5::stage("server_reply_poll", frame.connection_generation, frame.correlation_id);
                }""")
    edit(hc2, "                #[cfg(feature = \"od7-read-trace\")]\n                let dispatch = OD7_INVOCATION.scope(", """                let dispatch = async {
                    let generation = identity.connection_generation;
                    let correlation = envelope.correlation_id;
                    hydracache_client_hc2::od7_h5::stage("server_dispatch", generation, correlation);
                    let reply = dispatch.await;
                    hydracache_client_hc2::od7_h5::stage("server_dispatch_done", generation, correlation);
                    reply
                };
                #[cfg(feature = "od7-read-trace")]
                let dispatch = OD7_INVOCATION.scope(""")
    fixture(server / "tests/support/imap_od7_ax42.rs")


def fixture(path):
    text = path.read_text(encoding="utf-8")
    # The independent fixture overlay already adds Measure::index for the window receipt.
    if not re.search(r"struct Measure<'a> \{[^}]*\bindex: usize,", text):
        edit(path, "struct Measure<'a> {", "struct Measure<'a> {\n    index: usize,")
        edit(path, "        let Measure {\n            arm,", "        let Measure {\n            index,\n            arm,")
        for field in ("warmup_operations", "operations_per_block"):
            edit(path, f"Measure {{arm,count:cfg.{field}", f"Measure {{index,arm,count:cfg.{field}")
    edit(path, "                    if marked {\n                        od7_pair::within(row.id as usize, get.operation(row, start)).await\n                    } else {\n                        get.operation(row, start).await\n                    }", """                    let id = row.id;
                    let operation = async {
                        if marked {
                            od7_pair::within(id as usize, get.operation(row, start)).await
                        } else {
                            get.operation(row, start).await
                        }
                    };
                    if measured && hydracache_client_hc2::od7_h5::enabled() {
                        hydracache_client_hc2::od7_h5::within(index, id, operation).await
                    } else {
                        operation.await
                    }""")
    edit(path, "        let captures = marks.map(od7_pair::Guard::finish);", """        let captures = marks.map(od7_pair::Guard::finish);
        if measured && plan.is_some() {
            hydracache_client_hc2::od7_h5::flush_members(index, self.processes.iter().map(|process| process.pid)).await?;
        }""")


def lock_and_manifest(source):
    manifest = source / "Cargo.toml"
    patch = "[patch.crates-io]\n" + "".join(
        f'{crate} = {{ path = "vendor/od7-h5/{crate}-{version}" }}\n'
        for crate, version in DEPS.items()
    )
    edit(manifest, "[patch.crates-io]\n", patch)
    lock = source / "Cargo.lock"
    text = lock.read_text(encoding="utf-8")
    for crate, version in DEPS.items():
        pattern = rf'(\[\[package\]\]\nname = "{crate}"\nversion = "{re.escape(version)}"\n)source = "registry\+[^"\n]+"\nchecksum = "[a-f0-9]{{64}}"\n'
        text, changes = re.subn(pattern, r"\1", text)
        if changes != 1:
            raise ValueError(f"expected pinned registry dependency {crate} {version}")
    match = re.search(r'\[\[package\]\]\nname = "hydracache-client-hc2"\n[^\[]+?dependencies = \[\n([^\]]+)\]', text)
    if match is None:
        raise ValueError("missing frozen client package lock entry")
    lines = set(match[1].splitlines())
    lines.update(f' "{crate}",' for crate in ("h2", "rustls", "serde", "libc"))
    text = text[:match.start(1)] + "\n".join(sorted(lines)) + "\n" + text[match.end(1):]
    lock.write_text(text, encoding="utf-8", newline="\n")


def install(source, registry):
    if (source / ".git").exists() or source.is_relative_to(registry) or registry.is_relative_to(source):
        raise ValueError("pass a disposable source-06 extraction separate from Git and the registry")
    vendor = source / "vendor/od7-h5"
    copies = [(name, registry / f"{name}-{version}") for name, version in DEPS.items()]
    for _, dep in copies:
        if not (dep / "src/lib.rs").is_file():
            raise ValueError(f"missing pinned dependency at {dep}")
    vendor.mkdir()
    for name, dep in copies:
        copy = vendor / dep.name
        copy.mkdir()
        for item in ("Cargo.toml", "build.rs", "LICENSE", "LICENSE-APACHE", "LICENSE-MIT", "README.md"):
            if (dep / item).is_file():
                shutil.copyfile(dep / item, copy / item)
        shutil.copytree(dep / "src", copy / "src", ignore=shutil.ignore_patterns("*.pem", "*.key", "*.der"))
        globals()[name](copy / "src")
    workspace(source)
    lock_and_manifest(source)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--registry-src", type=Path, required=True)
    args = parser.parse_args()
    install(args.source.resolve(strict=True), args.registry_src.resolve(strict=True))
