"""An independent integer readout for controller audits. No SDK, timers or launch path."""
from collections import Counter
import hashlib

CLOCKS = ("schedule","sdk")
GROUPS = ("all","F0","F1")
ROLES = ("generator","F0","F1","L2")
EDGES = ("before","window_end","after")
KIND = dict(schedule="reply_from_schedule",sdk="reply_from_sdk")
NATIVE = dict(all="all",F0="follower_slot_0",F1="follower_slot_1")
RATE = 1745185762579507
ROUTE_SHA = "12c821403e0a9a0573d1dee714ddbec726c92e9d091239ef30979589fa3afccd"


def need(ok,message):
    if not ok:
        raise ValueError(message)


def uint(number):
    return type(number) is int and number >= 0


def rank(n):
    need(uint(n) and n>0,"empty group")
    return n-n//100


def within(left,right):
    need(all(uint(x) and x for x in (left,right)),"non-positive p99")
    return abs(right-left)*20 <= left


def cpu_limit(left,right):
    need(uint(left) and uint(right),"invalid tick count")
    return left>32 and (right+32)*5 <= (left-32)*6


def cpu_deltas(resources, prior=None):
    """Process deltas only. Per-thread counters would double count the reactors."""
    need(all(len(resources[e])==4 for e in EDGES),"incomplete CPU roster")
    result={}
    for i,role in enumerate(ROLES):
        frames=[resources[e][i] for e in EDGES]
        samples=[x["usage"]["Ok"] for x in frames]
        process=frames[0]["process"]
        pid=process["pid"]
        start=samples[0]["start_ticks"]
        need(uint(pid) and pid and uint(start) and start,"process identity")
        need(all(s["process"]==process and u["start_ticks"]==start
                 for s,u in zip(frames,samples,strict=True)),"PID reused")
        costs = [s[key] for s in frames for key in ("read_begin_mono_ns","read_end_mono_ns")]
        need(all(map(uint,costs)) and costs==sorted(costs),"process clock")
        if prior is not None and role in prior:
            prev,values=prior[role]
            need(prev["process"]==process and prev["read_end_mono_ns"]<=costs[0]
                 and values["start_ticks"]==start,"replaced process between phases")
        parts=Counter()
        for field in ("user_ticks","system_ticks"):
            a,b,c=(v[field] for v in samples)
            need(all(map(uint,(a,b,c))) and a<=b<=c,"CPU counter regression")
            if prior is not None and role in prior:
                need(prior[role][1][field]<=a,"counter decrease between phases")
            parts.update(window=b-a,combined=c-a,drain=c-b)
        if prior is not None:
            prior[role]=(frames[-1],samples[-1])
        result[role]=dict(parts)
    need(len({p["process"]["pid"] for p in resources["before"]})==4,"shared PID")
    return result


class Arm:
    def __init__(self):
        self.values={g+"/"+c:[] for g in GROUPS for c in CLOCKS}
        self.cpu={role:Counter() for role in ROLES}

    def add(self, phase, size, value_hash, owners, prior=None):
        data=phase["phase"]
        need(data["planned"]==len(data["attempts"])==size and data.get("first_failure_id") is None
             and phase.get("stop_reason") is None and phase.get("passed") is True,"partial phase")
        for i,req in enumerate(data["attempts"]):
            s=req["owner_slot"]
            need(uint(req["id"]) and req["id"]==i and uint(s) and s in range(3)
                 and req["endpoint_slot"]==s and s==owners[i%271],"owner, endpoint or ID")
            primary=req["primary"]
            need(req["issue"] is None and primary["issue"] is None and req.get("restore") is None
                 and req["observed_value_sha256"]==value_hash,"GET failed or wrong Value")
            scheduled,release,start,reply,end=(req["scheduled_ns"],req["released_ns"],
                        primary["start_ns"],primary["reply_ns"],req["done_ns"])
            need(uint(scheduled) and uint(release) and uint(start) and uint(reply) and uint(end)
                 and scheduled<=release<=start<reply<=end,"invalid primary time")
            for group in (("all",ROLES[s+1]) if s!=2 else ("all",)):
                self.values[group+"/schedule"].append(reply-scheduled)
                self.values[group+"/sdk"].append(reply-start)
        ticks=cpu_deltas(phase["resources"],prior)
        for role,entry in ticks.items():
            self.cpu[role].update(entry)
        return ticks

    def summary(self):
        combined=sum(v["combined"] for v in self.cpu.values())
        window=sum(v["window"] for v in self.cpu.values())
        return dict(n=len(self.values["all/sdk"]),
                    p99={label:sorted(series)[rank(len(series))-1] for label,series in self.values.items()},
                    counts={label:len(series) for label,series in self.values.items()},
                    by_role={r:dict(cost) for r,cost in self.cpu.items()},
                    window=window,drain=combined-window,combined=combined)
