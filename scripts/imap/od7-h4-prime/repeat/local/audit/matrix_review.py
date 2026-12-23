"""Cross-check matrix dispositions, primary transfer metadata and physical runner logs."""
import argparse
from pathlib import Path
import collections,json,re
parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument("work",type=Path)
parser.add_argument("matrix",type=Path)
parser.add_argument("--result",required=True,type=Path)
args=parser.parse_args()
work=args.work
out=args.matrix
read=lambda p:json.loads(p.read_bytes())
x=read(out/"summary.json")
logged={}
for i in range(1,4):
 p=work/f"t-matrix-{i:02}.log"
 for line in p.read_text("utf8").splitlines():
  m=re.fullmatch(r"(t\d{2}-\S+) (\d+) (\d+)(?: (.*))?",line)
  if m:
   tag,rc,n,note=m.groups()
   assert tag not in logged
   logged[tag]=dict(exit_code=int(rc),bytes=int(n),log=p.name)
assert logged.keys()=={r["tag"]for r in x["rows"]}
totals=collections.Counter()
by_mask=collections.defaultdict(collections.Counter)
table=[]
for item in x["rows"]:
 tag=item["tag"]
 row=read(out/(tag+".json"))
 transport=read(work/"runs"/(tag+".json"))
 summary=logged[tag]
 assert row["archive_sha256"]==transport["sha256"]
 assert summary["exit_code"]==row["exit_code"]==transport["receipt"]["exit_code"] and summary["bytes"]==transport["bytes"]
 rec=by_mask[(item["mask"],item["mode"])]
 rec["issued"]+=1
 if row["status"]=="technical_stop":
  a=read(work/"tester"/(tag+"-partial-01.json"))
  for b in a["blocks"]:
   for phase,w in b["phases"].items():
    totals["successful_"+phase]+=w["successful"]
  rowstat={"tag":tag, "status":row["status"],"partial_blocks":row["native_verdict"]["attempted_blocks"]}
  rec["technical_stop"]+=1
 else:
  totals["completed"]+=1
  totals["successful_measurement"]+=row["measured"]
  totals["successful_warmup"]+=row["warmup"]
  ranks=[z for d in row["six_p99"].values()for z in d.values()]
  passed=sum(r["within_5_percent"] for r in ranks)
  rec.update(complete=1, p99_passed=passed, p99_checks=6, cpu_passed=int(row["cpu_within_20_percent"]))
  obs=collections.Counter()
  net=collections.Counter()
  for w in row["windows"]:
   obs.update(w["events"])
   net.update(w["sends"].get("counts",{}))
   assert not w["sends"].get("unmatched_starts",0) and not w["sends"].get("unmatched_terminals",0)
  totals.update(marker_checks=6,marker_p99_passed=passed,cpu_passed=int(row["cpu_within_20_percent"]),
                raw_server_rows=sum(obs.values()),complete_client_server_joins=sum(w["joins"]for w in row["windows"]),
                sent_events=sum(net.values()),server_marked_windows=sum(bool(w["events"])for w in row["windows"]))
  rowstat=dict(tag=tag,status=row["status"],p99_within=passed,cpu_within=row["cpu_within_20_percent"],
               cpu_ticks={k:sum(v.values())for k,v in row["cpu_ticks"].items()},
               raw_server_rows=sum(obs.values()),
               marked_windows=sum(bool(w["events"])for w in row["windows"]))
 table.append(dict(rowstat, **summary))
p=[]
for pair in x["comparisons"]:
 ranks=[r for arm in pair["arms"].values()for r in arm["p99"].values()]
 p.append(dict(mask=pair["mask"],reverse=pair["reverse"],within=sum(r["within_5_percent"] for r in ranks),
               checks=len(ranks),cpu_within=sum(r["cpu_upper_bound"]for r in pair["arms"].values())))
case=read(work/"tester/t12-server-legacy-server-audit-01.json")
part=case["windows"][-1]
assert part["successful"]==part["joins"]==4059 and sum(part["raw_events"].values())>0
result=dict(qualification=False, totals=totals, cases=table,
            by_mask_mode={f"{m}/{mode}":dict(t)for (m,mode),t in by_mask.items()},
            available_pairs=p, separate_stopped_server_window=part)
with args.result.open("x",encoding="utf-8")as f:
 json.dump(result,f,indent=2,sort_keys=True)
print(dict(totals))
for t in table:print(t)
print(p)
print(part)
