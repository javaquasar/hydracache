"""Generate a standalone, offline selector for the observed windows of §171."""
import argparse
import json
from pathlib import Path
from compare import rows
from receipts import read,check


def payload(cpu,flow):
    cases={r["tag"]:r for r in read(cpu/"cases.json") if r.get("blocks")}
    view={}
    for tag,c in sorted(cases.items()):
        qualified=c["status"]=="complete"
        view[tag]=dict(profile=c["profile"],code=tag[:3].upper(),status=c["status"],
                       cpu=c["cpu_all"] if qualified else None,ranks=c["p99_passes"] if qualified else None,
                       arm=c["order"],blocks={})
    for p in rows(cpu,"phases"):
        tag=p["tag"]
        block=view[tag]["blocks"].setdefault(p["block"],{})
        block[p["phase"]]=dict(
            ns=int(p["issue_ns"]),drain=int(p["drain_ns"]),peak=int(p["peak"]),
            total=int(p["admitted"]),late=int(p["late_replies"]),passed=p["complete"]=="1",
            rates={g:[[],[],[]] for g in ("regular","shifted")},cuts={},regions={g:[[],[],[]] for g in ("regular","shifted")})
    for r in rows(flow,"windows"):
        b=view[r["tag"]]["blocks"][r["block"]][r["phase"]]
        slot=int(r["slot"])
        if r["grid"].startswith("prefix_"):
            b["cuts"].setdefault(r["grid"][7:-2],[None]*3)[slot]=[int(r[k]) for k in
                ("start_count","reply_count","waiting_sdk_right")]
        elif r["grid"] in b["rates"]:
            b["rates"][r["grid"]][slot].append([int(r[k]) for k in
                ("begin_ns","end_ns","start_count","reply_count","waiting_sdk_left","waiting_sdk_right",
                 "busy_ns","longest_gap_ns")]+[int(r["gap_resistant"]=="True")])
    for r in rows(flow,"growth"):
        if r["criterion"]=="gap_resistant":
            b=view[r["tag"]]["blocks"][r["block"]][r["phase"]]
            b["regions"][r["grid"]][int(r["slot"])].append([int(r["begin_ns"]),int(r["end_ns"])])
    check(len(view)==29 and sum(len(c["blocks"]) for c in view.values())==123,"chart coverage")
    return view


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("cpu",type=Path)
    p.add_argument("flow",type=Path)
    p.add_argument("output",type=Path)
    a=p.parse_args()
    template=Path(__file__).with_name("viewer.html").read_text(encoding="utf-8")
    check(template.count("/*ROWS*/null")==1,"data insertion")
    data=json.dumps(payload(a.cpu,a.flow),ensure_ascii=False,separators=(",",":"),sort_keys=True)
    check("<" not in data,"unexpected HTML in data")
    with a.output.open("x",encoding="utf-8",newline="\n") as f:
        f.write(template.replace("/*ROWS*/null",data))
    print("local viewer",a.output.stat().st_size,"bytes")
