"""Re-freeze just the audited fixture/Raft changes on a bound diagnostic archive."""
import argparse
import gzip
import io
from pathlib import Path
import sys
import tarfile
sys.path.insert(0,str(Path(__file__).resolve().parent))
from freeze import BASE_LOCK, RUST, h4
from h5.install import fixture


def refresh(parent, expected, output, checkout):
    h4.need(h4.file_sha(parent/"source-lock.json")==expected, "unverified input")
    lock=h4.load((parent/"source-lock.json").read_bytes())
    h4.need(lock["parent_source_lock_sha256"]==BASE_LOCK and lock["diagnostic"]=={"h5":True,"member_io":True}
            and h4.file_sha(parent/"source.tar.gz")==lock["archive_sha256"],"wrong base")
    output.mkdir()
    content={}
    with tarfile.open(parent/"source.tar.gz") as arc:
        for i in arc:
            h4.need(i.isfile() and h4.source_name(i.name) and i.name not in content,"unexpected input")
            raw=arc.extractfile(i).read()
            h4.need(h4.digest(raw)==lock["files"][i.name]["sha256"],"digest mismatch")
            content[i.name]=raw
    h4.need(content.keys()==lock["files"].keys(),"missing input")
    for suffix in RUST:
        name="crates/"+suffix
        path=checkout.resolve()/name
        h4.need(path.resolve()==path and path.is_file() and name in content,"unexpected Rust input")
        raw=path.read_bytes()
        lock["checkout_raw_sha256"][name]=h4.digest(raw)
        raw=raw.replace(b"\r\n",b"\n")
        if suffix.endswith("/imap_od7_ax42.rs"):
            copy=output/"imap_od7_ax42.rs"
            h4.create_file(copy,raw)
            fixture(copy)
            raw=copy.read_bytes()
        h4.need(not h4.PEM.search(raw) and not h4.INLINE_SECRET.search(raw), "invalid source")
        if raw!=content[name] and name not in lock["overlays"]:
            lock["overlays"].append(name)
        content[name]=raw
    with (output/"source.tar.gz").open("xb") as stream,gzip.GzipFile(fileobj=stream,mode="wb",mtime=0) as zipped, \
            tarfile.open(fileobj=zipped,mode="w|") as archive:
        for name,data in sorted(content.items()):
            row=lock["files"][name]
            row.update(bytes=len(data),sha256=h4.digest(data))
            item=tarfile.TarInfo(name)
            item.mode=row["mode"]
            item.size=len(data)
            archive.addfile(item,io.BytesIO(data))
    lock.update(archive_sha256=h4.file_sha(output/"source.tar.gz"),prior_diagnostic_lock=expected)
    h4.create_file(output/"source-lock.json",h4.json_bytes(lock))
    print(h4.file_sha(output/"source-lock.json"))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("parent","output","checkout"):
        p.add_argument("--"+name,type=Path,required=True)
    p.add_argument("--expected",required=True)
    a=p.parse_args()
    refresh(a.parent,a.expected,a.output,a.checkout)
