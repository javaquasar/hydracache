"""Install the selected-connection probes in an extracted, frozen diagnostic tree."""
from pathlib import Path
import argparse
import hashlib
import json
import tarfile

HERE = Path(__file__).resolve().parent
VERSION = "hyper-util-0.1.20"
PIN = "96547c2556ec9d12fb1578c4eaf448b04993e7fb79cbaad930a656880a6bdfa0"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def replace(s, before, after, count=1):
    require(s.count(before) == count, "frozen source drift at " + before[:90])
    return s.replace(before, after)


def patch_client(s):
    # The selected physical connection retains its process-local ID on both H2 reservations.
    s = replace(s, "struct PoolClient<B> {", "struct PoolClient<B> {\n    od7_id: u64,")
    s = replace(s, "conn_info: connected,\n                                    tx,",
                "od7_id: crate::od7_timing::connection(),\n                                    conn_info: connected,\n                                    tx,")
    for marker, n in [("conn_info: self.conn_info,", 2), ("conn_info: self.conn_info.clone(),", 1)]:
        s = replace(s, marker, "od7_id: self.od7_id,\n                    "+marker, n)
    def before(s, line, stage, ident="0", extra="0"):
        return replace(s, line, "crate::od7_timing::mark("+str(stage)+", "+ident+", "+extra+");\n        "+line)
    s = before(s, "let mut pooled = self\n            .connection_for(pool_key)", 1)
    s = before(s, "match self.one_connection_for(pool_key.clone()).await", 2)
    s = before(s, "if connecting.started() {", 3, "checked_out.od7_id", "u64::from(connecting.started())")
    s = replace(s, "Either::Right((Ok(connected), _checkout)) => Ok(connected),",
                "Either::Right((Ok(connected), _checkout)) => {\n"
                "                crate::od7_timing::mark(4, connected.od7_id, 0);\n                Ok(connected)\n            },")
    s = before(s, "connecting.await.map_err(ClientConnectError::Normal)", 5)
    s = before(s, "checkout.await.map_err(move |err| {", 6)
    s = before(s, "if let Some(conn) = req.extensions_mut().get_mut::<CaptureConnectionExtension>() {",
               7, "pooled.od7_id", "u64::from(pooled.is_reused()) | (u64::from(pooled.is_http2()) << 1)")
    s = before(s, "let mut res = match pooled.try_send_request(req).await {", 8, "pooled.od7_id")
    s = before(s, "// If the Connector included 'extra' info, add to Response...", 9, "pooled.od7_id")
    return s


def patch_manifests(folder):
    main = folder / "Cargo.toml"
    server = folder / "crates/hydracache-server/Cargo.toml"
    lock = folder / "Cargo.lock"
    patch = 'hyper-util = { path = "vendor/od7-local/hyper-util-0.1.20" }'
    main.write_text(replace(main.read_text(), "[patch.crates-io]", "[patch.crates-io]\n"+patch))
    server.write_text(replace(server.read_text(), "[dependencies]",
                              '[dependencies]\nhyper-util = { version = "=0.1.20", default-features = false }'))
    s = lock.read_text()
    start = 'name = "hyper-util"\nversion = "0.1.20"\n'
    s = replace(s, start+'source = "registry+https://github.com/rust-lang/crates.io-index"\nchecksum = "'+PIN+'"\n', start)
    i = s.index('name = "hydracache-server"\n')
    end = s.index("\n]", i)
    chunk = s[i:end]
    require(' "hyper-util",' not in chunk, "existing direct dependency")
    anchor = next(x for x in chunk.splitlines() if x.startswith(' "') and x[2:] > 'hyper-util",')
    s = s[:i]+replace(chunk, anchor, ' "hyper-util",\n'+anchor)+s[end:]
    lock.write_text(s)


def install(folder, archive, receipt):
    folder = folder.resolve(strict=True)
    require((folder.parent.parent / "owned-170").read_text().strip() == "hc170-20261217" and
            folder.name == "src" and not receipt.exists(), "only in an isolated §170 build")
    require(sha(archive) == PIN, "registry package")
    target = folder / "vendor/od7-local"
    target.mkdir()
    with tarfile.open(archive, "r:gz") as pkg:
        for record in pkg:
            if record.isdir():
                continue
            out = target / record.name
            require(record.isfile() and out.resolve().is_relative_to((target / VERSION).resolve()), "package path")
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("xb") as f:
                f.write(pkg.extractfile(record).read())
    lib = target / VERSION / "src"
    client = lib / "client/legacy/client.rs"
    require(sha(client) == "cd5b32ba07ef6db7b51ffe36586ce355faec8f991ded275cb12dbc5aaaab808a" and
            sha(lib / "lib.rs") == "e400215a9bd661a14f80b6b452520ab6d3fe57b8f276f9a9201d1f332777119d",
            "source mismatch")
    client.write_text(patch_client(client.read_text()))
    with (lib / "lib.rs").open("a") as f:
        f.write("\n#[doc(hidden)]\npub mod od7_timing;\n")
    (lib / "od7_timing.rs").write_bytes((HERE / "od7_timing.rs").read_bytes())
    patch_manifests(folder)
    with receipt.open("x") as f:
        json.dump({"registry": PIN, "patched": sha(client), "lock": sha(folder/"Cargo.lock")}, f, indent=2)


def bridge(folder):
    folder = folder.resolve(strict=True)
    require((folder.parent.parent / "owned-170").read_text().strip() == "hc170-20261217" and
            folder.name == "src", "isolated build required")
    grid = folder / "crates/hydracache-server/src/grid_host.rs"
    body = grid.read_text()
    token = "progress::observe_http(progress_http, request).await"
    body = replace(body, token, "od7_http_progress(progress_http, progress::observe_http(progress_http, request)).await")
    grid.write_text(body+"\n"+(HERE/"grid_poll.rs").read_text())


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("tree", type=Path)
    cli.add_argument("--crate", type=Path)
    cli.add_argument("--receipt", type=Path)
    cli.add_argument("--bridge", action="store_true")
    args = cli.parse_args()
    if args.bridge:
        bridge(args.tree)
    else:
        install(args.tree, args.crate, args.receipt)
