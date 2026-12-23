"""Independent offline check of §156 TSV against fixture bindings and retained ledgers."""
import argparse
from collections import Counter, defaultdict
from hashlib import file_digest, sha256
import gzip
import json
from pathlib import Path, PurePosixPath
import re
import tarfile

ROOT = Path("target/od7-pipeline-075/h56-ax42")
CASES = (
    (2, "h56-0-linux-instrumented", "h6-01/calibration-replay-02", 2048),
    (2, "h56-2-c1-instrumented", "h6-01/h56-2-c1-instrumented/replay", 49152),
    (2, "h56-3-linux-instrumented", "h6-01/h56-3-linux-instrumented/replay", 49152),
    (2, "h56-6-tokio-instrumented", "h6-01/h56-6-tokio-instrumented/replay", 49152),
    (3, "h56r-0-linux-instrumented", "tester-01/h6-h56r-0-linux-instrumented", 2048),
    (3, "h56r-1-linux-instrumented", "h6-01/h56r-1-linux-instrumented/replay", 49152),
    (3, "h56r-2-tokio-instrumented", "h6-01/h56r-2-tokio-instrumented/replay", 49152),
)
READY = {"ready_message", "ready_persisted_message", "light_ready_message"}
KEEP = READY | {
    "owner_wait_invocation", "owner_wait_return", "raft_read_begin", "raft_read_step",
    "http_send_submit", "http_envelope_received", "http_send_return", "heartbeat_ack_step",
    "quorum_response_generated", "quorum_read_state_generated", "ready_read_state",
    "proof_release", "proof_wait_start", "proof_wait_resumed", "owner_proof_received",
    "value_prefix_start", "value_prefix_finish", "lookup_start", "lookup_finish", "owner_read_finish",
}
TRACE = re.compile(r"diag/h6-(\d+)\.tsv")
BLOCK = re.compile(r"evidence/block-(\d+)\.json")


def need(test, message):
    if not test:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def index(rows, name):
    found = {row[name]: row for row in rows}
    need(len(found) == len(rows), f"duplicate {name}")
    return found


def block_identities(block):
    if not block["marked"]:
        return None
    marks, window = block["server_marks"], block["measurement"]
    need(block["passed"] and not marks["errors"], "marked fixture rejected")
    transport = window["transport"]
    need(not transport["repeated_stages"], "duplicate client mark")
    clients, attempts = index(transport["rows"], "id"), index(window["phase"]["attempts"], "id")
    need(clients.keys() == attempts.keys(), "missing client marks")
    native = {}
    for row in marks["rows"]:
        if row["event"] == "h2_get_read_index_context":
            gen, corr, context = row["fields"][:3]
            key = row["slot"], int(gen), int(corr)
            need(key not in native, "duplicate native mark")
            native[key] = context
    result = {}
    for ident, client in clients.items():
        attempt = attempts[ident]
        slot = attempt["owner_slot"]
        need(slot == attempt["endpoint_slot"] and not attempt["issue"] and not attempt["primary"]["issue"],
             "invalid successful GET")
        key = slot, client["generation"], client["correlation"]
        need(key in native, "unbound native request")
        result[ident] = (*key, native.pop(key), attempt["primary"]["reply_ns"] - attempt["scheduled_ns"])
    need(not native, "unmatched native request")
    return marks["epoch"] - 1, result


def trace_rows(body, pid):
    lines = body.splitlines()
    need(body.endswith(b"\n"), "truncated TSV")
    version, pp, node, boot, namespace = lines[0].decode().split("\t")
    need(version == "od7-h6-v1" and int(pp) == pid, "wrong H6 process")
    origin = None
    current = None
    pending = []
    windows = {}
    for number, line in enumerate(lines[1:], 2):
        ns, epoch, event, context, tid, *fields = line.decode().split("\t")
        epoch = int(epoch)
        if fields == [""]:
            fields = []
        if event == "clock_origin":
            need(number == 2 and int(ns) == epoch == 0, "invalid origin")
            origin = 0, tuple(map(int, fields))
        elif event == "clock_begin":
            need(epoch not in windows and current is None and epoch > 0, "overlap capture")
            current = (epoch, int(ns), tuple(map(int, fields)), number)
            closing = None
            pending = []
        elif event == "clock_end":
            need(current is not None and current[0] == epoch, "end without begin")
            closing = int(ns), tuple(map(int, fields)), number
        elif event == "block_end":
            need(current is not None and current[0] == epoch and closing is not None and closing[2] == number-1,
                 "missing clock end")
            end_epoch, count, drops = map(int, fields)
            need(end_epoch == epoch+1 and count == number-current[3]-2 and drops == 0,
                 "capture count or drops")
            need(all(current[1] <= row[0] <= closing[0] for _,row in pending), "mark outside bounds")
            bridges = [origin, (current[1], current[2]), closing[:2]]
            need(all(lo <= hi for _,(lo,hi) in bridges), "reversed clock bracket")
            lo = max(x-stamp for stamp,(x,_) in bridges)
            hi = min(y-stamp for stamp,(_,y) in bridges)
            need(lo <= hi, "empty clock intersection")
            windows[epoch] = ((lo,hi),pending)
            current = None
            closing = None
        else:
            need(event != "late_event" and current is not None and current[0] == epoch,
                 "unexpected TSV epoch")
            if event in KEEP:
                pending.append((number, (int(ns), event, context, int(tid), tuple(fields))))
    need(current is None and origin is not None and windows, "missing final receipt")
    return int(node), (boot, namespace), windows


def load(archive):
    recorded = json.loads(archive.with_name("verified-transfer.json").read_bytes())
    outer = digest(archive)
    need(outer == recorded["archive_sha256"], "archive SHA-256")
    traced, blocks, gates, names, actual = {}, {}, {}, set(), {}
    with tarfile.open(archive, "r|gz") as stream:
        for entry in stream:
            name = entry.name
            obj = PurePosixPath(name)
            need(entry.isfile() and obj.as_posix() == name and not obj.is_absolute()
                 and ".." not in obj.parts and name.lower() not in names, "unsafe archive path")
            names.add(name.lower())
            data = stream.extractfile(entry).read()
            need(len(data) == entry.size, "truncated member")
            if name == "export-receipt.json":
                need(sha256(data).hexdigest() == recorded["manifest_sha256"], "unverified export receipt")
                exported = json.loads(data)["files"]
            else:
                actual[name] = dict(sha256=sha256(data).hexdigest(), bytes=len(data))
            if trace := TRACE.fullmatch(name):
                pid = int(trace[1])
                traced[pid] = trace_rows(data, pid)
            elif name == "evidence/run.json":
                roster = index(json.loads(data)["members"],"slot")
                run_hash = sha256(data).hexdigest()
            elif name == "evidence/plan.json":
                plan = index(json.loads(data)["slots"],"id")
            elif block := BLOCK.fullmatch(name):
                entry_block = json.loads(data)
                need(entry_block["index"] == int(block[1]), "wrong block index")
                if bound := block_identities(entry_block):
                    blocks[int(block[1])] = bound
            elif re.fullmatch(r"diag/h4-gate-\d+\.json",name):
                val = json.loads(data)
                gates[val["epoch"]] = val["enabled"],val["issue"]
    need(actual == exported and len(actual) == recorded["files_checked"], "inner export inventory")
    need(set(traced) == {row["pid"] for row in roster.values()} and set(roster) == {0,1,2}
         and len({trace[1] for trace in traced.values()}) == 1, "wrong process/clock roster")
    epochs = {epoch for epoch,_ in blocks.values()}
    need(all(set(x[2]) == epochs for x in traced.values())
         and all(gates[e]==(True,None) and gates[e+1]==(False,None) for e in epochs), "gate mismatch")
    return outer, run_hash, roster, plan, traced, blocks


def one(rows, events, prefix=None):
    if isinstance(events,str):
        events = {events}
    found = [row for row in rows if row[1] in events and (prefix is None or row[4][:len(prefix)] == prefix)]
    need(len(found) == 1, f"ambiguous or missing {sorted(events)}")
    return found[0]


def delta(a,b):
    value = b[0]-a[0]
    need(value >= 0, "backwards local interval")
    return value


def bridge(a,b,source,target):
    lo = b[0]+target[0]-a[0]-source[1]
    hi = b[0]+target[1]-a[0]-source[0]
    need(hi >= 0, "backwards HTTP interval")
    return [max(0,lo),hi]


def ack_matches(ack, generated, owner_node, leader_node, role, term, index, known_nodes):
    n, source, target, recorded_term = map(int,ack[4])
    values = generated[4]
    expected = ((n,leader_node,owner_node,term,index) if role == "follower"
                else (n,leader_node,term,index))
    need(tuple(map(int,values[:-1])) == expected and ack[2] == values[-1]
         and target == leader_node and source in known_nodes-{leader_node} and recorded_term == term,
         "decisive ACK identity")
    return ack[2], n, source


def marks_by_context(positions):
    ctxs, acks, lines = defaultdict(list), {}, {}
    for number,row in positions:
        lines[number] = row
        if row[1] == "heartbeat_ack_step":
            number_ack = int(row[4][0])
            need(number_ack not in acks, "duplicate ACK sequence")
            acks[number_ack] = row
        else:
            ctxs[row[2]].append(row)
    return ctxs, acks, lines


def witness(rows, owner, leader, context, generation, correlation, term, index, info):
    own, lead = rows[owner][0].get(context,[]), rows[leader][0].get(context,[])
    owner_node, leader_node = info[owner][0], info[leader][0]
    role = "leader" if owner == leader else "follower"
    begin, state = one(own,"raft_read_begin"), one(own,"ready_read_state")
    request, returned = one(own,"owner_wait_invocation"),one(own,"owner_wait_return")
    release = one(own,"proof_release")
    resume = one(own,"proof_wait_resumed")
    wait = one(own,"proof_wait_start")
    need(tuple(map(int,begin[4][:3])) == (owner_node,leader_node,term)
         and tuple(map(int,state[4])) == (owner_node,term,index)
         and tuple(map(int,request[4])) == (generation,correlation)
         and tuple(map(int,release[4][:2])) == (term,index) and int(release[4][2])>=index
         and release[4][-1] == "true" and resume[4] == ("true",)
         and returned[4] == ("index_done",), "wrong owner/proof identity")
    generated = one(lead,"quorum_response_generated" if role == "follower" else "quorum_read_state_generated")
    ack_id = int(generated[4][0])
    need(ack_id in rows[leader][1], "decisive ACK absent")
    ack = rows[leader][1][ack_id]
    triggered, _, source = ack_matches(ack,generated,owner_node,leader_node,role,term,index,
                                      {node[0] for node in info.values()})
    out = dict(owner_wait=delta(request,returned), ack_to_generated=delta(ack,generated),
               read_state_to_release=delta(state,release), release_to_resume=delta(release,resume),
               begin_to_read_state=delta(begin,state), wait_to_resume=delta(wait,resume),
               proof_resume_to_return=delta(resume,returned))
    bounds = {}
    if role == "leader":
        out["begin_to_decisive_ack"] = delta(begin,ack)
        out["generated_to_read_state"] = delta(generated,state)
    else:
        fwd = ("MsgReadIndex", str(owner_node),str(leader_node),"0","0")
        resp = ("MsgReadIndexResp", str(leader_node),str(owner_node),str(term),str(index))
        term_suffix = (str(term),)
        f_ready = one(own,READY,fwd+term_suffix)
        f_submit, f_recv = one(own,"http_send_submit",fwd),one(lead,"http_envelope_received",fwd)
        f_step = one(lead,"raft_read_step",fwd+term_suffix)
        ready = one(lead,READY,resp+term_suffix)
        r_submit, r_recv = one(lead,"http_send_submit",resp),one(own,"http_envelope_received",resp)
        r_step = one(own,"raft_read_step",resp+term_suffix)
        out.update(forward_ready_to_submit=delta(f_ready,f_submit), forward_envelope_to_step=delta(f_recv,f_step),
                   leader_step_to_decisive_ack=delta(f_step,ack), generated_to_ready=delta(generated,ready),
                   response_ready_to_submit=delta(ready,r_submit),response_envelope_to_step=delta(r_recv,r_step),
                   step_to_read_state=delta(r_step,state), begin_to_forward_ready=delta(begin,f_ready))
        rel = info[owner][2],info[leader][2]
        bounds["forward_http"] = (bridge(f_submit,f_recv,*rel),
                                  "owner.http_send_submit:leader.http_envelope_received")
        bounds["response_http"] = (bridge(r_submit,r_recv,*rel[::-1]),
                                   "leader.http_send_submit:owner.http_envelope_received")
    return out, bounds, (ack_id, triggered, source)

def ranges(values):
    runs = []
    for value in sorted(values):
        if runs and runs[-1][1]+1 == value:
            runs[-1][1] = value
        else:
            runs.append([value,value])
    return runs


def summarize(archive, ledger, expected):
    outer, run_hash, roster, plan, traced, blocks = load(archive)
    by_epoch = {}
    seen = defaultdict(set)
    ack_triggers = defaultdict(set)
    context_ids = set()
    roles = defaultdict(Counter)
    slot_roles = defaultdict(Counter)
    clock_rows, raw_comparisons = Counter(), Counter()
    latest = None
    with gzip.open(ledger,"rb") as stream:
        for line in stream:
            observed = json.loads(line)
            i, ident = observed["block"], observed["id"]
            e, identities = blocks[i]
            if latest != i:
                need(i not in by_epoch, "non-contiguous ledger block")
                by_epoch = {i: {pid:marks_by_context(record[2][e][1]) for pid,record in traced.items()}}
                info = {pid:(record[0],record[1],record[2][e][0]) for pid,record in traced.items()}
                latest = i
            rows = by_epoch[i]
            need(ident not in seen[i] and ident in identities and observed["arm"] == "B"
                 and observed["epoch"] == e and observed["fixture_run_sha256"] == run_hash
                 and not observed.get("issue"), "invalid ledger identity")
            seen[i].add(ident)
            slot, gen, corr, context, latency = identities[ident]
            planned = plan[ident]
            need(planned["owner"] == planned["endpoint"] == slot and planned["operation"] == "get"
                 and planned["partitions"] == [observed["partition"]]
                 and (observed["slot"],observed["generation"],observed["correlation"],
                      observed["context"],observed["schedule_to_reply_ns"]) ==
                     (slot,gen,corr,context,latency),
                 "ledger or owner plan mismatch")
            owner = roster[slot]["pid"]
            need(roster[slot]["connection_generation"] == gen and observed["owner_pid"] == owner,
                 "wrong connection generation or owner")
            term, index = observed["term"],observed["quorum_index"]
            begin = one(rows[owner][0].get(context,[]),"raft_read_begin")
            leader_node = int(begin[4][1])
            leaders = [pid for pid,rec in info.items() if rec[0] == leader_node]
            need(len(leaders)==1 and leaders[0] == observed["leader_pid"], "wrong leader")
            leader = leaders[0]
            role = "leader" if leader == owner else "follower"
            need(role == observed["role"] and (e,context) not in context_ids, "duplicated context or role")
            context_ids.add((e,context))
            out,bounds,(ack,triggered,source) = witness(
                rows,owner,leader,context,gen,corr,term,index,info)
            tag_ack = observed["decisive_ack"]
            need((tag_ack["id"],tag_ack["context"],tag_ack["source_node"],tag_ack["term"],tag_ack["same_context"])
                 == (ack,triggered,source,term,triggered==context), "ledger ACK mismatch")
            ack_triggers[e].add((leader,ack))
            # The existing ledger is only a comparison witness. All local differences
            # and process clock origin bounds above are measured independently from the TSV.
            for endpoint in observed["causal_path"] + [observed["proof_wait_start"]] + (
                    [observed["http_proof_send_return"]] if observed.get("http_proof_send_return") else []):
                pid,number = endpoint["pid"],endpoint["line"]
                need(endpoint["epoch"] == e and rows[pid][2].get(number) ==
                     (endpoint["ns"],endpoint["event"],endpoint["context"],endpoint["tid"],tuple(endpoint["fields"])),
                     "ledger witness absent from raw TSV")
                raw_comparisons[endpoint["event"]]+=1
            for key, (interval, ledger_key) in bounds.items():
                target = observed["intervals"][ledger_key]
                need(interval == [target["lo_ns"],target["hi_ns"]], "HTTP clock bounds differ")
                clock_rows[key] += 1
            raw_wait = observed["owner_wait"]
            need(out["owner_wait"] == raw_wait["lo_ns"] == raw_wait["hi_ns"], "owner wait differs")
            for c in (roles[role],slot_roles[(slot,role)]):
                c["count"] += 1
                c["later_context"] += int(triggered!=context)
                c.update({n+"_sum_ns":v for n,v in out.items()})
                c.update({n+"_lo_sum_ns":v[0][0] for n,v in bounds.items()})
                c.update({n+"_hi_sum_ns":v[0][1] for n,v in bounds.items()})
    need(set(seen) == set(blocks) and all(ids == set(blocks[i][1]) == set(plan)
                 for i,ids in seen.items()) and sum(map(len,seen.values()))==expected, "incomplete ID coverage")
    return dict(archive_sha256=outer,ledger_sha256=digest(ledger),roles=roles,
                slots={f"{s}_{r}":c for (s,r),c in slot_roles.items()}, count=expected,
                id_ranges_by_block={str(i):ranges(ids) for i,ids in seen.items()},
                unique_decisive_acks=sum(map(len,ack_triggers.values())), clock_checks=clock_rows,
                tsv_witness_checks=raw_comparisons)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--only",choices=[case[1] for case in CASES])
    args = parser.parse_args()
    need(not args.output.exists(),"output already exists")
    results = {}
    for campaign, name, ledger, n in CASES:
        if args.only and args.only != name:
            continue
        archive = ROOT/f"controller-01/campaign-{campaign:02}"/name/"archive/evidence.tar.gz"
        print(name, "started", flush=True)
        witness_table = ROOT/ledger/"requests.jsonl.gz"
        results[name] = summarize(archive,witness_table,n)
        result = results[name]
        print(name, "PASS",n,{r:{"n":c["count"],"later":c["later_context"]} for r,c in result["roles"].items()},
              "witnesses",sum(result["tsv_witness_checks"].values()),flush=True)
    with args.output.open("x", encoding="utf-8",newline="\n") as f:
        json.dump({"cases":results},f,indent=2,sort_keys=True)
        f.write("\n")


if __name__ == "__main__":
    main()

