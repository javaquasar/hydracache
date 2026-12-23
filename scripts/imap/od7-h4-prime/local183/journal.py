"""Local rehearsal only. No method starts an application, a connection or a request."""
from hashlib import sha256
from pathlib import Path
import os
import json
import stat

from binding import FLOOR,encode,equal,emit,launch,need,read,uint,verify_run,unique


def stop_clear(path):
    try:
        path.lstat()
    except FileNotFoundError:
        # Distinguish a missing marker from a missing observation directory.
        need(stat.S_ISDIR(path.parent.lstat().st_mode),"missing stop directory")
        return
    raise ValueError("stop marker")


def points(spec):
    for block,arm in enumerate(spec["order"]):
        yield block,arm,"before_warmup"
        yield block,arm,"first_warmup_id"
        yield block,arm,"warmup_complete"
        yield block,arm,"after_gate"
        yield block,arm,"first_measurement_id"
        yield block,arm,"drain_complete"


class Boundary:
    """Single-use admission journal. Creating the position directory claims the attempt."""
    def __init__(self,parent,registration,ordinal,marker):
        self.spec=launch(registration,ordinal)
        self.root=parent/self.spec["position"]
        self.root.mkdir()
        self.marker=marker
        self.edge="registration"
        self.steps=0
        self.model_ids=0
        self.warm=0
        self.measured=0
        self.closed=False
        self.digest="0"*64
        self.begin=None

    def record(self,entry):
        entry=dict(entry,seq=self.steps,previous=self.digest,position=self.spec["position"])
        raw=encode(entry)
        with (self.root/"events.jsonl").open("ab") as f:
            f.write(raw+b"\n")
            f.flush()
            os.fsync(f.fileno())
        self.digest=sha256(raw).hexdigest()
        self.steps+=1

    def finish(self,state,reason):
        self.closed=True
        receipt=dict(test_data=True,issued_gets=0,execution_authorized=False,
                     state=state,reason=reason,checkpoint=self.edge,events=self.steps,
                     event_hash=self.digest,position=self.spec["position"],
                     warmups_verified=self.warm,measurements_verified=self.measured,
                     input_ids_accounted=self.model_ids)
        emit(self.root/"result.json",receipt)
        return receipt

    def verify(self,observed,run,checks,consume,*,hook=None):
        """consume validates a saved phase. It cannot grant an issue or a retry."""
        need(not self.closed and self.steps==0,"attempt closed")
        try:
            equal(observed,self.spec,"observation differs from registered scenario")
            verify_run(run,self.spec)
            self.record(dict(edge=self.edge,shape={key:self.spec[key] for key in ("order","warmup","measured")},
                             launch_sha256=sha256(encode(observed)).hexdigest(),
                             run_sha256=sha256(encode(run)).hexdigest()))
            for (i,arm,phase),sample in zip(points(self.spec),checks,strict=True):
                self.edge=f"{i:03d}/{phase}"
                if hook is not None:
                    hook(i,phase,self.marker)
                stop_clear(self.marker)
                equal([sample["block"],sample["arm"],sample["checkpoint"],sample["position"]],
                      [i,arm,phase,self.spec["position"]],"checkpoint binding")
                equal([sample["term"],sample["generations"],sample["leader"]],
                      [1,[75001,75002,75003],2],"placement changed")
                need(uint(sample["time_ns"]) and (self.begin is None or sample["time_ns"]>self.begin),
                     "backward checkpoint")
                self.begin=sample["time_ns"]
                need(uint(sample["free_bytes"]) and sample["free_bytes"]>=FLOOR,"free space floor")
                if phase in ("first_warmup_id","first_measurement_id"):
                    # Re-read after the last setup step and before crossing the local boundary.
                    stop_clear(self.marker)
                if phase in ("warmup_complete","drain_complete"):
                    warmup=phase=="warmup_complete"
                    n=consume(i,arm,"warmup" if warmup else "measurement")
                    equal(n,self.spec["warmup" if warmup else "measured"],"incomplete drain")
                    self.model_ids+=n
                    self.warm+=int(warmup)
                    self.measured+=int(not warmup)
                self.record(dict(edge=self.edge,sample=sample,consumed=self.model_ids))
            self.edge="receipt"
            stop_clear(self.marker)
            return self.finish("local_complete",None)
        except (ValueError,TypeError,KeyError,OSError,IndexError,OverflowError,EOFError) as exc:
            reason=str(exc) or type(exc).__name__
            self.record(dict(edge=self.edge,refused=True,error=type(exc).__name__,reason=reason))
            return self.finish("stopped",reason)


def verify_journal(root):
    """Derive the receipt from the journal, including stops before the first block."""
    receipt=read(root/"result.json")
    chain="0"*64
    lines=(root/"events.jsonl").read_bytes().splitlines()
    need(bool(lines),"empty journal")
    position=root.name
    expected=[("registration",None)]
    stopped=False
    edge="registration"
    warm=measured=ids=0
    reason=None
    for i,raw in enumerate(lines):
        event=json.loads(raw,object_pairs_hook=unique)
        equal([event["previous"],event["seq"],event["position"]],[chain,i,position],"journal order")
        need(raw==encode(event) and not stopped and i<=len(expected),"journal after terminal")
        chain=sha256(raw).hexdigest()
        edge,charge=expected[i] if i<len(expected) else ("receipt",None)
        equal(event["edge"],edge,"unexpected checkpoint")
        if event.get("refused") is True:
            stopped=True
            reason=event["reason"]
            need(isinstance(reason,str) and bool(reason),"unexplained stop")
            continue
        need("error" not in event and "refused" not in event,"malformed stop")
        if not i:
            shape=event["shape"]
            need(shape["order"] in ("ABBA","ABBABAAB","BAABABBA") and
                 all(uint(shape[k]) and shape[k]>0 for k in ("warmup","measured")),"phase size")
            for b,arm,phase in points(shape):
                expected.append((f"{b:03d}/{phase}",(b,arm,phase)))
            continue
        need(charge is not None,"unregistered event")
        b,arm,phase=charge
        sample=event["sample"]
        equal([sample["block"],sample["arm"],sample["checkpoint"],sample["position"]],[b,arm,phase,position],
              "sample binding")
        if phase=="warmup_complete":
            warm+=1
            ids+=shape["warmup"]
        if phase=="drain_complete":
            measured+=1
            ids+=shape["measured"]
        equal(event["consumed"],ids,"accepted ID count")
    if not stopped:
        need(len(lines)==len(expected),"missing terminal")
        edge="receipt"
    derived=dict(test_data=True,issued_gets=0,execution_authorized=False,
                 state="stopped" if stopped else "local_complete",reason=reason,
                 checkpoint=edge,events=len(lines),event_hash=chain,position=position,
                 warmups_verified=warm,measurements_verified=measured,input_ids_accounted=ids)
    equal(receipt,derived,"receipt differs from journal")
    return derived
