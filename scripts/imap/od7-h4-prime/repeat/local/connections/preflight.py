"""Validate the four native §165 schedules and run pre-load mutation controls."""
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import sys

from design import LAB, TAGS, BUILD, MAP, settings, binding, check, digest, read, deadline
from historical_schedule import check_reference, verified_previous


def rejects(test, label):
    try:
        test()
    except ValueError as exc:
        return dict(case=label, rejected=str(exc))
    raise ValueError("accepted altered input "+label)


def registered(d, protocol):
    reg = read(d/"registration.json")
    check(reg["build"] == BUILD and reg["map_sha256"] == MAP and not reg["qualification"] and
          not reg["replacement"] and reg["floor"] == 64*1024**2 and reg["leader"] == 2 and
          reg["term"] == 1 and reg["capacity"] == reg["warmup"] == 1024 and reg["measured"] == 12288
          and reg["mode"] == "legacy" and reg["mask"] == "off" and not reg["s2"] and reg["value_bytes"] == 128
          and reg["protocol_sha256"] == digest(protocol) and reg["overlay_sha256"] == digest(d/"conn01-overlay.tar.gz")
          and reg["runner_sha256"] == digest(LAB/"connections/driver.py") and reg["controller_sha256"] == digest(LAB/"run.py")
          and reg["writers_sha256"] == digest(LAB/"connections/writers.py")
          and reg["profiles_sha256"] == digest(LAB/"connections/design.py"), "protocol or reader drift")
    check(datetime.fromisoformat(reg["registered"]).tzinfo and [v["tag"] for v in reg["cases"]] == list(TAGS),
          "order or time")
    refs = {}
    locations = d/reg["folder"]
    for row in reg["cases"]:
        spec = settings(row["tag"])
        folder = locations/spec["profile"]
        ref = read(folder/"reference.json")
        key = digest(folder/"reference.json")
        check(row == dict(spec,reference_sha256=key) and ref["build"] ==
              dict(harness_sha256=reg["harness_sha256"],daemon_sha256=reg["server_sha256"]), "build or case mismatch")
        if key in refs:
            continue
        proof = binding(ref,d.parent/"section-161",spec)
        check(proof == read(folder/"schedule.json") and read(folder/"exit.json") == {"code":0}
              and read(folder/"launch.json")["env"]["HC_OD7_CONNECTIONS_PER_SLOT"] == str(spec["connections_per_slot"])
              and read(folder/"launch.json")["env"]["HC_OD7_RATE_PERCENT"] == str(spec["rate_percent"]),
              "reference registration mismatch")
        refs[key] = proof["windows"]
    check(len(refs) == 4 and len({r["actual"] for rows in refs.values() for r in rows}) == 64,
          "not four distinct schedules")
    return reg


def controls(root):
    d = root/"target/od7-pipeline-075/section-165"
    earlier = d.parent/"section-161"
    reg = registered(d,root/"docs/testing/imap/0.75/od7-local-165/PROTOCOL.md")
    failures = []
    for case in reg["cases"][:4]:
        folder = d/reg["folder"]/case["profile"]
        ref = read(folder/"reference.json")
        label = case["profile"]+"/"
        _,slots,_,_ = verified_previous(earlier,"off",case["order"],"full")
        binding(ref,earlier,case,slots)
        for test in ("rate","map","order","short","pin","slot","width","dispatch","policy","route"):
            bad = deepcopy(ref)
            stream = slots
            if test == "width":
                bad["connections_per_slot"] = 3-case["connections_per_slot"]
            elif test == "dispatch":
                bad["blocks"][12]["dispatch"]["connections_per_slot"] = 3-case["connections_per_slot"]
            elif test == "policy":
                bad["blocks"][9]["dispatch"]["lane_policy"] = "global"
            elif test == "route":
                bad["plans"]["block-001-measurement"]["ordered_endpoints_sha256"] = "0"*64
            elif test == "rate":
                bad["blocks"][1]["dispatch"]["rate"] += 0.00001
            elif test == "map":
                bad["owners"][0]["primary"] = (bad["owners"][0]["primary"]+1)%3
            elif test == "order":
                bad["blocks"][2],bad["blocks"][4] = bad["blocks"][4],bad["blocks"][2]
            elif test == "short":
                bad["blocks"][1]["count"] = 1024
            elif test == "pin":
                bad["plans"]["block-000-warmup"]["schedule_sha256"] = "0"*64
            elif test == "slot":
                stream = [dict(x) for x in slots]
                stream[12001]["endpoint"] = (stream[12001]["endpoint"]+1)%3
            failures.append(rejects(lambda:binding(bad,earlier,case,stream), label+test))
        failures.append(rejects(lambda:check_reference(ref,earlier,"off",case["order"],"full",slots),
                                label+"unmodified-reader-must-refuse"))
    for name in ("negative-missing","negative-0","negative-3","negative-half"):
        folder = d/reg["folder"]/name
        expected = b"connection diagnostic requires" if name.endswith("half") else b"HC_OD7_CONNECTIONS_PER_SLOT must be 1 or 2"
        check(read(folder/"exit.json") == {"code":101} and expected in (folder/"register.log").read_bytes(),
              "negative native preflight")
    check(deadline(12287)==7040511253, "changed last deadline")
    return dict(qualification=False, registration=digest(d/"registration.json"),
                native_negative=["undeclared","0","3","50%"], mutation_results=failures, profiles=4, windows=64)


if __name__ == "__main__":
    result = controls(Path.cwd())
    with Path(sys.argv[1]).open("x", encoding="utf-8", newline="\n") as f:
        json.dump(result,f,indent=2,sort_keys=True)
        f.write("\n")
    print("verified",result["profiles"],"profiles,",result["windows"],"windows, rejected",
          len(result["mutation_results"]),"changes and four invalid native inputs")
