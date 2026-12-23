"""§179 ACK experiment draft and offline witness checks."""
import argparse
from collections import Counter
import csv
from fractions import Fraction
import hashlib
from itertools import product
import json
from pathlib import Path
import re

CELLS = ("E/Linux", "B/Linux", "B/C1", "D/C1", "E/C1")
ORDERS = ("ABBABAAB", "BAABABBA")
PER_BLOCK = {"Linux": 12288, "C1": 16384}
METRICS = tuple(f"{role}/{clock}" for role,clock in product(
    ("all", "F0", "F1"), ("schedule", "sdk")))
RATE = Fraction("1745.185762579507")
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
# Seed 75007, original GET order. test_ack rebuilds all IDs from the frozen planner.
OWNERS = tuple(map(int, "2001212021120002101000002100012221021222212001222021010021102101001012101112221111212102012220101210000201012100000011221101022200100120212001111101202002101202201222020122111210022201021011122121200201100200211101212011100020122121202210002211110200022112002212102221221"))
MIB = 2**20
PAUSE = 25_000_000
HISTORY_SHA = "4113e2879e25e3337f8bd3eb2bec51525669355756f73ca23705154003f763c3"
CLOCK_ORDER = ("write", "prior_tx", "successor_tx", "ack", "reply_tx", "decode")
WINDOW_CLOCKS = ("window_write", "window_tx", "read", "write", "ack", "reply_tx")


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def emit(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(value, f, ensure_ascii=False, sort_keys=True, indent=2)
        f.write("\n")


def draft(scope):
    require(bool(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", scope)), "invalid draft scope")
    rows = []
    p_same = {}
    i_pair = {}

    def add(stage, cell, profile, traversal, deps):
        policy, generator = cell.split("/")
        short = stage in {"P-short", "I-short"}
        order = "ABBA" if short else ORDERS[traversal-1]
        per_block = 1024 if short else PER_BLOCK[generator]
        warmup = 271 if short else 1024
        key = f"{scope}-{stage.lower()}-{policy.lower()}-{generator.lower()}-{traversal}-{profile.lower()}"
        rows.append(dict(index=len(rows), key=key, stage=stage, cell=cell, profile=profile,
                         traversal=traversal, kind="owner GET", policy=policy, generator=generator,
                         payload_bytes=128, order=order, samples_per_block=per_block,
                         warmups_per_block=warmup, n_each_arm=order.count("A")*per_block,
                         samples=len(order)*per_block, warmups=len(order)*warmup, status="unissued",
                         marking=dict(warmup=False, A=False, B=True, sensors="both"),
                         prereqs=list(deps)))
        return key

    p_short = {c:add("P-short",c,"P",1,()) for c in CELLS}
    for t, cells in [(1,CELLS),(2,CELLS[::-1])]:
        for c in cells:
            p_same[c,t] = add("P-full",c,"P",t,(p_short[c],))
    i_short = {c:add("I-short",c,"I",1,[p_same[c,1],p_same[c,2]]) for c in CELLS}
    for t, cells in [(1,CELLS),(2,CELLS[::-1])]:
        for c in cells:
            deps = (i_short[c],) if t==1 else i_pair[c,1]
            first, second = ("P","I") if t==1 else ("I","P")
            a = add("PI-full",c,first,t,deps)
            b = add("PI-full",c,second,t,(a, i_short[c]))
            i_pair[c,t] = (a,b)
    count = lambda field: sum(row[field] for row in rows)
    return dict(schema="od7-179-ack-draft-v1", scope=scope, runnable=False,
                authorization=False, qualification=False, all_positions_conditional=True,
                control=dict(s2=True, leader_slot=2, fixed_owner_map_sha256=MAP, partitions=271,
                             slot_connections=1, seed=75007, writes=False, rtt_nominal_ns=200000,
                             netem_each_direction_ns=99968, directions=6,
                             linux_rate=str(RATE), linux_release_deviation_pct=1,
                             member_reactor_cpus=[1,2,3], timer_cpu=4, background_cpus=[0,5,6,7],
                             volume_reserve_bytes=64*MIB),
                matrix_maximum=dict(positions=len(rows),blocks=sum(len(row["order"]) for row in rows),
                                    measured=count("samples"),warmup=count("warmups")),
                exclusions=["SDK-only and server-only admissions", "clean A/A", "C1 4 KiB",
                            "fresh clean B to E comparison", "qualification"],
                sequence=rows, prereq_semantics={
                    "P-full":"all P short receipts and fresh per-cell storage forecast",
                    "I-short":"both full P marking controls for that cell passed",
                    "PI-full":"I short receipt and fresh forecast, prior positions preserved and complete",
                    "same-traversal-neighbor":"technical completion of the preceding P or I",
                    "PI-reverse":"first P/I traversal passed for that cell",
                },
                cpu=dict(window="before-to-after",ticks_per_second=100,uncertainty_ticks_per_arm=32),
                comparisons=dict(P_marking={"baseline":"A without markers","candidate":"B with markers"},
                    PI_marking={"baseline":"A without markers","candidate":"B with markers"},
                    PI_external={"baseline":"P always","candidate":"I always","pairs":["A/A","B/B"]}),
                stops=[
                    "fail technical or evidence completeness: retain attempt and withhold the remaining series",
                    "fail same-profile neutral marking: withhold downstream rows for that cell",
                    "fail paired P/I or full I mechanism criteria: withhold the downstream cell and dependent claim",
                    "phase return, build, map, leader or storage mismatch: no substitutions or reissues",
                    "short controls reserve capacity only and carry no percentile or CPU neutrality result",
                ],
                prerequisites=["freeze P and I source and binary receipts, clocks and exact ID roster",
                               "record measured capture peak, free space and observer clocks on short controls",
                               "independent local checks and owner authorization before issue"])


def neutral(base, candidate):
    """Integer tests for the six p99s and four processes on equal windows."""
    require(set(base["p99"]) == set(candidate["p99"]) == set(METRICS), "six named p99 required")
    require(base["n"] == candidate["n"] and base["n"] in (49152,65536), "equal full arms required")
    require(base["window"] == candidate["window"], "CPU windows differ")
    require(base["window"] == "before-to-after", "CPU requires the combined window including drain")
    for record in (base,candidate):
        require(type(record.get("ticks_per_second",100)) is int and record.get("ticks_per_second",100)==100,
                "CPU receipts must use the registered 100 Hz")
        require(type(record["n"]) is int and all(type(x) is int and x>0 for x in record["p99"].values()),
                "integral positive p99 required")
        require(set(record["ticks"]) == {"generator","F0","F1","L2"} and
                all(type(x) is int and x>=0 for x in record["ticks"].values()), "four process ticks required")
    a,b = (sum(r["ticks"].values()) for r in (base,candidate))
    gates = {k:20*abs(candidate["p99"][k]-base["p99"][k]) <= base["p99"][k] for k in METRICS}
    cpu = a>32 and 5*(b+32) <= 6*(a-32)
    return dict(passed=cpu and all(gates.values()), p99=gates, cpu=cpu, base_ticks=a,candidate_ticks=b)


def mirror(p, i):
    require(set(p) == set(i) == {"A","B"}, "mirrored controls must have both arms")
    return dict(P_marking=neutral(p["A"],p["B"]), I_marking=neutral(i["A"],i["B"]),
                A=neutral(p["A"],i["A"]), B=neutral(p["B"],i["B"]))


def space(generator, raw_bytes, temp_bytes, persistent_bytes, free_temp, free_persistent, free_local):
    require(generator in PER_BLOCK, "unknown generator")
    require(all(type(x) is int and x>0 for x in
                (raw_bytes,temp_bytes,persistent_bytes,free_temp,free_persistent,free_local)),
            "short calibration sizes must be positive integers")
    c1 = generator=="C1"
    projected = (32 if c1 else 24)*raw_bytes
    cap = 4*1024*MIB
    def to_mib(n):
        return (n+MIB-1)//MIB*MIB
    tmp = max(1024*MIB,to_mib((40 if c1 else 30)*temp_bytes)) + 512*MIB
    persistent = max(256*MIB,to_mib(48*persistent_bytes)) + 128*MIB
    local = max(2048*MIB,min(cap,to_mib(4*projected)),3*projected)
    return dict(passed=3*projected<=cap and free_temp>=tmp and free_persistent>=persistent
                and free_local>=local, projected_export_bytes=projected,
                required_temporary_bytes=tmp, required_persistent_bytes=persistent,
                required_local_bytes=local)


def interval(value):
    return (isinstance(value,list) and len(value)==2 and
            all(type(x) is int and x>=0 for x in value) and value[0]<=value[1])


def ordered(a,b):
    return interval(a) and interval(b) and a[1]<b[0]


def same_packet(transfer, ack_clock, witness):
    transfer_id=witness.get("successor_tx_packet")
    ack_id=witness.get("ack_packet")
    return (interval(transfer) and transfer==ack_clock and type(transfer_id) is int
            and type(ack_id) is int and transfer_id>=0 and transfer_id==ack_id)


def covers(segment, inside):
    return (interval(segment) and interval(inside) and segment[0]<=inside[0] and
            inside[0]<inside[1]<=segment[1])


def linux_class(row, next_row, witness):
    """Conservative classifier of a normalized, already joined observation."""
    state = witness["outstanding"]
    require(state in ("previous_reply_data","standalone_window_update","none","mixed","unresolved"),
            "unknown prior byte state")
    if next_row is not None and next_row.get("ambiguous") and state!="none":
        return "potentially_strict"
    if next_row is None or state=="none":
        return "excluded"
    clock = witness["clock"]
    require(set(clock)==set(CLOCK_ORDER),"clock observations differ")
    require(all(value is None or interval(value) for value in clock.values()), "invalid clock range")
    require(all(clock[k] is None or clock[k][1]-clock[k][0]<=10_000
                for k in ("prior_tx","successor_tx","ack","reply_tx")), "TCP clock width exceeds 10 microseconds")
    if witness["relation"] in ("pure_ack","disjoint","partial"):
        require(state in ("previous_reply_data","standalone_window_update"), "an exclusion lacks a resolved range")
        return "excluded"
    require(witness["relation"] in ("full","unknown"), "unknown carrier relation")
    if (witness["relation"]=="full" and
        state in ("previous_reply_data","standalone_window_update") and
        row["slot"]==next_row["slot"] and row["generation"]==next_row["generation"] and
        type(witness["successor_id"]) is int and witness["successor_id"]==next_row["id"] and
        covers(witness["carrier_range"],witness["request_range"]) and
        interval(witness["prior_range"]) and witness["prior_range"][0]<witness["prior_range"][1] and
        type(witness["ack_number"]) is int and witness["ack_number"]>=witness["prior_range"][1] and
        ordered([next_row["poll_ns"]]*2,clock["successor_tx"]) and
        (ordered(clock["successor_tx"],clock["ack"]) or
         same_packet(clock["successor_tx"],clock["ack"],witness)) and
        ordered(clock["prior_tx"],clock["ack"]) and ordered(clock["write"],clock["ack"]) and
        ordered(clock["ack"],clock["reply_tx"]) and
        ordered(clock["reply_tx"],clock["decode"]) and clock["decode"]==[row["reply"]]*2):
        return "strict"
    if state in ("previous_reply_data","standalone_window_update") and (
            ordered(clock["ack"],clock["write"]) or ordered(clock["ack"],[next_row["poll_ns"]]*2)
            or ordered(clock["reply_tx"],clock["ack"]) or ordered(clock["ack"],clock["prior_tx"])):
        return "excluded"
    return "potentially_strict"


def fit(rows):
    points=[(r["k"],r["reply"]-r["scheduled"]) for r in rows if r["k"] is not None]
    n=len(points)
    sx=sum(k for k,_ in points)
    sy=sum(y for _,y in points)
    xx=n*sum(k*k for k,_ in points)-sx*sx
    xy=n*sum(k*y for k,y in points)-sx*sy
    if not xx:
        return dict(total=len(rows), finite=n, terminal=len(rows)-n, slope_ns=None, passed=False)
    signed=Fraction(xy,xx)
    return dict(total=len(rows), finite=n, terminal=len(rows)-n, slope_ns=float(signed),
                passed=abs(signed)<=Fraction(500_000_000,1)/RATE)


def linux_roster(rows, order, arm):
    """Rebuild the four ID rosters, planned distances and actual poll neighbors."""
    require(order in ORDERS and arm in ("A","B"), "Linux scope")
    required=[i for i,label in enumerate(order) if label==arm]
    require(len(rows)==49152, "strict tail requires all 49152 marked rows")
    by_block={}
    for r in rows:
        require(all(type(r[name]) is int for name in
                    ("block","id","slot","generation","scheduled","poll_ns","reply")) and
                (r["k"] is None or type(r["k"]) is int) and 0<=r["id"]<12288 and
                r["block"] in required and r["slot"]==OWNERS[r["id"]%271] and
                r["generation"]==75001+r["slot"] and
                0<=r["scheduled"]<=r["poll_ns"]<r["reply"], "invalid Linux row or phase")
        bucket=by_block.setdefault(r["block"],{})
        require(r["id"] not in bucket, "duplicate Linux ID")
        bucket[r["id"]]=r
    actual={}
    for block, data in by_block.items():
        require(set(data)==set(range(12288)), "noncontiguous Linux IDs")
        planned={}
        for op in reversed(range(12288)):
            r=data[op]
            following=planned.get(r["slot"])
            require(r["k"]==(None if following is None else following-op), "planned k differs")
            planned[r["slot"]]=op
        following_by_connection={}
        counts=Counter((r["slot"],r["generation"],r["poll_ns"]) for r in data.values())
        poll_order=sorted(data.values(),key=lambda r:(r["poll_ns"],r["id"]),reverse=True)
        for r in poll_order:
            connection=r["slot"],r["generation"]
            successor=following_by_connection.get(connection)
            # A tie at either end invalidates strict order, even for X -> (Y,Z)
            # or a last element whose apparent terminal status depends on ID sort.
            if (counts[(*connection,r["poll_ns"])]>1 or
                (successor is not None and counts[(*connection,successor["poll_ns"])]>1)):
                successor={"ambiguous":True}
            actual[block,r["id"]]=successor
            following_by_connection[connection]=r
    return actual, sorted(rows,key=lambda r:(r["reply"]-r["scheduled"],r["block"],r["id"]))


def linux_arm(rows, witnesses, policy, order):
    require(policy in ("B","E"), "Linux policy")
    actual,ranked=linux_roster(rows,order,"B")
    selected=ranked[48661:]
    require(all(type(b) is int and type(i) is int for b,i in witnesses), "invalid witness ID")
    require(set(witnesses)=={(r["block"],r["id"]) for r in selected}, "missing or extra Linux tail witness")
    categories=Counter()
    for r in selected:
        key=r["block"],r["id"]
        successor=actual[key]
        item=witnesses[key]
        categories[linux_class(r,successor,item)]+=1
    slopes={"all":fit(rows),"tail":fit(selected)}
    strict=categories["strict"]
    upper=strict+categories["potentially_strict"]
    passed=strict>24 if policy=="B" else upper<=24 and all(s["passed"] for s in slopes.values())
    return dict(passed=passed,n=len(rows),rank=48661,tail_size=len(selected),strict=strict,upper=upper,
                potentially_strict=categories["potentially_strict"],excluded=categories["excluded"],
                ties_across_cutoff=ranked[48660]["reply"]-ranked[48660]["scheduled"]==
                                   selected[0]["reply"]-selected[0]["scheduled"],slopes=slopes)


def linux_position(control, marked, witnesses, policy, order):
    """Check all four slopes while classifying wire evidence only in the marked arm."""
    _,ranked=linux_roster(control,order,"A")
    slopes={"all":fit(control),"tail":fit(ranked[48661:])}
    result=linux_arm(marked,witnesses,policy,order)
    return dict(result,marked_slopes=result["slopes"],control_slopes=slopes,
                passed=result["passed"] and (policy=="B" or all(s["passed"] for s in slopes.values())))


def c1_arm(reads, roster, policy, traversal, observation):
    """Check normalized window witnesses from a separately sealed coverage roster."""
    require(policy in ("B","D","E") and type(traversal) is int and traversal in (1,2), "C1 scope")
    expected_groups = [[b,s] for b,label in enumerate(ORDERS[traversal-1])
                       if label=="B" for s in range(3)]
    groups=[entry["group"] for entry in roster]
    require(all(type(i) is int for group in groups for i in group)
            and observation["tech_ok"] is True and type(observation["leader_slot"]) is int
            and type(observation["capture_gaps"]) is int, "invalid C1 receipt types")
    require(groups==expected_groups and observation=={"capture_gaps":0,"phase":"measurement",
                "map_sha256":MAP,"tech_ok":True,"leader_slot":2}, "C1 coverage or identity")
    expected=set()
    for entry in roster:
        b,s=entry["group"]
        require(type(entry["generation"]) is int and entry["generation"]==75001+s and
                type(entry["reads"]) is int and entry["reads"]>=1, "invalid C1 read receipt")
        expected.update((b,s,entry["generation"],r) for r in range(entry["reads"]))
    seen=set()
    eligible,success,unresolved,pauses,positive=0,0,0,0,[]
    linked=set()
    for read in reads:
        key=tuple(read["key"])
        require(len(key)==4 and all(type(i) is int for i in key) and key in expected and key not in seen, "duplicate, foreign or orphan C1 read")
        seen.add(key)
        frames=read["frames"]
        calls=read["calls"]
        layout=read["layout"]
        require(layout in ("whole","split","mixed","unresolved") and isinstance(frames,list)
                and all(type(f) is int and 0<=f<=255 for f in frames)
                and isinstance(calls,list),"invalid C1 frame layout")
        complete=layout=="whole" and bool(frames) and all(f==8 for f in frames)
        if read["reported_eligible"] is not complete:
            raise ValueError("observer eligibility disagrees with independent per-read classification")
        if not complete:
            require(not calls, "call without a qualifying read")
            if layout=="unresolved" or (layout in ("split","mixed") and (not frames or 8 in frames)):
                unresolved+=1
            continue
        eligible+=1
        require(all(c["ok"] is True and interval(c["clock"]) for c in calls), "invalid QUICKACK call")
        if policy=="B":
            require(not calls, "B made a WINDOW_UPDATE call")
        elif len(calls)==1:
            success+=1
        evidence=read["link"]
        if not evidence or evidence["status"]!="resolved" or evidence["candidate"] is not True:
            unresolved+=1
            continue
        # A standalone read can carry more than one whole WINDOW_UPDATE. The qualified
        # unit for this check is the read. A positive control still needs one standalone
        # outstanding frame linked to a GET and a covering ACK bound to that range.
        if evidence["outstanding"]!="standalone_window_update" or evidence["outstanding_frames"]!=[8] or type(evidence["outstanding_frames"][0]) is not int:
            unresolved+=1
            continue
        op=evidence["op"]
        require(type(op) is int and 0<=op<16384 and OWNERS[op%271]==key[1], "invalid C1 GET identity or owner")
        get_key=(key[0],op)
        require(get_key not in linked, "ambiguous C1 link across multiple eligible readings")
        linked.add(get_key)
        cl=evidence["clock"]
        require(set(cl)==set(WINDOW_CLOCKS) and all(interval(t) for t in cl.values()) and
                all(cl[t][1]-cl[t][0]<=10_000 for t in ("window_tx","ack","reply_tx")), "invalid C1 clock range")
        ack,tx=cl["ack"],cl["reply_tx"]
        prior=evidence["prior_range"]
        if (not covers(read["ciphertext"],prior) or type(evidence["ack_number"]) is not int or
            evidence["ack_number"]<prior[1] or
            not ordered(cl["window_write"],cl["window_tx"]) or
            not ordered(cl["window_tx"],cl["read"]) or not ordered(cl["window_tx"],ack) or
            not (ordered(ack,tx) or ordered(tx,ack)) or
            (calls and (not ordered(cl["read"],calls[0]["clock"]) or
                        not (ordered(ack,calls[0]["clock"]) or ordered(calls[0]["clock"],ack))))):
            unresolved+=1
            continue
        lo,hi=tx[0]-cl["write"][1],tx[1]-cl["write"][0]
        if lo<0 or lo<PAUSE<=hi:
            unresolved+=1
        elif lo>=PAUSE:
            pauses+=1
            if ordered(cl["read"],ack) and ordered(cl["write"],ack) and ordered(ack,tx):
                positive.append(dict(key=key,op=op,delay_ns=[lo,hi]))
    require(seen==expected, "missing C1 read or missing phase receipt")
    passed=bool(positive) if policy=="B" else eligible>=10 and success==eligible and unresolved==pauses==0
    return dict(passed=passed,read_count=len(seen),eligible=eligible,successful_calls=success,
                unresolved=unresolved,linked_pauses=pauses,positive_controls=positive)


def compact(keys, rows):
    """Fixed columns for normalized records. Return the exact reusable byte representation."""
    def j(value):
        return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"))
    require(len(keys)==len(set(keys)), "duplicate compact field")
    data = [j(keys)]
    for row in rows:
        require(set(row)==set(keys),"compact row does not match schema")
        data.append(j([row[k] for k in keys]))
    return ("\n".join(data)+"\n").encode()


def unpack(data, keys, row_count):
    out=[]
    lines=data.splitlines()
    require(bool(lines) and json.loads(lines[0])==list(keys),"wrong compact columns")
    require(len(lines)==row_count+1,"compact row count differs")
    for line in lines[1:]:
        values=json.loads(line)
        require(isinstance(values,list) and len(values)==len(keys),"compact row width differs")
        out.append(dict(zip(keys,values,strict=True)))
    return out


def historical(table_dir):
    raw=(table_dir/"facts.json").read_bytes()
    require(sha(raw)==HISTORY_SHA,"§178 facts hash differs")
    facts=json.loads(raw)
    marking=facts["marker_161"]
    e=[marking[f"plain-e-linux-both-{t}-p"] for t in (1,2)]
    b=[marking[f"plain-b-linux-both-{t}-p"] for t in (1,2)]
    pi=facts["B_linux_PI_161"]
    tail=facts["B_linux_wire_161"]
    require([(r["passed"],r["cpu"]) for r in e]==[(4,True),(3,True)],"E/Linux P admission differs")
    require(all(r["passed"]==6 and r["cpu"] for r in [*b,*pi]) and len(pi)==4,
            "B/Linux marked p99 or CPU admission differs")
    require([(r["strict"],r["potentially_strict"],r["excluded"],r["n"]) for r in tail]
            ==[(467,6,18,491),(469,4,18,491)],"B/Linux wire count differs")
    require(all(r["n"]==r["strict"]+r["potentially_strict"]+r["excluded"] for r in tail),"wire denominator")
    return dict(source_facts_sha256=sha(raw), complete=True, authority=False, old_rows_reopened=False,
                E_linux=dict(marking_p99_per_traversal=[r["passed"] for r in e],
                             six_per_traversal=6, admitted=False, wire="not measured in full I"),
                B_linux=dict(marking_p99_per_traversal=[r["passed"] for r in b],
                             PI_p99=sum(r["passed"] for r in pi), PI_CPU=sum(r["cpu"] for r in pi),
                             tails=tail, positive=True),
                limits="archived §178 summaries only, no historical packet decoding")


def example_linux(policy):
    """Construct all four marked blocks with variable same-owner distances and fixed tail IDs."""
    rows=[]
    for block,label in enumerate(ORDERS[0]):
        if label!="B":
            continue
        planned={}
        local=[]
        for op in range(12287,-1,-1):
            slot=OWNERS[op%271]
            k=planned.get(slot)
            planned[slot]=op
            start=1000+op*573005
            local.append(dict(block=block,id=op,slot=slot,generation=75001+slot,k=None if k is None else k-op,
                              scheduled=start,poll_ns=start+1000,reply=start+(10_000_000 if op<160 else 900_000)))
        rows.extend(reversed(local))
    witness={}
    tail=sorted(rows,key=lambda r:(r["reply"]-r["scheduled"],r["block"],r["id"]))[-491:]
    for n,r in enumerate(tail):
        key=r["block"],r["id"]
        poll=r["scheduled"]+r["k"]*573005+1000
        # The 10 ms scenario tail is long enough to place its successor, ACK and reply TX in order.
        if policy=="B" and n<467 and poll+5000<r["reply"]:
            witness[key]=dict(outstanding="previous_reply_data",relation="full",successor_id=r["id"]+r["k"],
                    carrier_range=[90,120],request_range=[95,116],prior_range=[10,20],ack_number=20,
                    clock=dict(write=[r["poll_ns"]+10]*2,prior_tx=[r["poll_ns"]-10]*2,
                       successor_tx=[poll+100]*2,ack=[poll+1000]*2,
                       reply_tx=[r["reply"]-1000]*2,decode=[r["reply"]]*2))
        elif policy=="B" and n<473:
            witness[key]=dict(outstanding="unresolved",relation="unknown",successor_id=None,
                    clock={k:None for k in CLOCK_ORDER})
        else:
            witness[key]=dict(outstanding="none")
    return rows,witness


def example_c1(policy, traversal=1):
    roster,reads=[],[]
    for b,label in enumerate(ORDERS[traversal-1]):
        if label!="B":
            continue
        for s in range(3):
            roster.append(dict(group=[b,s],reads=2,generation=75001+s))
            for idx in range(2):
                qualifying=idx==0
                ack=15_000_000
                tx=25_000_010 if policy=="B" else 15_000_010
                read=dict(key=[b,s,75001+s,idx],frames=[8,8] if qualifying else [0], layout="whole",
                          reported_eligible=qualifying,ciphertext=[0,20],calls=[],link=None)
                if qualifying:
                    read["link"]=dict(status="resolved",candidate=True,outstanding="standalone_window_update",
                        outstanding_frames=[8],op=OWNERS.index(s),prior_range=[0,15],ack_number=15,
                        clock={"window_write":[1,1],"window_tx":[2,2],"read":[100,100],
                               "write":[10,10],"ack":[ack,ack],"reply_tx":[tx,tx]})
                    if policy!="B":
                        read["calls"]=[dict(ok=True,clock=[200,200])]
                reads.append(read)
    return reads,roster,dict(capture_gaps=0,phase="measurement",map_sha256=MAP,tech_ok=True,leader_slot=2)


def scenario(out):
    rows,b_evidence=example_linux("B")
    e_rows,e_evidence=example_linux("E")
    fields=list(rows[0])
    payload=compact(fields,rows)
    with (out/"linux-rows.jsonl").open("xb") as file:
        file.write(payload)
    restored=unpack(payload,fields,49152)
    require(restored==rows==e_rows,"compact round trip")
    expanded=sum(1+len(json.dumps(r,separators=(",",":")).encode()) for r in rows)
    a_indices=[i for i,label in enumerate(ORDERS[0]) if label=="A"]
    b_indices=[i for i,label in enumerate(ORDERS[0]) if label=="B"]
    a_for_b=dict(zip(b_indices,a_indices,strict=True))
    control=[dict(row,block=a_for_b[row["block"]]) for row in rows]
    control_payload=compact(fields,control)
    with (out/"linux-control.jsonl").open("xb") as file:
        file.write(control_payload)
    control=unpack(control_payload,fields,49152)
    b=linux_position(control,restored,b_evidence,"B",ORDERS[0])
    e=linux_position(control,restored,e_evidence,"E",ORDERS[0])
    require(b["passed"] and e["passed"],"scenario Linux witness failed")
    emit(out/"linux-tail.json",{
        policy:[dict(block=k[0],id=k[1],witness=v) for k,v in sorted(ev.items())]
        for policy,ev in [("B",b_evidence),("E",e_evidence)]})
    inputs=[]
    c1={}
    for policy,t in product(("B","D","E"),(1,2)):
        reads,roster,observation=example_c1(policy,t)
        c1[f"{policy}-{t}"]=c1_arm(reads,roster,policy,t,observation)
        inputs.append(dict(policy=policy,traversal=t,reads=reads,roster=roster,observation=observation))
    require(all(v["passed"] for v in c1.values()),"scenario C1 witness failed")
    emit(out/"c1-joined-reads.json",inputs)
    return dict(scope="scripted normalized witness input", qualification=False,
                admissible_for_issue=False,
                linux={"B":b,"E":e}, c1=c1,
                local_encoding=dict(columns=fields,records=len(rows),compact_bytes=len(payload),
                    control_sha256=sha(control_payload),repeated_keys_bytes=expanded,sha256=sha(payload),
                    compact_fraction=len(payload)/expanded,
                    scope="normalized Linux GET clock rows only, excludes capture and temporary storage"))


def cli():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="action",required=True)
    p=sub.add_parser("draft")
    p.add_argument("out",type=Path)
    p.add_argument("--scope",default="od7-179-ack-draft-01")
    p=sub.add_parser("historical")
    p.add_argument("tables",type=Path)
    p.add_argument("out",type=Path)
    p=sub.add_parser("scenario")
    p.add_argument("out",type=Path)
    args=parser.parse_args()
    args.out.mkdir(exist_ok=False)
    try:
        if args.action=="draft":
            answer=draft(args.scope)
            with (args.out/"roster.csv").open("x",encoding="utf-8",newline="") as f:
                keys=("index","key","stage","cell","profile","traversal","order","samples","warmups","status","prereqs")
                w=csv.DictWriter(f,fieldnames=keys,extrasaction="ignore",lineterminator="\n")
                w.writeheader()
                w.writerows(dict(r,prereqs="|".join(r["prereqs"])) for r in answer["sequence"])
        elif args.action=="historical":
            answer=historical(args.tables)
        else:
            answer=scenario(args.out)
        emit(args.out/"result.json",answer)
    except (OSError,ValueError,TypeError,KeyError) as error:
        emit(args.out/"failed.json",dict(action=args.action,detail=str(error),qualification=False))
        raise
    print(args.action, args.out.name, "saved")


if __name__=="__main__":
    cli()
