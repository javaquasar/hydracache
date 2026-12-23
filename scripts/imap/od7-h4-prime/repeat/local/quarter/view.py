"""Generate a standalone, offline selector for the observed windows of §172."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"sustain"))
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
    check(sum(len(c["blocks"]) for c in view.values())==sum(c["blocks"] for c in cases.values()),"chart coverage")
    return view


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("results",type=Path)
    p.add_argument("output",type=Path)
    a=p.parse_args()
    template=Path(__file__).with_name("viewer.html").read_text(encoding="utf-8")
    check(template.count("/*ROWS*/null")==1,"data insertion")
    data=json.dumps(payload(a.results,a.results),ensure_ascii=False,separators=(",",":"),sort_keys=True)
    check("<" not in data,"unexpected HTML in data")
    summary=read(a.results/"cases.json")
    status={"unissued":"без запуска", "complete":"завершена", "capacity_stop":"исчерпаны места",
            "leader_mismatch":"другой лидер", "term_mismatch":"другой срок",
            "startup_stop":"отказ до прогрева", "technical_stop":"технический отказ",
            "timeout":"лимит контроллера","authority_disagreement":"нет согласия"}
    records=[]
    for c in summary:
        code=c["tag"][:3].upper()
        complete=c["status"]=="complete"
        state=status.get(c.get("controller"),status.get(c["status"],"проверить квитанцию"))
        accepted="да" if c["audit"]=="verified" else "нет" if complete else "—"
        peak=str(1024-c["measurement_headroom"]) if c.get("blocks") else "—"
        records.append([code,c["profile"],state,c.get("measurement_admitted","—"),peak,
                        str(c["p99_passes"])+"/6" if complete else "—",
                        ("да" if c["cpu_all"] else "нет") if complete else "—",accepted])
    head="".join("<tr>"+"".join("<td>"+str(x)+"</td>" for x in r)+"</tr>" for r in records)
    template=template.replace("<!--CENSUS-->",head)
    with a.output.open("x",encoding="utf-8",newline="\n") as f:
        f.write(template.replace("/*ROWS*/null",data))
    print("local viewer",a.output.stat().st_size,"bytes")
