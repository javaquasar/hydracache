"""Within-process service demand and outstanding calls, separate from the gates."""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import tarfile

from blocks import archive, require, BLOCK


def stages(data):
    timeline = defaultdict(dict)
    for line in data.splitlines():
        stamp, name, ctx, *_ = line.decode().split("\t")
        if name in {"begin","read_state","applied","index_done"}:
            require(name not in timeline[ctx], "duplicate read-index stage")
            timeline[ctx][name] = int(stamp)
    return timeline


def service(rows, slot, timeline, selected=None):
    invocations = defaultdict(dict)
    proofs = defaultdict(dict)
    for row in rows:
        if row["slot"] != slot:
            continue
        name, fields = row["event"], row["fields"]
        if name in ("hc2_dispatch", "hc2_dispatch_done", "hc2_read_quorum", "h2_get_read_index_context"):
            require(int(fields[0]) == 75001+slot, "stream identity")
            if selected is not None and tuple(fields[:2]) not in selected:
                continue
            source = invocations[tuple(fields[:2])]
        elif name in ("index_done", "owner_read"):
            source = proofs[row["context"]]
        else:
            continue
        require(name not in source, "duplicate service stage")
        source[name] = row
    if selected is not None:
        require(set(invocations) == selected, "prefix identities differ")
    used, spans = set(), []
    durations = Counter()
    for stages in invocations.values():
        context = stages["h2_get_read_index_context"]["fields"][2]
        require(context not in used, "repeated proof")
        used.add(context)
        proof = proofs[context]
        left, right = [stages[k]["server_mono_ns"] for k in ("hc2_dispatch", "hc2_dispatch_done")]
        quorum = int(stages["hc2_read_quorum"]["fields"][2])
        index = int(proof["index_done"]["fields"][0])
        owner = proof["owner_read"]["fields"]
        require(owner[0] == "true" and int(owner[3]) == quorum and
                0 <= index <= quorum <= right-left, "inconsistent nested cost")
        stamps = [left, proof["index_done"]["server_mono_ns"],
                  stages["h2_get_read_index_context"]["server_mono_ns"],
                  stages["hc2_read_quorum"]["server_mono_ns"], proof["owner_read"]["server_mono_ns"], right]
        require(sorted(stamps) == stamps, "proof ordering")
        raw = timeline[context]
        require(raw["index_done"] == proof["index_done"]["server_mono_ns"], "index end differs")
        points = [left, raw["begin"], raw["read_state"], raw["applied"], raw["index_done"], right]
        require(points == sorted(points), "read-index stage order")
        for key,a,b in zip(("pre_begin","begin_to_state","state_to_applied","applied_to_index_done",
                             "after_index_done"), points, points[1:]):
            durations[key] += b-a
        spans.append((left, right, quorum, index))
    spans.sort()
    require(spans and all(a[1] <= b[0] for a,b in zip(spans, spans[1:])), "overlapping dispatch")
    n = len(spans)
    busy = sum(b-a for a,b,_,_ in spans)
    require(busy > 0 and sum(durations.values()) == busy, "dispatch contribution mismatch")
    return dict(slot=slot, n=n, generation=75001+slot, dispatch_ns=busy, dispatch_stages_ns=durations,
                quorum_ns=sum(x[2] for x in spans), index_ns=sum(x[3] for x in spans),
                span_ns=spans[-1][1]-spans[0][0], first_dispatch_ns=spans[0][0],
                last_done_ns=spans[-1][1], quorum_p99_ns=sorted(x[2] for x in spans)[(99*n-1)//100])


def classify(attempts, cutoff):
    events = []
    flow = []
    for slot in range(3):
        ops = [x for x in attempts if x["owner_slot"] == slot]
        starts = sorted(x["primary"]["start_ns"] for x in ops)
        replies = sorted(x["primary"]["reply_ns"] for x in ops)
        for x in ops:
            start, reply = [x["primary"][label] for label in ("start_ns","reply_ns")]
            # Strictly earlier starts and strictly later replies. No tie-breaking guess.
            older = bisect_left(starts, start)-bisect_right(replies, start)
            require(reply > start and older >= 0, "inconsistent SDK intervals")
            events.append(dict(id=x["id"], slot=slot, older_unanswered=older,
                               pre_ns=start-x["scheduled_ns"], sdk_ns=reply-start, ns=reply-x["scheduled_ns"]))
        if cutoff is not None:
            left = cutoff-500_000_000
            require(left >= 0, "short window")
            lo, hi = [bisect_right(starts, t) for t in (left, cutoff)]
            a, b = [bisect_right(replies, t) for t in (left, cutoff)]
            flow.append(dict(slot=slot, left_pending=lo-a, sdk_starts=hi-lo, sdk_replies=b-a,
                             right_pending=hi-b))
    require(len(events) == len(attempts), "unknown owner")
    return events, flow


def cohort(rows):
    ordered = sorted(rows, key=lambda x:(x["ns"],x["block"],x["id"]))
    rank = (99*len(rows)+99)//100
    tail = ordered[rank:]
    return dict(n=len(rows), rank=ordered[rank-1], tail=len(tail),
                older_positive=sum(x["older_unanswered"]>0 for x in tail),
                older_at_least_32=sum(x["older_unanswered"]>=32 for x in tail),
                followers=sum(x["slot"]<2 for x in tail),
                mostly_sdk=sum(2*x["sdk_ns"]>x["ns"] for x in tail))


def analyze(run, folder):
    tag = run["tag"]
    digest, receipt, docs = archive(folder, tag)
    require(digest == run["archive_sha256"], "service digest")
    result = dict(tag=tag, server=[], blocks=[])
    pool = {"A":[], "B":[]}
    if tag == "t12-server-legacy":
        offsets = [0]*3
        stopped = docs["evidence/block-006.json"]["measurement"]
        prefix = {r["id"]: (r["owner_slot"], r["endpoint_slot"], r["scheduled_ns"]) for r in
                  stopped["phase"]["attempts"] if not r["issue"] and not r["primary"]["issue"]}
        require(stopped["request_identities"] is None and len(prefix) == run["stop"]["refused_id"] == 4059
                and set(prefix) == set(range(4059)), "unexpected technical stop")
        with tarfile.open(folder/(tag+".tar.gz")) as tf:
            raw = [tf.extractfile(f"raw/member-{i}/od7-read-trace.tsv").read() for i in range(3)]
    for path in sorted(docs):
        if not BLOCK.fullmatch(path):
            continue
        document = docs[path]
        window = document["measurement"]
        i = document["index"]
        attempts = [x for x in window["phase"]["attempts"] if not x["issue"] and not x["primary"]["issue"]]
        cutoff = None if document["passed"] else run["stop"]["cutoff_ns"]
        if tag == "t12-server-legacy" and document["marked"]:
            rows = document["server_marks"]["rows"]
            ends = [r["total_file_bytes"] for r in document["server_marks"]["receipts"]]
            histories = [stages(raw[j][offsets[j]:ends[j]]) for j in range(3)]
            work = [service(rows, j, histories[j]) for j in range(3)]
            require({r["id"]:(r["owner_slot"], r["endpoint_slot"], r["scheduled_ns"])
                     for r in attempts if r["id"] in prefix} == prefix, "different scheduled prefix")
            if document["passed"]:
                identities = window["request_identities"]
                matched = [r for r in identities["rows"] if r["id"] in prefix]
                require(identities["repeated_stages"] == 0 and len(matched) == len(prefix) and
                        {r["id"] for r in matched} == set(prefix) and all(
                            r["generation"] == 75001+prefix[r["id"]][1] for r in matched),
                        "unverified earlier prefix")
                selected = [{(str(x["generation"]),str(x["correlation"])) for x in matched
                             if x["generation"] == 75001+j} for j in range(3)]
                require(sum(map(len,selected)) == len(prefix), "duplicate prefix identity")
                short = [service(rows, j, histories[j], selected[j]) for j in range(3)]
                result.setdefault("prior_prefix_4059", []).append(dict(index=i, slots=short))
            offsets = ends
            require(all(w["n"] == sum(x["owner_slot"] == w["slot"] for x in attempts) for w in work),
                    "wrong slot count")
            result["server"].append(dict(index=i, window_end_ns=window["window_end_ns"], slots=work))
        events, flow = classify(attempts, cutoff)
        for x in events:
            x["block"] = i
        if cutoff is None:
            result["blocks"].append(dict(index=i, **cohort(events)))
            if receipt["exit_code"] == 0:
                pool[document["arm"]].extend(events)
        else:
            require(sum(r["right_pending"] for r in flow) == run["stop"]["stages"]["sdk_pending"],
                    "SDK outstanding count differs")
            result.update(last_500ms_sdk=flow, cutoff_ns=cutoff)
    if tag == "t12-server-legacy":
        require(offsets == list(map(len,raw)), "unexamined raw suffix")
    if receipt["exit_code"] == 0:
        result["arms"] = {key:cohort(group) for key,group in pool.items()}
        for arm, value in result["arms"].items():
            require(value["rank"]["ns"] == run["six_p99"]["all"]["reply_from_schedule"][arm.lower()+"_p99_ns"],
                    "wrong schedule rank")
    return result
