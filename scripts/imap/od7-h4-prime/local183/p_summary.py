"""Freeze the offline P decisions and export compact tables beside the raw model."""
from argparse import ArgumentParser
import re
from pathlib import Path
from p_format import (
    CELLS, EVIDENCE, REGISTRATION, digest, emit, exact, fresh, load, need,
)
from p_reader import eligible_for_short_i, latency_gate, table, tick_gate


def freeze(matrix, out):
    rows = load(REGISTRATION)["positions"][:15]
    summary = load(matrix/"summaries.json")
    outcomes = load(matrix/"matrix.json")
    metrics = []
    statuses = []
    clock_positions = set()
    for r,s in zip(rows, summary,strict=True):
        exact([s["position"],s["registration_sha256"],s["source_kind"],s["joined"],s["coverage"]["measurements"],
              s["coverage"]["warmup"],s["coverage"]["blocks"],s["order"],s["stage"]],
              [r["key"],digest(REGISTRATION),"model",r["n_each_arm"],r["samples"],r["warmups"],len(r["order"]),
               r["order"],r["stage"]],"case position or coverage")
        details = load(matrix/r["key"]/"blocks-summary.json")
        need(len(details)==2*len(r["order"]),"missing warmup or measurement")
        for arm in "AB":
            expected = {k:sum(report["cpu"][role][k] for report in details
                          if report["phase"]=="measurement" and report["arm"]==arm for role in report["cpu"])
                        for k in ("window","drain","total","gate")}
            actual = {k:s["cpu"][arm][k] for k in expected}
            exact(actual,expected,"CPU from primary block summary")
        a,b = (s["cpu"][k] for k in "AB")
        full = r["stage"]=="P-full"
        suite = [(v["group"],v["clock"]) for v in s["metrics"]]
        need(len(suite)==6 and len(set(suite))==6,"p99 groups")
        for item, key in zip(s["metrics"],suite,strict=True):
            for arm in "ab":
                basis = item[f"count_{arm}"]
                exact(item[f"rank_{arm}"],(99*basis+99)//100,"rank arithmetic")
                if key[0]=="all":
                    exact(basis,r["n_each_arm"],"p99 input count")
            flag = latency_gate(item["p99_a_ns"],item["p99_b_ns"]) if full else None
            exact(item["gate"],flag,"p99 boundary arithmetic")
            metrics.append(dict(position=r["key"],cell=r["cell"],traversal=r["traversal"],stage=r["stage"],**item))
        decision=s["decision"]
        exact([decision["calibration_passed"],decision["execution_authorized"],decision["technical_valid"]],
              [not full,False,True],"scope of model decision")
        exact(decision["cpu_passed"],tick_gate(a["total"],b["total"]) if full else None,"CPU boundary decision")
        statuses.append(dict(position=r["key"],cell=r["cell"],stage=r["stage"],order=r["order"],
            read_ids=r["samples"],warmup_ids=r["warmups"],joined=s["joined"],
            a_window=a["window"],b_window=b["window"],a_drain=a["drain"],b_drain=b["drain"],
            a_close=a["gate"],b_close=b["gate"],a_combined=a["total"],b_combined=b["total"],
            cpu=decision["cpu_passed"],p99=decision["p99_passed"],passed=decision["position_passed"]))
        clock_positions.add((r["generator"],r["order"]))
    need(clock_positions=={(g,o) for g in ("Linux","C1") for o in ("ABBA","ABBABAAB","BAABABBA")},
         "missing generator or comparison order")
    for cell in CELLS:
        expected = [s for s in summary if s["stage"]=="P-full" and s["cell"]==cell]
        need(outcomes[cell]==dict(condition_met=True,execution_authorized=False)
             and eligible_for_short_i(rows,cell,expected),"two traversal condition")
        need(not eligible_for_short_i(rows,cell,list(reversed(expected))) and
             not eligible_for_short_i(rows,cell,expected[:1]), "one-sided or swapped full pair")
        mutated = [{**s,"cpu":{arm:{**v,"total":v["total"]+(9999 if j and arm=="B" else 0)}
                                   for arm,v in s["cpu"].items()}} for j,s in enumerate(expected)]
        need(not eligible_for_short_i(rows,cell,mutated),"forged positive CPU flag")
    testlog = EVIDENCE/"tests-03.log"
    log = testlog.read_text("utf8")
    tests, = re.findall(r"^Ran ([0-9]+) tests",log,re.M)
    need(re.search(r"^OK$",log,re.M) and int(tests)>0,"test suite did not pass")
    out.mkdir()
    table(out/"positions.csv",statuses)
    table(out/"p99.csv",metrics)
    emit(out/"verification.json",dict(source_kind="model",positions=len(summary),shorts=5,full=10,
         blocks=sum(s["coverage"]["blocks"] for s in summary),get_ids=sum(s["coverage"]["measurements"] for s in summary),
         warmup_ids=sum(s["coverage"]["warmup"] for s in summary),joined=sum(s["joined"] for s in summary),
         full_p99_checks=sum(v["gate"] is True for v in metrics),modular_tests=int(tests),mirrors=len(outcomes),
         matrix=digest(matrix/"summaries.json"),matrix_conditions_sha256=digest(matrix/"matrix.json"),
         testlog_sha256=digest(testlog),execution_authorized=False,production_gets=0,native_effect_measured=False))


if __name__=="__main__":
    cli=ArgumentParser(description=__doc__)
    cli.add_argument("--matrix",type=Path,required=True)
    cli.add_argument("--out",type=Path,required=True)
    args=cli.parse_args()
    freeze(args.matrix,fresh(args.out))
