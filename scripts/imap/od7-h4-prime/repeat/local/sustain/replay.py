"""Recreate §171 solely from local files. No native programs or load launcher are used."""
from pathlib import Path
import argparse
import subprocess
import sys
from receipts import KIT, HERE, check, digest, read, emit


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out",type=Path,help="new output folder")
    args=parser.parse_args()
    check(sys.version_info>=(3,11),"Python 3.11 or newer")
    verify=read(KIT/"checks.json")
    for rel,pin in verify["reader_sources"].items():
        check(digest(HERE/rel)==pin,"source changed "+rel)
    for rel,pin in verify["dependencies"].items():
        check(digest(Path(rel))==pin,"dependency changed "+rel)
    out=args.out.resolve()
    out.mkdir(exist_ok=False)
    def run(script,*params):
        subprocess.run([sys.executable,"-B","-X","utf8",HERE/script,*params],check=True)
    for job in ("test_cpu.py","flow/test_flow.py","verify/test_metrics.py"):
        run(job,"-v")
    run("cpu.py","--out",out/"cpu")
    run("flow/replay.py","--out",out/"flow")
    run("verify/replay.py","--out",out/"verify")
    run("compare.py",out/"cpu",out/"verify",out/"compare-cpu.json")
    run("verify/compare_flow.py",out/"flow",out/"verify",out/"compare-flow.json")
    run("verify/negative_compare.py",out/"flow",out/"verify",out/"negative.json")
    run("flow/crosscheck.py",out/"flow/windows.csv",out/"compare-167.json")
    run("analysis.py",out/"cpu",out/"flow",out/"analysis")
    run("view.py",out/"cpu",out/"flow",out/"overview.html")
    record={f.relative_to(out).as_posix():digest(f) for f in sorted(out.rglob("*")) if f.is_file()}
    issues=sorted(k for k in set(record)|set(verify["results"]) if record.get(k)!=verify["results"].get(k))
    emit(out/"readback.json",dict(files=record,differences=issues))
    check(not issues,"different results "+str(issues))
    print("verified",len(record),"outputs, 0 differences")


if __name__=="__main__":
    main()
