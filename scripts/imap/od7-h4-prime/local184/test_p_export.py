"""Independent negative and preservation controls for the local native P export."""
from argparse import ArgumentParser
from copy import deepcopy
from pathlib import Path
import shutil

from p_export import BASE, block_peak, digest, manifest, need, package, read, reader, verify_package, write


def alter(path,modify):
    value = read(path)
    modify(value)
    path.unlink()
    write(path,value)


def native_reseal(directory):
    proof = directory/"manifest.json"
    files = read(proof)["files"]
    alter(proof,lambda data: data.update(files={k:digest(directory/k) for k in files}))


def exercises(build,writer,output):
    output.mkdir()
    outcomes = []
    original = build/"native-local-ok"
    registration = build/"build-receipt.json"
    positive = output/"accepted"
    captured = package(original,positive,registration,"local-no-issue",True)
    verify_package(positive,registration,"local-no-issue",True)
    bound = read(positive/"p-binding.json")
    retained = read(positive/"manifest.json")
    artifacts = manifest(positive)
    artifacts.pop("manifest.json")
    need(retained["files"]==artifacts,"export manifest")
    need((original/"evidence/run.json").read_bytes()==(positive/"evidence/run.json").read_bytes() and
         bound["run_sha256"]==digest(positive/"evidence/run.json") and
         bound["optimized_build_sha256"]==digest(registration),"changed native run or build")
    result = read(positive/"p-space.json")
    first,after,final = result["snapshots"]
    need(first["sample"]["logical_bytes"]["raw_per_slot"]==[0,0,0],"initial marker files must be empty")
    earlier = deepcopy(first["sample"])
    earlier["logical_bytes"].update(scratch=1<<40,raw_per_slot=[None,0,0])
    peak = block_peak(earlier,after["sample"],first=True)
    need(peak["persistent"]==(1<<40)+earlier["logical_bytes"]["evidence"],
         "initial storage peak lost")
    try:
        block_peak(earlier,after["sample"],first=False)
    except ValueError as error:
        need(str(error)=="three raw sizes","missing noninitial TSV refusal")
    else:
        raise ValueError("missing noninitial TSV accepted")
    primary = final["sample"]["logical_bytes"]
    raw = sum(primary["raw_per_slot"])
    free = dict(local=result["fresh_free"]["local"],
                temp=final["sample"]["free"]["diagnostic"]["available"],
                persistent=final["sample"]["free"]["scratch"]["available"])
    sizes = dict(raw=raw+primary["evidence"],temp=raw+primary["diagnostic"],
                 persistent=primary["evidence"]+primary["scratch"])
    # These are observed local test bytes. Exercise the arithmetic without
    # labelling the result as a calibration.
    forecast = reader.prior.budget("C1",sizes,free)
    floors = dict(local=forecast["required_local_bytes"],temp=forecast["required_temporary_bytes"],
                  persistent=forecast["required_persistent_bytes"])
    need(reader.prior.budget("C1",sizes,floors)["passed"],"exact free floor rejected")
    for volume,size in floors.items():
        below = dict(floors)
        below[volume] = size-1
        need(not reader.prior.budget("C1",sizes,below)["passed"],f"one-byte short {volume}")

    def check(source,case,expected,local=True):
        dst = output/case
        try:
            package(source,dst,registration,"local-no-issue",local)
        except ValueError as error:
            need(expected in str(error), f"{case}: different refusal {error}")
        else:
            raise ValueError(f"{case}: unexpectedly accepted")
        proof = read(dst/"receipt.json")
        need(proof["passed"] is False and proof["execution_authorized"] is False and
             (dst/"evidence/run.json").is_file() and (dst/"manifest.json").is_file(),
             "partial refusal was not retained")
        outcomes.append(dict(case=case,reason=proof["reason"],issued_gets=0))

    def mutate(case):
        changed = output/(case+"-input")
        shutil.copytree(original,changed)
        return changed

    check(build/"native-local-late","late_close","incomplete native TSV export")
    changed = mutate("lost-background")
    file = changed/"diag/h4-member-2.tsv"
    prior = file.read_bytes()
    need(b"index_done" in prior,"no background control")
    file.write_bytes(prior.replace(b"index_done",b"index_lost"))
    need(file.stat().st_size==len(prior),"background control must preserve length")
    check(changed,"lost-background","native TSV bytes or rows differ")
    changed = mutate("wrong-build")
    producer = changed/"evidence/p-producer.json"
    alter(producer,lambda data: data.update(fixture="0"*64))
    native_reseal(changed/"evidence")
    check(changed,"wrong-build","raw receipt producer differs")
    changed = mutate("edited-run")
    alter(changed/"evidence/run.json",lambda data: data.update(issued_gets=1))
    check(changed,"edited-run","native evidence manifest differs")
    changed = mutate("replaced-close-cpu")
    cpu = changed/"evidence/p-close-cpu-block-000.json"
    alter(cpu,lambda data: data["after"][0]["usage"]["Ok"].update(start_ticks=1))
    native_reseal(changed/"evidence")
    check(changed,"replaced-close-cpu","CPU counter incarnation")
    changed = mutate("lost-space")
    alter(changed/"evidence/p-storage-final.json",
          lambda data: data["sample"]["free"]["scratch"].update(available=64*(1<<20)-1))
    native_reseal(changed/"evidence")
    check(changed,"lost-space","volume below protected floor")
    check(original,"native-schedule-veto","raw receipt producer differs",local=False)
    for resign,numeric in ((False,False),(True,False),(True,True)):
        case = ("numeric-terminal-resealed" if numeric else
                "altered-terminal-resealed" if resign else "altered-terminal")
        changed = output/case
        shutil.copytree(positive,changed)
        alter(changed/"receipt.json",lambda data: data.update(
            {"passed":1,"execution_authorized":0} if numeric else {"execution_authorized":True}))
        if resign:
            files = manifest(changed)
            files.pop("manifest.json")
            alter(changed/"manifest.json",lambda data: data.update(files=files))
        try:
            verify_package(changed,registration,"local-no-issue",True)
        except ValueError as error:
            reason = "terminal summary differs" if resign else "manifest differs"
            need(reason in str(error),f"{case}: different refusal {error}")
            outcomes.append(dict(case=case,reason=str(error),issued_gets=0))
        else:
            raise ValueError(f"{case}: unexpectedly accepted")
    before = manifest(positive)
    try:
        package(original,positive,registration,"local-no-issue",True)
    except FileExistsError:
        pass
    else:
        raise ValueError("existing export root accepted")
    need(before==manifest(positive),"existing local export changed")
    writer_proof = read(writer/"verification.json")
    need(len(writer_proof["captures"])==4 and not writer_proof["execution_authorized"],"file gate controls absent")
    stopped = build/"refused-warmup-local/p-refused-warmup-000.json"
    warm = read(stopped)
    need(len(warm["warmup"]["phase"]["attempts"])==271 and
         len(warm["warmup"]["releases"])==len(warm["warmup"]["reaps"])==271 and
         warm["measurement_released"]==0 and
         "zero measurement releases, duplicate refusal" in
             (build/"local184_p_retained_warmup.log").read_text(encoding="utf-8"),
         "post-warmup refusal or repeat not verified")
    write(output/"verification.json",dict(local_export=captured,local_export_manifest=digest(positive/"manifest.json"),
        registration_sha256=digest(registration),writer_sha256=digest(writer/"verification.json"),
        rejected=outcomes,no_retry=True,issued_gets=0,p_admitted=False,stand_receipts=0,
        warmup_retained=dict(sha256=digest(stopped),warmup=271,measurement=0,retry_rejected=True),
        volume_boundary_controls=dict(initial_peak_retained=True,initial_absence_separate=True,
                                      noninitial_absence_rejected=True),
        forecast_arithmetic=dict(source="observed_local_export_bytes",sizes=sizes,
                                 test_floors=floors,one_byte_below_rejected=3,
                                 arithmetic_only=True,actual_calibration=False)))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--build",type=Path,required=True)
    parser.add_argument("--writer",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    args = parser.parse_args()
    args = [x.resolve() for x in (args.build,args.writer,args.output)]
    need(all(x.parent==BASE/"section-184/p" for x in args),"evidence path")
    exercises(*args)


if __name__=="__main__":
    main()
