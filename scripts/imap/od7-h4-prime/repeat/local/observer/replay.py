"""Reproduce the §170 archive analysis. No native daemon or workload is started."""
from pathlib import Path
import argparse
import hashlib
import json
import subprocess
import sys
import tarfile

here=Path(__file__).resolve().parent
section=Path("target/od7-pipeline-075/section-170")
kit=Path("docs/testing/imap/0.75/od7-local-170")


def require(ok, label):
    if not ok:
        raise ValueError(label)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def check_registration():
    doc=read(kit/"registration.json")
    require(sha(here/"driver.py")==doc["runner_sha256"] and
            sha(kit/"PROTOCOL.md")==doc["protocol_sha256"],"registered protocol changed")
    for rel,pin in doc["dependencies"].items():
        require(sha(here.parent/rel)==pin,"runner dependency")
    for variant in ["obs01","obs02"]:
        b=section/"binaries"
        pin=read(b/(variant+".json"))
        package=b/(variant+".tar.gz")
        require(sha(package)==pin["archive_sha256"],"different executable archive")
        with tarfile.open(package) as t:
            require(set(t.getnames())==set(pin["files"]),"executable roster")
            for item in t:
                require(item.isfile() and hashlib.file_digest(t.extractfile(item),"sha256").hexdigest()==
                        pin["files"][item.name],"executable SHA-256")
        for spec in doc["cases"]+read(kit/"registration-cal-01.json")["cases"]:
            if spec["build"]==variant:
                require(sha(section/(variant+"-overlay.tar.gz"))==spec["overlay_sha256"] and
                        pin["files"]["target/release/hydracache-server"]==spec["server_sha256"] and
                        spec["harness_sha256"] in pin["files"].values(),"wrong build")
    cal=section/"calibration/cal-01.json"
    rec=read(cal)["receipt"]
    require(rec["registration_sha256"]==sha(kit/"registration-cal-01.json") and
            all(rec[k]==read(kit/"registration-cal-01.json")["cases"][0][k] for k in
                ("tag","build","order","harness_sha256","server_sha256","overlay_sha256")) and
            rec["runner_sha256"]==doc["runner_sha256"],"calibration binding")
    require(sha(section/"registration.json")==sha(kit/"registration.json"),"different full registration")
    sys.path.insert(0,str(here.parent))
    from audit.historical_schedule import verified_previous
    for order in ["ABBA","ABBABAAB","BAABABBA"]:
        ref,slots,_,_=verified_previous(section.parent/"section-161","off",order,
                                       "short" if len(order)==4 else "full")
        require(ref["leader_slot"]==doc["leader"] and ref["map_sha256"]==doc["map_sha256"] and
                len(slots)==(1024 if len(order)==4 else 12288),"reference schedule")


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out",type=Path,help="new output directory")
    args=cli.parse_args()
    require(sys.version_info>=(3,11),"Python 3.11 or newer")
    out=args.out.resolve()
    out.mkdir(exist_ok=False)
    check_registration()
    def run(script,*params):
        subprocess.run([sys.executable,"-B","-X","utf8",here/script,*params],check=True)
    results={}
    def equal(f,orig):
        digest=sha(out/f)
        require(digest==sha(orig),"different "+f)
        results[f]=digest
    runs=section/"runs"
    cal=section/"calibration"
    history=section.parent/"section-163"
    run("verify/check_controls.py","--runs",history/"runs","--registration",history/"registration-primary.json",
        "--historical","--output",out/"history.json")
    equal("history.json",section/"tester/history-with-ranks.json")
    history_doc=read(out/"history.json")
    count=0
    for row in history_doc["rows"]:
        for w in row["windows"]:
            require(set(w.pop("descriptive_window_ranks"))=={"all","slot_0","slot_1","slot_2"},"window ranks")
            count+=1
    require(count==24 and history_doc==read(section/"tester/history-04.json"),"original history fields")
    run("verify/check_controls.py","--runs",runs,"--registration",section/"registration.json",
        "--output",out/"controls.json")
    equal("controls.json",section/"independent-controls.json")
    run("verify/check_trace.py","--runs",cal,"--tag","cal-01","--mode","calibration",
        "--output",out/"trace.json")
    equal("trace.json",section/"tester/calibration-01.json")
    raw=read(out/"controls.json")
    refusal=read(kit/"admission.json")
    require(refusal["controls"]==results["controls.json"] and refusal["registered"]==
            sha(kit/"registration.json")==raw["registration_sha256"] and not refusal["accepted"]
            and refusal["complete_passes"]==raw["off_off_passed"]==raw["off_on_started"]==0 and
            all(r["status"]=="unissued" for r in raw["rows"][5:]) and
            refusal["archives"]=={r["tag"]:r["archive_sha256"] for r in raw["rows"][:5]},"admission")
    run("details.py","--runs",cal,"--tag","cal-01","--out",out/"details")
    for f in ["calibration.json","proofs.csv"]:
        equal("details/"+f,kit/f)
    for name in ["routes","ack"]:
        run(name+".py","--archive",cal/"cal-01.tar.gz","--details",out/"details","--output",out/(name+".json"))
        equal(name+".json",kit/(name+".json"))
    for name,files in [("summary",["windows.csv","positions.json"]),("curves",["common.json","queue.csv","overview.html"])]:
        run(name+".py","--runs",runs,"--controls",out/"controls.json","--out",out/name)
        for f in files:
            equal(name+"/"+f,kit/f)
    with (out/"replay.json").open("x",encoding="utf-8",newline="\n") as f:
        json.dump(results,f,indent=2,sort_keys=True)
        f.write("\n")
    print("Matching outputs",len(results),"OFF/ON gate closed")


if __name__=="__main__":
    main()
