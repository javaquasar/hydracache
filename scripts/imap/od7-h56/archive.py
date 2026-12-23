"""Create, verify or restore a §156 evidence kit without modifying the inputs.

Original application and transport records are carried by the exact exported
tarballs. No compilation caches or duplicate extracted measurement trees.
"""
from pathlib import Path, PurePosixPath
import argparse
import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import od7_h4_ax42 as h4


def walk(root):
    for base, dirs, names in os.walk(root):
        directory=Path(base)
        for sub in dirs+names:
            path=directory/sub
            h4.need(not path.is_symlink() and not getattr(path,"is_junction",lambda: False)(),"linked evidence")
        for name in sorted(names):
            yield directory/name


def inventory(root,part):
    if part=="scripts":
        here=Path(__file__).resolve().parent
        for file in walk(here):
            if file.suffix in (".rs",".py",".md",".json"):
                yield "scripts/imap/od7-h56/"+file.relative_to(here).as_posix(),file
        for name in ("od7_h4_ax42","od7_verify_h4","od7_verify_h4_ax42","od7_verify_fixture","od7_verify_h32","od7_verify_h33"):
            yield "scripts/imap/"+name+".py",here.parent/(name+".py")
        receipt=root/"coordinator-01"/"source-comparison.json"
        if receipt.is_file():
            for name,record in h4.load(receipt.read_bytes())["files"].items():
                name=h4.portable(name)
                path=here.parents[2]/name
                h4.need(name.startswith("crates/") and name.endswith(".rs") and
                        h4.file_sha(path)==record["current_sha256"],"checkout has moved since comparison")
                yield name,path
        return
    if part=="controller":
        folder=root/"controller-01"
        for f in sorted(folder.iterdir()):
            if f.is_file():
                yield f.relative_to(root).as_posix(),f
                continue
            for base,dirs,files in os.walk(f):
                parent=Path(base)
                if parent.name=="archive" and "data" in dirs:
                    receipt=json.loads((parent/"verified-transfer.json").read_bytes())
                    h4.need(receipt["archive_sha256"]==h4.file_sha(parent/"evidence.tar.gz") and
                            receipt["manifest_sha256"]==h4.file_sha(parent/"data/export-receipt.json"),
                            "no verified original export")
                    dirs.remove("data")
                if parent.name.startswith("source-") and "scratch" in dirs:
                    h4.need((parent/"source-lock.json").is_file() and (parent/"source.tar.gz").is_file(),"no frozen source")
                    dirs.remove("scratch")
                for name in files:
                    p=parent/name
                    yield p.relative_to(root).as_posix(),p
        return
    for folder in sorted(root.iterdir()):
        if not folder.is_dir():
            continue
        tests=folder.name.startswith(("tester","reviewer","acceptance","recheck"))
        if folder.name=="controller-01" or tests!=(part=="checks"):
            continue
        for child in folder.iterdir():
            if folder.name=="h5-01" and child.name in ("compile","compile03","source"):
                continue
            for p in ([child] if child.is_file() else walk(child)):
                if folder.name.startswith("acceptance") and p.parent==folder and p.name.startswith("pack-"):
                    continue
                if p.suffix!=".pyc" and "__pycache__" not in p.parts:
                    yield p.relative_to(root).as_posix(),p


def pack(root,part,output):
    items=sorted(inventory(root,part))
    h4.need(items and len(dict(items))==len(items),"missing or duplicate files")
    h4.portable_listing([k for k,_ in items])
    h4.need(not output.resolve().is_relative_to(root.resolve()),"use a separate archive root")
    records={}
    with tarfile.open(output,"x:gz",compresslevel=1) as tar:
        for name,p in items:
            h4.need(p.is_file() and not p.is_symlink() and p.resolve()==p.absolute() and
                    not h4.SECRETS.search(name),"unsafe evidence path")
            meta=tarfile.TarInfo(name)
            meta.size=p.stat().st_size
            records[name]={"sha256":h4.file_sha(p),"bytes":meta.size}
            with p.open("rb") as stream:
                tar.addfile(meta,stream)
        raw=h4.json_bytes({"part":part,"files":records})
        meta=tarfile.TarInfo("INVENTORY.json")
        meta.size=len(raw)
        tar.addfile(meta,io.BytesIO(raw))
    result=verify(output)
    result["archive_sha256"]=h4.file_sha(output)
    h4.create_file(output.with_suffix(".receipt.json"),h4.json_bytes(result))
    return result


def verify(file,restore=None):
    seen={}
    if restore:
        restore.mkdir()
    with tarfile.open(file,"r|gz") as tar:
        manifest=None
        for entry in tar:
            name=h4.portable(entry.name)
            h4.need(entry.isfile() and name not in seen and not h4.SECRETS.search(name) and
                    manifest is None,"invalid archive member")
            src=tar.extractfile(entry)
            if name=="INVENTORY.json":
                h4.need(entry.size<=32*1024**2,"oversized inventory")
                manifest=h4.load(src.read())
                break
            sha=hashlib.sha256()
            target=None
            try:
                if restore:
                    dest=restore/name
                    h4.need(dest.resolve().is_relative_to(restore.resolve()),"invalid destination")
                    dest.parent.mkdir(parents=True,exist_ok=True)
                    target=dest.open("xb")
                for chunk in iter(lambda:src.read(1024**2),b""):
                    sha.update(chunk)
                    if target:
                        target.write(chunk)
            finally:
                if target:
                    target.close()
            seen[name]={"sha256":sha.hexdigest(),"bytes":entry.size}
        h4.need(tar.next() is None,"evidence after inventory")
    h4.portable_listing(seen)
    h4.need(manifest and manifest["files"]==seen,"evidence changed")
    return {"files":len(seen),"expanded_bytes":sum(rec["bytes"] for rec in seen.values()),
            "archive_bytes":file.stat().st_size,"part":manifest["part"],"archive":file.name}


def expand(root):
    for receipt in root.glob("controller-01/campaign-*/*/archive/verified-transfer.json"):
        archive=receipt.parent
        request=h4.load(receipt.read_bytes())
        h4.need(h4.file_sha(archive/"evidence.tar.gz")==request["archive_sha256"],"transfer digest differs")
        target=archive/"data"
        target.mkdir()
        with tarfile.open(archive/"evidence.tar.gz","r|gz") as tar:
            first=next(iter(tar))
            h4.need(first.name=="export-receipt.json" and first.isfile(),"missing seal")
            raw=tar.extractfile(first).read()
            h4.need(h4.digest(raw)==request["manifest_sha256"],"seal differs")
            h4.create_file(target/first.name,raw)
            expected=h4.load(raw)["files"]
            h4.portable_listing(expected)
            while (entry:=tar.next()) is not None:
                h4.need(entry.isfile() and entry.name in expected and not h4.SECRETS.search(entry.name),
                        "unexpected export member")
                rec=expected.pop(entry.name)
                out=target/entry.name
                h4.need(out.resolve().is_relative_to(target.resolve()) and entry.size==rec["bytes"],"invalid export")
                out.parent.mkdir(parents=True,exist_ok=True)
                with out.open("xb") as f:
                    shutil.copyfileobj(tar.extractfile(entry),f)
                h4.need(h4.file_sha(out)==rec["sha256"],"expanded bytes differ")
            h4.need(not expected,"incomplete export")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root",type=Path)
    p.add_argument("--pack",choices=("controller","analysis","checks","scripts"))
    p.add_argument("--archive",required=True,type=Path)
    p.add_argument("--restore",type=Path)
    p.add_argument("--expected-sha256")
    a=p.parse_args()
    if a.pack:
        h4.need(a.root and not a.restore,"bad pack arguments")
        result=pack(a.root,a.pack,a.archive)
    else:
        h4.need(a.expected_sha256==h4.file_sha(a.archive),"incorrect archive digest")
        result=verify(a.archive,a.restore)
        if a.restore and result["part"]=="controller":
            expand(a.restore)
    print(json.dumps(result,sort_keys=True))
