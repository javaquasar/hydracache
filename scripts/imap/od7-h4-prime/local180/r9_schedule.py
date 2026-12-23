"""§180. Offline arithmetic for the proposed R9 design. Does not issue or qualify a probe."""
from collections import Counter
import csv
from itertools import permutations
import json
from pathlib import Path
import sys
from controls import need, write, ROOT

SECOND=1_000_000_000
BACKGROUND_WARM=2*SECOND
BACKGROUND_WINDOW=30*SECOND
STEP=2_500_000
LEAD=2_500_000_000
TIMEOUT=100_000_000
DIRECTIONS=tuple(permutations(range(3),2))
ROUNDS=1667
N=6*ROUNDS


def grid(step=STEP,lead=LEAD,timeout=TIMEOUT):
    need(all(type(v) is int and v>0 for v in (step,lead,timeout)), "positive integer time")
    span=(N-1)*step
    need(span>=BACKGROUND_WINDOW//2,"scheduled span under half a window")
    need(lead+span+timeout<BACKGROUND_WINDOW,"no room for final timeout")
    return dict(lead_ns=lead,step_ns=step,round_ns=6*step,last_start_ns=lead+span,
                planned_first_to_last_start_ns=span,timeout_ns=timeout,
                margin_after_last_timeout_ns=BACKGROUND_WINDOW-lead-span-timeout,
                theoretical_min_step_for_15s_start_span_ns=(BACKGROUND_WINDOW//2+N-2)//(N-1))


def rank(n):
    return (99*n+99)//100


def background(rate_milli):
    """Integer examples in milli-operations/s. Apply the initial 100,000 cap before rounding."""
    need(type(rate_milli) is int and rate_milli>0,"invalid background rate")
    initial=(32*rate_milli+999)//1_000
    need(initial<=100_000,"initial ceil exceeds 100000")
    # These examples avoid half-nanosecond ties. The target's own Window::slots is authoritative.
    def offset(i):
        return round(i*1_000*SECOND/rate_milli)
    end=BACKGROUND_WARM+BACKGROUND_WINDOW
    count=initial
    while count and offset(count-1)>=end:
        count-=1
    while offset(count)<end:
        count+=1
    need(0<count<=100_000, "rounded slots outside limit")
    return count


def design(out):
    spec=json.loads((ROOT/"docs/testing/imap/0.75/latency-budget.json").read_bytes())["rtt_method"]
    need(spec["min_samples"]==10000 and N>=spec["min_samples"] and spec["payload_bytes"]==64
         and spec["conditions"]==["idle","under_load"] and spec["statistic"]=="p99", "changed budget")
    out.mkdir()
    planned=grid()
    counts=Counter()
    with (out/"example-slots.csv").open("x", encoding="utf-8", newline="") as stream:
        writer=csv.writer(stream,lineterminator="\n")
        writer.writerow(["phase","ordinal","round","source","target","nominal_offset_ns"])
        for phase in spec["conditions"]:
            for i in range(N):
                pair=DIRECTIONS[i%6]
                counts[phase,*pair]+=1
                writer.writerow([phase,i,i//6,*pair,LEAD+i*STEP])
    need(len(counts)==12 and set(counts.values())=={1667},"unbalanced grid")
    examples=[]
    for rate in (1_000_000,3_124_999,3_125_000,3_125_001):
        try:
            k=background(rate)
            examples.append(dict(rate_milli_ops_per_second=rate,plan_slots=k,within_bound=True))
        except ValueError as exc:
            examples.append(dict(rate_milli_ops_per_second=rate,within_bound=False,reason=str(exc)))
    result=dict(scope="arithmetic proposal only",authorization=False,qualification=False,
        member_rtt_qualified=False,probes=0,issued_gets=0,proposed_schedule=planned,
        conditions=spec["conditions"],measurement_slots_per_phase=N,rank_per_phase=rank(N),
        directions_per_phase=len(DIRECTIONS),per_direction=ROUNDS,rank_per_direction=rank(ROUNDS),
        excluded_warmup_rounds_per_phase=2,planned_sample_bytes_per_phase=N*2*64,
        background_example_slots=examples,minimum_observed_overlap_ns=BACKGROUND_WINDOW//2,
        legacy_example_ns=(N-1)*500_000+450_000,requires_rt_validation=True)
    write(out/"result.json",result)
    print(result)


if __name__=="__main__":
    design(Path(sys.argv[1]))
