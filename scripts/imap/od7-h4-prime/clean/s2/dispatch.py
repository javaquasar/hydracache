"""Fail-closed local dispatch for subsequent S2 registrations.

The original §175b runner and replay are pinned by the eight archived starts.
Keep them byte-identical. Persist each dispatch decision before invoking that
runner so a missing archive can never turn an issued position into a spare.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import signal
import sys

import experiment as ex


class Interrupted(RuntimeError):
    pass


@contextmanager
def handle_stop():
    writing=False
    pending=None
    def stop(signum, _frame):
        nonlocal pending
        failure=Interrupted("controller stopped by "+signal.Signals(signum).name)
        if writing:
            pending=failure
        else:
            raise failure

    def protected_save(path,value):
        nonlocal writing,pending
        writing=True
        try:
            ex.save(path,value)
        finally:
            writing=False
        if pending is not None:
            failure,pending=pending,None
            raise failure

    previous = {s:signal.getsignal(s) for s in (signal.SIGINT,signal.SIGTERM)}
    try:
        for s in previous:
            signal.signal(s,stop)
        yield protected_save
    finally:
        for s,callback in previous.items():
            signal.signal(s,callback)


def retain(work, target):
    """Fallback if TAR creation fails. Do not copy scratch identities or stores."""
    target.mkdir(parents=True,exist_ok=False)
    digests={}
    for path in sorted(work.rglob("*")):
        rel=path.relative_to(work)
        if rel.parts[0] in ("tmp","private") or not path.is_file():
            continue
        if rel.parts[0] in ("s2","evidence","control"):
            allowed=path.suffix in (".json",".incoming",".writing")
        elif rel.parts[0].startswith("od7-h4-private-marks-"):
            allowed=path.name in ("grid-drive-thread.json","od7-read-trace.tsv")
        else:
            allowed=len(rel.parts)==1 and (path.name in {
                "SHA256SUMS","config.json","reference.json","inputs.json","launch.json",
                "runner.py.txt","receipt.json","controller.log","process.log","registration.log",
                "member-0.log","member-1.log","member-2.log"})
        if not allowed or path.resolve()!=path:
            continue
        dest=target/rel
        dest.parent.mkdir(parents=True,exist_ok=True)
        with path.open("rb") as f, dest.open("xb") as g:
            shutil.copyfileobj(f,g)
        digest=ex.sha(dest)
        ex.need(ex.sha(path)==digest,"recovery copy differs")
        digests[rel.as_posix()]=digest
    ex.save(target/"retained.json",dict(files=digests,accepted=False))
    return len(digests)


def dispatch(data,scratch,seal,reg,execute):
    with handle_stop() as protected_save:
        _issue(data,scratch,seal,reg,execute,protected_save)


def _issue(data,scratch,seal,reg,execute,protected_save):
    cases=reg["cases"]
    tag=cases[0]["tag"]
    (data/"runs").mkdir()
    (data/"dispatch").mkdir()
    ledger=data/"issued"
    ledger.mkdir()
    record=dict(registration_sha256=seal,starts=[],qualification=False,workload=False)
    try:
        for case in cases:
            tag=case["tag"]
            ex.need(ex.sha(data/"registration.json")==seal, "registration changed")
            protected_save(ledger/(tag+".json"),dict(tag=tag,issued=ex.UTC(),registration_sha256=seal))
            execute(scratch,data,case,reg["build"])
            row=ex.inspect(data,case,reg,seal)
            ex.need(all(v["id"]!=row["id"] for v in record["starts"]), "reused group")
            protected_save(data/"dispatch"/(tag+".json"),row)
            record["starts"].append(row)
    except (Exception,KeyboardInterrupt) as exc:
        record.update(first_failure=tag,issue=repr(exc))
        if (ledger/(tag+".json")).exists():
            path=data/"runs"/(tag+".tar.gz")
            record["failed_archive_present"]=path.is_file()
            if not (path.is_file() and (data/"runs"/(tag+".json")).is_file()):
                try:
                    record["retained_files"]=retain(scratch/"work"/tag,data/"retained"/tag)
                except (Exception,KeyboardInterrupt) as error:
                    record["retention_failure"]=repr(error)
        raise
    finally:
        record["unissued"]=[c["tag"] for c in cases if not (ledger/(c["tag"]+".json")).exists()]
        protected_save(data/"complete.json",record)


def run(data,scratch,expected,controller_hash):
    """Use only for a separately registered local matrix with new, empty output roots."""
    import runner
    ex.need(sys.platform=="linux" and data==ex.WORK and os.geteuid()>0
            and scratch==Path("/var/tmp/hydracache-od7-175b-20261217")==scratch.resolve()
            and scratch.stat().st_uid==os.getuid()
            and (scratch/"owned-175b").read_text().strip()=="hc175b-20261217",
            "wrong local environment")
    ex.need(ex.sha(Path(__file__))==controller_hash,"unregistered dispatcher")
    seal,reg=ex.sealed(data)
    ex.need(seal==expected and not (scratch/"work").exists()
            and ex.live_build(data,scratch,reg["build"]["build"])==reg["build"], "cannot resume a run")
    os.umask(0o077)
    ex.save(data/"dispatch-identity.json",dict(registration_sha256=seal,controller_sha256=controller_hash))
    dispatch(data,scratch,seal,reg,runner.execute)
