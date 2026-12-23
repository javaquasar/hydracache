"""Prepare the H4′ metadata overlay in a disposable copy. No build or run."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OBSERVER = ROOT / "target/od7-pipeline-075/section-160/observer"
sys.path.insert(0, str(HERE.parent / "od7-h56/h5"))
import install as h5


class Overlay:
    def __init__(self, source):
        self.source = source
        self.files = {}

    def read(self, name):
        if name not in self.files:
            path = self.source / name
            if not path.resolve().is_relative_to(self.source):
                raise ValueError(f"source file leaves the copy: {name}")
            self.files[name] = path.read_text(encoding="utf-8")
        return self.files[name]

    def edit(self, name, old, new):
        data = self.read(name)
        if data.count(old) != 1:
            raise ValueError(f"expected exactly one H4′ anchor in {name}: {old!r}")
        self.files[name] = data.replace(old, new)


def workspace(overlay):
    edit = overlay.edit
    client, server = h5.CLIENT, h5.SERVER
    cargo = f"{client}/Cargo.toml"
    edit(cargo, "[dependencies]", """[dependencies]
h2.workspace = true
rustls = { version = "=0.23.46", default-features = false, features = ["std", "ring"] }
serde.workspace = true
serde_json.workspace = true""")
    edit(cargo, "[target.'cfg(target_os = \"linux\")'.dependencies]",
         "[target.'cfg(target_os = \"linux\")'.dependencies]\nlibc = \"=0.2.186\"")
    edit(cargo, "hydracache-client-plane-spike = { path = \"../hydracache-client-plane-spike\" }\nserde_json.workspace = true",
         "hydracache-client-plane-spike = { path = \"../hydracache-client-plane-spike\" }")
    edit(f"{client}/src/lib.rs", "mod grpc;", "mod grpc;\n#[doc(hidden)]\npub mod od7_h5;")
    edit(f"{client}/src/client.rs", "        let mut guard = PendingGuard::invocation(runtime, correlation);",
         """        let mut guard = PendingGuard::invocation(runtime, correlation);
        crate::od7_h5::submit(runtime.config.connection_generation, correlation);""")
    grpc = f"{client}/src/grpc.rs"
    edit(grpc, '        #[cfg(feature = "od7-stream-trace")]\n        let request_stream',
         """        let request_stream = request_stream.inspect(|envelope: &crate::wire::ClientEnvelope| {
            if matches!(envelope.message, Some(crate::wire::client_envelope::Message::Invocation(_))) {
                crate::od7_h5::stage("client_poll", envelope.connection_generation, envelope.correlation_id);
            }
        });
        #[cfg(feature = "od7-stream-trace")]
        let request_stream""")
    edit(grpc, "                    Ok(Some(envelope)) => {", """                    Ok(Some(envelope)) => {
                        if matches!(envelope.message, Some(crate::wire::server_envelope::Message::Invocation(_))) {
                            crate::od7_h5::stage("client_decode", envelope.connection_generation, envelope.correlation_id);
                        }""")
    quickack(overlay, f"{client}/src/grpc_quickack/linux.rs")
    hc2 = f"{server}/src/hc2.rs"
    edit(hc2, "    Server::builder()\n        .tls_config(tls.0)?",
         "    hydracache_client_hc2::od7_h5::listen(listener.local_addr()?);\n    Server::builder()\n        .tls_config(tls.0)?")
    edit(hc2, "            ReceiverStream::new(receiver).map(|queued| {",
         """            ReceiverStream::new(receiver).map(|queued| {
                if let Ok(frame) = &queued.frame {
                    if matches!(frame.message, Some(server_envelope::Message::Invocation(_))) {
                        hydracache_client_hc2::od7_h5::stage("server_reply_poll", frame.connection_generation, frame.correlation_id);
                    }
                }""")
    edit(hc2, '                #[cfg(feature = "od7-read-trace")]\n                let dispatch = OD7_INVOCATION.scope(',
         """                let dispatch = async {
                    let generation = identity.connection_generation;
                    let correlation = envelope.correlation_id;
                    hydracache_client_hc2::od7_h5::stage("server_dispatch", generation, correlation);
                    let reply = dispatch.await;
                    hydracache_client_hc2::od7_h5::stage("server_dispatch_done", generation, correlation);
                    reply
                };
                #[cfg(feature = "od7-read-trace")]
                let dispatch = OD7_INVOCATION.scope(""")
    fixture(overlay, f"{server}/tests/support/imap_od7_ax42.rs")


def quickack(overlay, path):
    edit = overlay.edit
    edit(path, "                    SockRef::from(socket).set_tcp_quickack(true)",
         """                    crate::od7_h5::option_call(operation, || SockRef::from(socket).set_tcp_quickack(true))""")
    edit(path, "    let tls = tokio::time::timeout(timeout, tls.connect(server_name, tcp))",
         """    crate::od7_h5::install();
    let peer = if crate::od7_h5::enabled() {
        Some((tcp.local_addr().map_err(|_| transport_error("H4′ local socket metadata unavailable"))?,
              tcp.peer_addr().map_err(|_| transport_error("H4′ peer socket metadata unavailable"))?))
    } else {
        None
    };
    let handshake = tls.connect_with(server_name, tcp, |connection| {
        if let Some(peer) = peer {
            connection.od7_h5_bind(true, peer);
        }
    });
    let tls = tokio::time::timeout(timeout, handshake)""")
    edit(path, "    let mut authenticated = Some(TokioIo::new(ObservedRead::new(tls, Arc::clone(&binding.0))));",
         """    let mut observed = ObservedRead::new(tls, Arc::clone(&binding.0));
    observed.observer = peer.map(crate::od7_h5::Reader::new);
    let mut authenticated = Some(TokioIo::new(observed));""")
    edit(path, "    frames: FrameReads,",
         "    frames: FrameReads,\n    observer: Option<crate::od7_h5::Reader>,")
    edit(path, "            frames: FrameReads::default(),",
         "            frames: FrameReads::default(),\n            observer: None,")
    edit(path, """        let start = buf.filled().len();
        let result = Pin::new(&mut self.io).poll_read(cx, buf);
        if matches!(result, Poll::Ready(Ok(()))) && buf.filled().len() > start {
            let observation = self.frames.observe(&buf.filled()[start..]);
            self.binding.0.observe_read(observation);
        }""", """        let this = self.as_mut().get_mut();
        let reader = this.observer.as_ref().map(crate::od7_h5::Reader::lock);
        let start = buf.filled().len();
        let result = Pin::new(&mut this.io).poll_read(cx, buf);
        if matches!(result, Poll::Ready(Ok(()))) && buf.filled().len() > start {
            let data = &buf.filled()[start..];
            let observation = this.frames.observe(data);
            let binding = &this.binding;
            if let Some(reader) = reader {
                reader.record(data.len(), observation.standalone, observation.skipped,
                    || binding.0.observe_read(observation));
            } else {
                binding.0.observe_read(observation);
            }
        }""")


def fixture(overlay, path):
    edit = overlay.edit
    edit(path, "    space(&cfg.private_root, 64 * MIB).expect(\"persistent space reserve\");",
         """    if let Some(observer) = std::env::var_os("HYDRACACHE_OD7_H4_PRIME_OBSERVER_DIR") {
        let path = PathBuf::from(observer);
        assert!(path.is_absolute(), "H4′ observer directory must be absolute");
        assert_eq!(path.canonicalize().expect("H4′ observer directory"),
                   diagnostic.as_ref().expect("H4′ observer requires the fixture clock receipts").root,
                   "H4′ observer and fixture clock receipts must share a directory");
        assert!(matches!(cfg.quickack_variant, Some(Variant::B | Variant::C | Variant::D | Variant::E)),
                "H4′ observer requires an explicitly registered B–E policy");
        assert!(matches!(cfg.stage, Stage::Calibration | Stage::Observation)
                && cfg.kind == Kind::OwnerGet && cfg.network.isolated()
                && cfg.arm_a.generator == cfg.arm_b.generator
                && matches!(cfg.arm_a.generator, Generator::C1 | Generator::Linux)
                && !cfg.arm_a.marked && cfg.arm_b.marked
                && (cfg.stage != Stage::Calibration || cfg.order == "ABBA"),
                "H4′ observer requires the registered isolated owner GET calibration or observation plan");
    }
    space(&cfg.private_root, 64 * MIB).expect("persistent space reserve");""")
    edit(path, "        let marked = arm.observe_stages(measured);", """        let marked = arm.observe_stages(measured);
        if marked && plan.is_some() {
            hydracache_client_hc2::od7_h5::begin_members(index, self.processes.iter().map(|p| p.pid)).await?;
        }""")
    edit(path, "                        od7_pair::within(row.id as usize, get.operation(row, start)).await",
         """                        let id = row.id;
                        hydracache_client_hc2::od7_h5::within(index, id,
                            od7_pair::within(id as usize, get.operation(row, start))).await""")
    edit(path, "        let poll_issue = fixed_probe.as_ref().filter(|_| marked).and_then(|probe| {",
         """        if measured && plan.is_some() {
            hydracache_client_hc2::od7_h5::flush_members(index, self.processes.iter().map(|p| p.pid)).await?;
        }
        let poll_issue = fixed_probe.as_ref().filter(|_| marked).and_then(|probe| {""")


def dependency_paths(registry):
    deps = {name: registry / f"{name}-{version}" for name, version in h5.DEPS.items()}
    for path in deps.values():
        if not (path / "src/lib.rs").is_file() or not (path / "Cargo.toml").is_file():
            raise ValueError(f"missing pinned offline registry source: {path.name}")
    return deps


def server_tls(overlay):
    path = "src/transport/server/service/tls.rs"
    overlay.edit(path, "IO: AsyncRead + AsyncWrite + Unpin,", "IO: AsyncRead + AsyncWrite + Unpin + 'static,")
    overlay.edit(path, "        let accept_fut = acceptor.accept(io);",
                 """        let socket = (&io as &dyn std::any::Any).downcast_ref::<tokio::net::TcpStream>()
            .and_then(|tcp| tcp.local_addr().ok().zip(tcp.peer_addr().ok()));
        let accept_fut = acceptor.accept_with(io, |session| {
            if let Some(socket) = socket { session.od7_h5_bind(false, socket); }
        });""")


def runtime(overlay):
    """Use the §156 runtime and extend its schema without changing §156 files."""
    for filename in ("runtime.rs", "frames.rs"):
        overlay.files[filename] = (Path(h5.HERE) / filename).read_text(encoding="utf-8")
    edit = overlay.edit
    edit("frames.rs", "    pub length: usize,", """    pub length: usize,
    pub plain_hi: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub window_increment_nonzero: Option<bool>,""")
    edit("frames.rs", "    last_hi: u64,", "    last_hi: u64,\n    plain_hi: u64,\n    window_nonzero: bool,")
    edit("frames.rs", "            last_hi: 0,", "            last_hi: 0,\n            plain_hi: 0,\n            window_nonzero: false,")
    edit("frames.rs", "                self.have += n;\n                data = &data[n..];\n                if self.have < self.header.len() {\n                    break;\n                }\n                self.length",
         "                self.have += n;\n                self.plain_hi += n as u64;\n                data = &data[n..];\n                if self.have < self.header.len() {\n                    break;\n                }\n                self.length")
    edit("frames.rs", "                self.remaining = self.length;",
         "                self.remaining = self.length;\n                self.window_nonzero = false;")
    edit("frames.rs", "            self.remaining -= n;\n            data = &data[n..];", """            if self.header[3] == 8 && self.length == 4 {
                let offset = self.length - self.remaining;
                for (i, &byte) in data[..n].iter().enumerate() {
                    self.window_nonzero |= (if offset + i == 0 { byte & 0x7f } else { byte }) != 0;
                }
            }
            self.remaining -= n;
            self.plain_hi += n as u64;
            data = &data[n..];""")
    edit("frames.rs", "                    length: self.length,", """                    length: self.length,
                    plain_hi: self.plain_hi,
                    window_increment_nonzero: (self.header[3] == 8 && self.length == 4).then_some(self.window_nonzero),""")
    edit("runtime.rs", "mod frames;", """mod frames;
mod h4_prime;
pub use h4_prime::begin_members;
pub(crate) use h4_prime::{option_call, Reader};""")
    edit("runtime.rs", 'std::env::var_os("HYDRACACHE_OD7_H5_DIR")?', 'std::env::var_os("HYDRACACHE_OD7_H4_PRIME_OBSERVER_DIR")?')
    edit("runtime.rs", "    Socket {\n        socket: u64,", """    WindowRead {
        #[serde(flatten)]
        row: h4_prime::WindowRead,
    },
    WindowBoundary {
        #[serde(flatten)]
        row: h4_prime::WindowBoundary,
    },
    Socket {
        socket: u64,""")
    edit("runtime.rs", "    if enabled() {\n        emit(\n            now(),\n            Event::Stage", "    if h4_prime::block().is_some() {\n        emit(\n            now(),\n            Event::Stage")
    edit("runtime.rs", '                if message.target {', '                if message.target && h4_prime::block().is_some() {')
    edit("runtime.rs", '                let block: usize = epoch.parse().expect("H5 flush block index");',
         """                if let Some(block) = epoch.strip_prefix("begin:") {
                    h4_prime::begin(block.parse().expect("H4′ marked block index"));
                    publish(&receipt, &epoch).expect("publish H4′ marked block receipt");
                    previous = epoch;
                    continue;
                }
                let block: usize = epoch.parse().expect("H5 flush block index");
                h4_prime::end(block);""")
    edit("runtime.rs", "    let Some(capture) = capture() else {\n        return Ok(());\n    };\n    let epoch = block.to_string();",
         """    command(block.to_string(), pids).await
}

async fn command(epoch: String, pids: impl IntoIterator<Item = u32>) -> Result<(), String> {
    let Some(capture) = capture() else {
        return Ok(());
    };""")
    edit("runtime.rs", "H5 flush request for PID", "H4′ observer request for PID")
    edit("runtime.rs", '"H5 block {block} flush receipts missing: {receipts:?}"',
         '"H4′ observer phase {epoch} receipts missing: {receipts:?}"')


def prepare(source, registry, check_only):
    if source.is_relative_to(registry) or registry.is_relative_to(source):
        raise ValueError("the offline registry must be separate from the source copy")
    deps = dependency_paths(registry)
    if not check_only and ((source / ".git").exists() or source == OBSERVER or not source.is_relative_to(OBSERVER)):
        raise ValueError(f"apply requires a disposable copy beneath {OBSERVER}")
    overlay, vendor_tonic, hooks = Overlay(source), Overlay(deps["tonic"]), Overlay(HERE)
    workspace(overlay)
    server_tls(vendor_tonic)
    runtime(hooks)
    vendor = source / "vendor/od7-h4-prime"
    if vendor.exists() or (source / h5.CLIENT / "src/od7_h5").exists():
        raise ValueError("the source must be fresh")
    if check_only:
        return {"source_anchors": sorted(overlay.files), "dependency_versions": h5.DEPS}
    if vendor.resolve() != vendor:
        raise ValueError("vendor directory leaves the disposable source path")
    changes = {name: data for name, data in overlay.files.items()}
    for name in ("runtime.rs", "frames.rs"):
        filename = "mod.rs" if name == "runtime.rs" else name
        changes[f"{h5.CLIENT}/src/od7_h5/{filename}"] = hooks.files[name]
    changes[f"{h5.CLIENT}/src/od7_h5/h4_prime.rs"] = (HERE / "observe_runtime.rs").read_text(encoding="utf-8")
    for name, path in deps.items():
        destination = vendor / path.name
        destination.mkdir(parents=True)
        for item in ("Cargo.toml", "build.rs", "LICENSE", "LICENSE-APACHE", "LICENSE-MIT", "README.md"):
            if (path / item).is_file():
                shutil.copyfile(path / item, destination / item)
        shutil.copytree(path / "src", destination / "src",
                        ignore=shutil.ignore_patterns("*.pem", "*.key", "*.der", "*.pfx", "*.crt"))
        if name != "tonic":
            getattr(h5, name)(destination / "src")
    changes.update({f"vendor/od7-h4-prime/{deps['tonic'].name}/{name}": data
                    for name, data in vendor_tonic.files.items()})
    for name, data in changes.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8", newline="\n")
    h5.lock_and_manifest(source)
    h5.edit(source / "Cargo.toml", "vendor/od7-h5/rustls-", "vendor/od7-h4-prime/rustls-")
    h5.edit(source / "Cargo.toml", "vendor/od7-h5/h2-", "vendor/od7-h4-prime/h2-")
    h5.edit(source / "Cargo.toml", "vendor/od7-h5/tonic-", "vendor/od7-h4-prime/tonic-")
    outputs = [*(source / name for name in changes), source / "Cargo.toml", source / "Cargo.lock"]
    outputs.extend(path for path in vendor.rglob("*") if path.is_file())
    return {"dependency_versions": h5.DEPS,
            "sha256": {path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                       for path in sorted(set(outputs))}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--registry-src", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="modify an isolated copy beneath the observer output root")
    args = parser.parse_args()
    result = prepare(args.source.resolve(strict=True), args.registry_src.resolve(strict=True), not args.apply)
    if args.apply:
        receipt = args.source / "h4-prime-observer-overlay.json"
        with receipt.open("x", encoding="utf-8", newline="\n") as out:
            json.dump(result, out, sort_keys=True, indent=2)
            out.write("\n")
    print(json.dumps({key: value for key, value in result.items() if key != "sha256"}, indent=2))
