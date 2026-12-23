"""Bind every booked position to an offline set of sealed archives and registrations."""
import csv
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
LAB = HERE.parent
sys.path.insert(0,str(LAB/"observer/verify"))
from check_controls import MAP, RATE, check, digest, load_archive, read, roster_binding

DOCS = Path("docs/testing/imap/0.75")
BASE = Path("target/od7-pipeline-075")
KIT = DOCS/"od7-local-171"
PINS = {
    163:"c9e3da0790b2bd7a1296c5a60c775b2f39cb2c80666ffb49549eebf8ac43d120",
    164:"05a2b089173c8413837aab4ad26063de8cb168d455a2ba917068e085ca2bd65a",
    165:"3f80d908b9c24c330878972c7f4d82c148065153ee0b6907afe39af11c413647",
    170:"7458f0e9ba38a621db91eb0ee0b0cb4061ec8e54890a4443ba7b5ab0aff16abb",
}
PLAN = "b467ce72f2753fb36c44a7b61f0f7843d194b371af9afd532122e08fe86958ec"
INPUT_HASH = "ba267acc265da02bff7acf5936802eaa8e743e8b81d4150b0382d758650eb4ff"
AFFINITY = dict(harness="0,5-7",members=["0,5-7"]*3,grid=["1","2","3"])
UNISSUED = {f"p0{n}-off-on" for n in range(5,9)}


def table(path,rows):
    check(rows and not path.exists(), "blank table or overwrite")
    fields=list(dict.fromkeys(k for row in rows for k in row))
    with path.open("x",encoding="utf-8",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=fields,lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def emit(path,obj):
    with path.open("x",encoding="utf-8",newline="\n") as f:
        json.dump(obj,f,ensure_ascii=False,sort_keys=True,allow_nan=False,indent=2)
        f.write("\n")


def validate_pin(path,meta):
    check(path.is_file() and not path.is_symlink() and path.stat().st_size==meta["bytes"]
          and digest(path)==meta["sha256"],"invalid archived input "+str(path))


def verify_inputs():
    document=KIT/"inputs.json"
    check(digest(document)==INPUT_HASH,"input roster changed")
    files=read(document)
    check(len(files)==137,"incomplete input roster")
    for name,pin in files.items():
        p=BASE/name
        check(p.resolve().is_relative_to(BASE.resolve()),"path outside archive")
        validate_pin(p,pin)
    for sec in PINS:
        base=BASE/f"section-{sec}"
        actual=set()
        for sub in ("runs","calibration"):
            actual.update(f.relative_to(BASE).as_posix() for f in (base/sub).glob("*")
                          if f.suffix in (".gz",".json"))
        expected={k for k in files if k.startswith((f"section-{sec}/runs/",f"section-{sec}/calibration/"))}
        check(expected==actual,"unexpected archive roster")
        check({p.name for p in base.glob("registration*.json")}==
              {Path(k).name for k in files if k.startswith(f"section-{sec}/registration")},"registration roster")
    return files


def binaries(folder, build, daemon, fixture, overlay):
    b=folder/"binaries"
    archive=b/(build+".tar.gz")
    info=read(b/(build+".json"))
    check(digest(archive)==info["archive_sha256"] and
          digest(folder/(build+"-overlay.tar.gz"))==overlay,"program or overlay pin")
    with tarfile.open(archive,mode="r|gz") as src:
        actual={}
        for f in src:
            check(f.isfile() and f.name not in actual,"non-file or repeated program")
            actual[f.name]=hashlib.file_digest(src.extractfile(f),"sha256").hexdigest()
    check(len(actual)==2 and actual==info["files"] and
          actual["target/release/hydracache-server"]==daemon and fixture in actual.values() and
          fixture!=daemon,"harness or daemon differs from registration")


def profile(tag,case):
    if tag.startswith("z"):
        return "Z-term" if case.get("term_control") else "Z-"+case["position"]
    if tag.startswith("u"):
        return "U"
    if tag.startswith("v"):
        return "V-probe" if case["probe"] else "V-plain"
    if tag.startswith("r"):
        return "R"+str(case["rate_percent"])
    if tag.startswith("c") and not tag.startswith("cal-"):
        return "C"+str(case["connections_per_slot"])
    return dict(baseline="P-base",off_off="P-off",off_on="P-on",smoke_on="CAL")[case["mode"]]


def catalog():
    verify_inputs()
    roster,seen,checked=set(),set(),set()
    for sec,digest0 in PINS.items():
        folder=BASE/f"section-{sec}"
        checks=DOCS/f"od7-local-{sec}"/"checks.json"
        check(digest(checks)==digest0,"prior receipt changed")
        accepted=read(checks)
        for reg in sorted(folder.glob("registration*.json")):
            pin=digest(reg)
            if sec==170:
                original=accepted["short" if "cal" in reg.name else "registered"]
            else:
                original=accepted["registration_sha256"][reg.name]
            check(original==pin,"registration changed")
            book=read(reg)
            check(book["leader"]==2 and book["map_sha256"]==MAP and book["qualification"] is False,
                  "leader, physical map or qualification changed")
            for case in book.get("cases",book.get("startup_cases",[])):
                tag=case["tag"]
                check(tag not in roster,"duplicate position")
                roster.add(tag)
                group=profile(tag,case)
                startup=group.startswith("Z-")
                cal=group=="CAL"
                data=folder/("calibration" if cal else "runs")
                fields={key:case.get(key,book.get(key)) for key in
                        ("build","server_sha256","harness_sha256","overlay_sha256")}
                attest=(folder,*fields.values())
                if attest not in checked:
                    binaries(*attest)
                    checked.add(attest)
                meta=dict(section=sec,tag=tag,profile=group,registration=reg.name,registration_sha256=pin,
                          registered=book["registered"],order=case.get("order",""),**fields)
                rate=case.get("rate",book.get("rate",book.get("hz")))
                width=case.get("connections_per_slot",1)
                if not startup:
                    check(rate==RATE*case.get("rate_percent",100)/100 or
                          abs(rate-RATE*case.get("rate_percent",100)/100)<1e-10,"unregistered rate")
                meta.update(nominal_get_s=None if startup else rate,connections=None if startup else width,
                            expected_leader=2,planned_blocks=0 if startup else len(case["order"]),
                            observation="startup" if startup else "scheduler" if case.get("probe") else
                            "B only" if group in ("P-on","CAL") else "OFF" if group=="P-off" else "no observer")
                file=load_archive(data,tag)
                if file is None:
                    check(tag in UNISSUED,"missing required position")
                    meta.update(status="unissued")
                    yield meta,None
                    continue
                seen.add(tag)
                archive,docs,hashes,_=file
                stamp=docs["receipt.json"]
                check(tag==stamp["tag"] and tag not in UNISSUED and
                      stamp["runner_sha256"]==book["runner_sha256"]==hashes["runner.py.txt"]
                      and all(stamp[k]==v for k,v in fields.items()),"wrong program or case "+tag)
                if sec==170:
                    check(archive==(accepted["calibration_archive"] if cal else accepted["full_archives"][tag])
                          and stamp["observer"]==case["mode"],"§170 archive binding")
                else:
                    row,=[r for r in accepted["trials"] if r["tag"]==tag]
                    check(archive==row["sha256"],"prior trial hash")
                if sec!=163:
                    check(stamp["registration_sha256"]==pin,"registration link")
                check(datetime.fromisoformat(book["registered"])<=datetime.fromisoformat(stamp["started"])<=
                      datetime.fromisoformat(stamp["finished"]) and not stamp["qualification"] and
                      stamp["scope"]=="local_loopback" and stamp["min_space"]>=64*1024**2,"chronology or scope")
                ref=docs["reference.json"]
                check(ref["build"]==dict(daemon_sha256=fields["server_sha256"],harness_sha256=fields["harness_sha256"])
                      and ref["cpu"]==AFFINITY and ref["map_sha256"]==MAP and ref["leader_slot"]==2,
                      "registered runtime profile")
                start=docs["evidence/owners-initial.json"]
                initial=start["observation"]["Ok"]
                leader,term=initial["leader_slot"],initial["placement"]["leader"]["term"]
                check(start["runtime"]=={"Ok":AFFINITY},"actual CPU placement")
                meta.update(archive_sha256=archive,started=stamp["started"],finished=stamp["finished"],
                            direct_registration_link=sec!=163,observed_leader=leader,term=term,
                            grid_cpu="1/2/3",background_cpu="0,5-7",placement_receipts=stamp["placement_handshakes"],
                            native_exit=stamp["native_exit"],map_matches=start["map_sha256"]==MAP,
                            actual_map_sha256=start["map_sha256"])
                verdict=docs["evidence/verdict.json"]
                if startup:
                    check(stamp["barrier"] and stamp["shape"]=="startup" and not verdict["attempted_blocks"]
                          and "evidence/run.json" not in docs and
                          stamp["delays"]==",".join(map(str,case["delays_ms"])),"startup has load or wrong delay")
                    meta.update(status="injected_refusal" if case.get("term_control") else
                                "startup_ok" if verdict["passed"] else "startup_refused",delays=stamp["delays"])
                    yield meta,None
                    continue
                cfg=docs["config.json"]
                check(not stamp["barrier"] and stamp["mode"]=="legacy" and stamp["mask"]=="off"
                      and cfg["order"]==stamp["order"]==case["order"] and
                      cfg["control"]["pacer_cpu"]==4 and cfg["arm_a"]==cfg["arm_b"]==dict(generator="linux",marked=False)
                      and cfg["observation_sensors"]=="off" and cfg["quickack_variant"]=="E"
                      and cfg["network"]==dict(kind="local_loopback") and
                      ("control/scheduler-163.json" in hashes)==case.get("probe",False),"wrong schedule or sensors")
                meta.update(generator="linux",pacer_cpu=4,policy="E",legacy_sensors=stamp["mask"],
                            warmup=cfg["warmup_operations"],planned_per_block=cfg["operations_per_block"])
                if tag=="p04-off-off":
                    check(leader==0 and term==1 and not start["passed"] and not verdict["attempted_blocks"] and
                          "evidence/run.json" not in docs and not any(k.startswith("evidence/block-") for k in docs),
                          "leader refusal was issued as a measurement")
                    meta.update(status="leader_mismatch")
                    yield meta,None
                    continue
                check(leader==2 and term==1 and start["passed"] and meta["map_matches"] and
                      start["reference_sha256"]==hashes["reference.json"] and
                      initial["owners"]==ref["owners"],"wrong actual map")
                run=docs["evidence/run.json"]
                roster_binding(run,docs,True)
                check(run["map_sha256"]==MAP and run["reference_sha256"]==hashes["reference.json"]
                      and run["order"]==meta["order"] and run["clk_tck"]==100 and
                      run["network_kind"]=="local_loopback" and run["kind"]=="owner_get" and
                      run["payload_bytes"]==128 and run["partitions"]==271 and
                      run["paced_in_flight_limit"]==1024 and run["observation_sensors"]=="off" and
                      run["quickack_variant"]=="E" and run["rate"]==rate and
                      run["warmup_operations"]==meta["warmup"]==(271 if cal else 1024) and
                      run["operations_per_block"]==meta["planned_per_block"]==(1024 if cal else 12288) and
                      run.get("connections_per_slot",1)==ref.get("connections_per_slot",1)==width
                      and stamp["placement_handshakes"]==2,"wrong executed profile")
                for name,owner in docs.items():
                    if name.startswith("evidence/owners-") and name!="evidence/owners-reference.json":
                        observed=owner["observation"]["Ok"]
                        check(owner["passed"] and owner["runtime"]=={"Ok":AFFINITY} and
                              owner["map_sha256"]==MAP and observed["owners"]==ref["owners"] and
                              observed["leader_slot"]==2 and observed["placement"]["leader"]["term"]==term,
                              "changed roles or placement")
                plan=docs["evidence/plan.json"]
                fingerprint=hashlib.sha256(json.dumps(plan,separators=(",",":")).encode()).hexdigest()
                check((cal or fingerprint==PLAN) and len(plan["slots"])==meta["planned_per_block"],
                      "request plan mismatch")
                meta.update(plan_sha256=fingerprint,actual_rate=run["rate"],clock_hz=run["clk_tck"],
                            status="calibration" if cal else "complete" if verdict["passed"] else "capacity_stop")
                yield meta,docs
    check((len(checked),len(roster),len(seen),roster-seen)==(8,51,47,UNISSUED),"unexpected registered set")
