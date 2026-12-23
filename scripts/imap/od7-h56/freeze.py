"""Freeze the §156 diagnostic source on the audited H4 input. Never patch a registry."""
from pathlib import Path
import argparse
import gzip
import io
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
import od7_h4_ax42 as h4

BASE_LOCK = "7923b0c7982bf885c593fdf71dd864f5ee2ea10647a37b213f2a587de88ee1d9"
H4_SHA = "f57c92e5fd37b91f84599d0ffd58d49867c2b1afa2087d6ba437a67e780b7fd3"
RUST = ("hydracache-cluster-raft/src/lib.rs", "hydracache-cluster-raft/src/od7_read_trace.rs",
        "hydracache-cluster-raft/src/od7_h6_trace.rs","hydracache-cluster-raft/src/read_index.rs",
        "hydracache-server/src/grid_host.rs","hydracache-server/src/imap_owner_read.rs",
        "hydracache-server/src/imap_ops.rs","hydracache-server/tests/hc2_daemon_process.rs",
        "hydracache-server/tests/support/imap_od7_ax42.rs","hydracache-server/tests/support/imap_od7_ax42_support.rs",
        "hydracache-server/tests/support/imap_od7_ax42_timer.rs")


def replace(file, anchor, after):
    raw = file.read_text(encoding="utf-8")
    h4.need(raw.count(anchor)==1, f"wrong insertion point in {file}: {anchor!r}")
    file.write_text(raw.replace(anchor,after), encoding="utf-8",newline="\n")


def member_io(src, registry):
    cargo = src / "Cargo.toml"
    lock = src / "Cargo.lock"
    private = src / "vendor/od7-io"
    for package, version in (("tokio","1.53.3"),("mio","1.2.1")):
        name = f"{package}-{version}"
        dst = private / name
        folder = registry / name
        shutil.copytree(folder/"src", dst/"src")
        for file in ("Cargo.toml","build.rs","README.md","LICENSE","LICENSE-MIT"):
            if (folder/file).is_file():
                shutil.copyfile(folder/file,dst/file)
        replace(cargo,"[patch.crates-io]",f'[patch.crates-io]\n{package} = {{ path = "vendor/od7-io/{name}" }}')
        marker = f'[[package]]\nname = "{package}"\nversion = "{version}"\n'
        raw = lock.read_text(encoding="utf-8")
        m = re.search(re.escape(marker)+r'source = "registry\+[^"\n]+"\nchecksum = "[a-f0-9]{64}"\n',raw)
        h4.need(m and raw.count(marker)==1, f"expected one pinned {name}")
        replace(lock,m.group(0),marker)
    mio = private / "mio-1.2.1/src"
    tokio = private / "tokio-1.53.3/src"
    shutil.copyfile(HERE / "io_observer.rs",mio/"od7_io.rs")
    replace(mio/"lib.rs","mod sys;",'mod sys;\n#[doc(hidden)]\n#[allow(missing_docs,missing_debug_implementations)]\npub mod od7_io;')
    ep = mio/"sys/unix/selector/epoll.rs"
    replace(ep,".map(|n_events| {",".map(|n_events| {\n            crate::od7_io::returned();")
    for verb in ("ADD","MOD"):
        anchor=f"syscall!(epoll_ctl(ep, libc::EPOLL_CTL_{verb}, fd, &mut event)).map(|_| ())"
        replace(ep,anchor,anchor.replace("map(|_| ())",f"map(|_| crate::od7_io::register(fd, token.0, {str(verb=='ADD').lower()}))"))
    anchor="syscall!(epoll_ctl(ep, libc::EPOLL_CTL_DEL, fd, ptr::null_mut())).map(|_| ())"
    replace(ep,anchor,anchor.replace("map(|_| ())","map(|_| crate::od7_io::forget(fd))"))
    replace(tokio/"runtime/io/driver.rs","let token = event.token();",
            "let token = event.token();\n            let _od7_event = mio::od7_io::event(token.0,event.is_readable() || event.is_read_closed());")
    anchor="if let Some(waker) = waiters.reader.take() {\n                wakers.push(waker);"
    replace(tokio/"runtime/io/scheduled_io.rs",anchor,anchor.replace("push(waker)","push(mio::od7_io::reader(waker))"))
    replace(tokio/"net/tcp/stream.rs","unsafe { self.io.poll_read(cx, buf) }", """{
            use std::os::fd::AsRawFd;
            let ticket = mio::od7_io::entering(self.as_raw_fd(), || {
                Some((self.local_addr().ok()?.port(),self.peer_addr().ok()?.port()))
            });
            let before = buf.filled().len();
            let result = unsafe { self.io.poll_read(cx, buf) };
            if let Some(t) = ticket {
                t.finish(buf.filled().len()-before,result.is_pending(),matches!(&result, Poll::Ready(Ok(_))));
            }
            result
        }""")


def freeze(base, checkout, registry, output, with_h5=True, with_io=True):
    h4.need(h4.file_sha(Path(h4.__file__))==H4_SHA,"H4 controller differs")
    output.mkdir()
    lock = base / "source-lock.json"
    h4.need(h4.file_sha(lock)==BASE_LOCK,"wrong parent")
    old = h4.load(lock.read_bytes())
    src = output.resolve() / "scratch"
    h4.unpack_source((base / "source.tar.gz").read_bytes(),old,src)
    overlays = {}
    for rel in RUST:
        path = checkout.resolve() / "crates" / rel
        h4.need(path.resolve()==path and path.is_file(), f"bad Rust overlay: {path}")
        name = "crates/"+rel
        data = path.read_bytes()
        overlays[name] = h4.digest(data)
        (src/name).write_bytes(data.replace(b"\r\n",b"\n"))
    if with_h5:
        cmd=[sys.executable,"-I","-B",str(HERE/"h5/install.py"),"--source",str(src),
             "--registry-src",str(registry.resolve())]
        res=subprocess.run(cmd,capture_output=True)
        for name,value in (("install.stdout",res.stdout),("install.stderr",res.stderr),("install-command.json",
                h4.json_bytes({"argv":cmd,"code":res.returncode}))):
            h4.create_file(output/name,value)
        h4.need(res.returncode == 0, "H5 installer failed, see install.stderr")
    if with_io:
        member_io(src,registry)
    before = tomllib.loads(h4_extract(base,"Cargo.lock").decode())["package"]
    after = tomllib.loads((src/"Cargo.lock").read_text(encoding="utf-8"))["package"]
    h4.need(sorted((p["name"],p["version"]) for p in before)==sorted((p["name"],p["version"]) for p in after),
            "version drift in private dependency overlay")
    records,changed = {},[]
    with (output/"source.tar.gz").open("xb") as stream,gzip.GzipFile(fileobj=stream,mode="wb",mtime=0) as zipped, \
            tarfile.open(fileobj=zipped,mode="w|") as archive:
        for path in sorted(src.rglob("*")):
            if not path.is_file():
                continue
            name=path.relative_to(src).as_posix()
            h4.need(path.resolve()==path and h4.source_name(name),f"unexpected fixture source: {name}")
            data=path.read_bytes()
            h4.need(not h4.PEM.search(data) and not h4.INLINE_SECRET.search(data),f"invalid source material: {name}")
            stat=old["files"].get(name,{})
            mode=stat.get("mode",0o644)
            row={"mode":mode,"bytes":len(data),"sha256":h4.digest(data)}
            records[name]=row
            if row!=stat:
                changed.append(name)
            item=tarfile.TarInfo(name)
            item.mode=mode
            item.size=len(data)
            archive.addfile(item,io.BytesIO(data))
    h4.need(old["files"].keys() <= records.keys() and changed, "unaccounted source removal")
    h4.portable_listing(records)
    lock={"schema_version":1,"base":h4.BASE,"purpose":"final","overlays":changed,
          "parent_source_lock_sha256":BASE_LOCK,"checkout_raw_sha256":overlays,"files":records,
          "archive_sha256":h4.file_sha(output/"source.tar.gz"),"diagnostic":{"h5":with_h5,"member_io":with_io}}
    h4.create_file(output/"source-lock.json",h4.json_bytes(lock))
    print(h4.file_sha(output/"source-lock.json"))


def h4_extract(base,name):
    with tarfile.open(base/"source.tar.gz") as arc:
        return arc.extractfile(name).read()


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("base","checkout","registry","output"):
        p.add_argument("--"+name,type=Path,required=True)
    p.add_argument("--without-h5",action="store_true")
    p.add_argument("--without-io",action="store_true")
    a=p.parse_args()
    freeze(a.base,a.checkout,a.registry,a.output,not a.without_h5,not a.without_io)
