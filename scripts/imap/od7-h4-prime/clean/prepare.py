"""Create a fully pinned §174 local preview. It cannot issue traffic or admit an external build."""
import argparse
import csv
from pathlib import Path
import bridge
import controller as ctl

need = ctl.need


def native_binding(folder, plan):
    expected = {}
    for stage in bridge.SUFFIX:
        for spec in bridge.specs(plan,stage):
            expected[spec["attempt_id"]]=spec
    checks={}
    for line in (folder/"SHA256SUMS").read_text("utf8").splitlines():
        sha,name=line.split("  ",1)
        path=folder/name
        need(path.resolve().is_relative_to(folder.resolve()) and name not in checks
             and ctl.file_sha(path)==sha, "mismatched native SHA-256")
        checks[name]=sha
    need("summary.json" in checks and "plan.json" in checks,"missing native index")
    native=ctl._read(folder/"summary.json")
    pinned=ctl._read(folder/"plan.json")
    ctl.validate_plan(pinned)
    for name,pin in pinned["sources"].items():
        need(ctl.file_sha(ctl.ROOT/name)==pin,"native source mismatch "+name)
    need(pinned["slots"]==plan["slots"] and pinned["protocol_sha256"]==plan["protocol_sha256"]
         and native["emitted_gets"]==0 and native["execution_authorized"] is False
         and native["qualification"] is False and native["negatives"]==4,"wrong native run")
    windows=0
    for registered in native["records"]:
        key=registered["row"]["attempt_id"]
        spec=expected.pop(key)
        ref_name=key+"/reference.json"
        need(checks.get(ref_name)==registered["reference_sha256"],"native reference hash")
        ref=ctl._read(folder/ref_name)
        need(ref["map_sha256"]==ctl.MAP and ref["leader_slot"]==2 and len(ref["owners"])==271
             and ref["quickack_variant"]==spec["quickack_variant"] and ref["build"]==native["build"]
             and len(ref["blocks"])==registered["windows"]==2*len(spec["order"]),"native identity")
        for i,b in enumerate(ref["blocks"]):
            s=b["dispatch"]
            arm=spec["order"][i//2]
            need(s["stage"]==spec["stage"] and s["label"]==arm and s["arm"]==spec["arm_"+arm.lower()]
                 and s["observation_sensors"]=="off" and not s["sdk_request_stages_observed"]
                 and not s["server_request_events_observed"] and s["namespace_isolated"] is False
                 and s["grid_cpus"]==["1","2","3"] and s["pacer_cpu"]==4 and
                 b["count"]==spec["operations_per_block" if i%2 else "warmup_operations"],
                 "different native window")
            windows+=1
    need(not expected and windows==native["checked_windows"]==416,"incomplete native validation")
    return dict(native_files=len(checks),windows=windows,matching_groups=native["matched_groups"],
                negative_controls=native["negatives"],native_summary_sha256=checks["summary.json"])


def prepare(out, scope="clean-174", native=None):
    if native is None:
        native=ctl.ROOT/"target/od7-pipeline-075/section-174/native/run-02"
    local=ctl._read(native/"summary.json")
    # Use a deliberately non-deployable local identity, never a borrowed §161 admission.
    build=dict(local_registration_only=True,binary_sha256=local["build"])
    plan=ctl.make_plan(scope,ctl.file_sha(bridge.PROTOCOL),
                       bridge.base.c.digest(bridge.base.c.json_bytes(build)),bridge.pins())
    tested=bridge.verify_bridge(plan,build)
    binding=native_binding(native,plan)
    initial=ctl.evaluate(plan,[])
    need(initial["effects"]==[] and not any(initial["comparison_complete"].values()),"premature effect")
    rows=plan["slots"]
    counts=dict(measured=sum(8*r["ops"] for r in rows),warmup=sum(8*r["warmup"] for r in rows))
    need(counts==dict(measured=2752512,warmup=196608),"wrong roster volume")
    receipt=dict(scope=scope,local_only=True,plan_sha256=plan["plan_sha256"],build=build,
                 bridge=tested, native=binding, possible_counts_excluding_calibration=counts,
                 issued_measurements=0, completed_aa_pairs=0, paired_effects=[],
                 calibration_validated=False, execution_authorized=False, qualification=False)
    out.mkdir(exist_ok=False)
    ctl._write(out/"plan.json",plan)
    ctl._write(out/"local.json",receipt)
    with (out/"roster.csv").open("x", encoding="utf8",newline="") as stream:
        writer=csv.writer(stream,lineterminator="\n")
        writer.writerow(["stage","scope","id","policy","mode","order","blocks","warmup_per_block",
                         "get_per_block","sensors","status"])
        for stage in bridge.SUFFIX:
            for r in bridge.specs(plan,stage):
                writer.writerow([stage,r["scope"],r["attempt_id"],r["quickack_variant"],
                                r["arm_a"]["generator"],r["order"],len(r["order"]),r["warmup_operations"],
                                r["operations_per_block"],r["sensors"],"unissued"])
    print(plan["plan_sha256"],binding,counts)


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out",type=Path)
    cli.add_argument("--scope",default="clean-174")
    cli.add_argument("--native",type=Path)
    args=cli.parse_args()
    prepare(args.out,args.scope,args.native)
