"""Reproduce the two ordered short prefixes on §185 format data, never on a stand."""
import argparse
from hashlib import sha256
from pathlib import Path
import shutil

from proof import PREV, positions, equal, need, read, encode, digest, c1_readback as c1
from controller import written, finish
import p_readback as p
import p_forecast as model

P_PIN = "a0b2937da2fb2247943da1ac081f1117750e40d19fc77c60becb6b4f34af9470"
C_PIN = "2a2eed22653d99df43ba3c4ac0573a9b8a1619e255b981a9437460208aec1856"
FLOOR = 64 << 20


def local_capacity(snapshot, demand):
    """Add simultaneous role requirements on the same filesystem; no live space grant."""
    available = {r for fs in snapshot["volumes"] for r in fs["roles"]}
    if snapshot["memory"] is None or available != set(demand):
        return dict(scope="projection_unavailable", execution_authorized=False,
                    missing_roles=sorted(set(demand)-available), missing_memory=snapshot["memory"] is None,
                    volumes=None)
    charges = []
    used = []
    for fs in snapshot["volumes"]:
        roles = sorted(fs["roles"])
        used.extend(roles)
        total = sum(demand[r] for r in roles)
        # The persistent projection includes both drain and floor. Leave the floor
        # on other devices too, even when the roles share a mount.
        if "persistent" not in roles:
            total += FLOOR
        charges.append(dict(roles=roles, required=total, observed=fs["available_bytes"],
                            missing=max(0,total-fs["available_bytes"])))
    equal(sorted(used), sorted(demand), "filesystem role coverage")
    return dict(volumes=charges, memory_observed=snapshot["memory"]["available_bytes"],
                memory_required=demand["temporary"], scope="example_peaks_local_samples_only",
                execution_authorized=False)


def recheck(root, pins):
    for name,pin in pins.items():
        equal(digest(root/name),pin,"earlier prefix changed")


def publish(root, name, value, pins):
    recheck(root,pins)
    pin = sha256(encode(value)+b"\n").hexdigest()
    written(root/name,value)
    pins[name] = pin
    recheck(root,pins)


def p_steps(root, registered, saved):
    source = PREV / "p/forecast-controls-01/short-only"
    doc = read(source/"campaign-input.json", P_PIN)
    plans, entries, build = p.specs()
    equal(entries[:5], [{k:r[k] for k in entries[0]} for r in registered], "short order")
    equal(sorted(doc["position_inputs"]), sorted(r["position"] for r in registered), "short inputs")
    results = []
    pins = {}
    for step, row in enumerate(registered):
        recheck(root,saved)
        key = row["position"]
        folder = source/key
        equal(digest(folder/"position-input.json"), doc["position_inputs"][key], "short index")
        result, phases, gates, pin = p.read_one(folder,plans[step],entries[step],build,True)
        equal([pin,result["decision"]["calibration_passed"],len(phases),result["joined"]],
              [doc["position_inputs"][key],True,8,2048],"P short readback")
        results.append(dict(result,source_index_sha256=pin))
        pins[key] = digest(folder/"manifest.json")
        for prior, sealed in pins.items():
            current = source/prior
            equal(digest(current/"manifest.json"),sealed,"prior short replaced")
            files = p.native.manifest(current)
            files.pop("manifest.json")
            equal(files,read(current/"manifest.json")["files"],"prior short changed")
        publish(root,f"P-{step+1}.json",dict(scope=doc["scope"], manifests=pins, results=results),saved)
    equal(digest(source/"campaign-input.json"),P_PIN,"changed five inputs")
    base = PREV/"p/forecast-controls-01"
    sample = model.width_checked(base/"storage-positive.json",
            "1650675b6420994ce7a4a11560e778a8669cc350fb5f44bd22525377b688ba51",
            [r["position"] for r in entries[5:]], p.FIXTURE_SCOPE)
    by_cell = {x["cell"]:x for x in results}
    recheck(root,saved)
    predictions = [model.forecast(row,by_cell[plan["cell"]],sample["positions"][row["position"]],
                                  sample["fixture_evaluation_unix_ns"],True)
                   for row,plan in zip(entries[5:],plans[5:],strict=True)]
    original = read(base/"exact-boundary/forecast.json",
                    "ee6e5bc69f34e6d5f3df16f55a7fd6fb293d25de3a6d33bf30c06d130c5d2b06")
    equal(predictions,original["positions"],"P projections")
    publish(root,"p-projections.json",predictions,saved)
    return predictions


def c1_steps(root, registered, saved):
    folder = PREV / "c1/bundle-01"
    manifest = read(folder/"manifest.json",C_PIN)
    for count in (1,2):
        recheck(root,saved)
        dest = root/f"c1-input-{count}"
        dest.mkdir()
        records = manifest["positions"][:count]
        equal([r["position"] for r in records], [r["position"] for r in registered[:count]],"C1 order")
        names = {path for rec in records for path in (rec["run"],rec["observations"],*rec["blocks"])}
        for path in names:
            target = dest/path
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(folder/path,target)
        updated = dict(manifest,positions=records,files={n:manifest["files"][n] for n in names})
        written(dest/"manifest.json",updated)
        receipt = c1.analyze(dest,sha256(encode(updated)+b"\n").hexdigest())
        equal([receipt["scope"],receipt["state"],receipt["phase_count"],receipt["forecast"] is not None,
               receipt["aa"],receipt["execution_authorized"]],
              ["format_fixture","incomplete",count*8,count==2,[],False],"C1 prefix")
        publish(root,f"C1-{count}.json",receipt,saved)
    return receipt["forecast"]


def replay(root,trial,pin):
    finish(trial,pin)
    ledger = read(trial/"ledger.json",pin)
    root.mkdir()
    rows,_ = positions()
    saved = {}
    predictions = p_steps(root, rows[:5],saved)
    values = c1_steps(root, rows[5:],saved)
    recheck(root,saved)
    chains = {"P":None,"C1":None}
    links = []
    for row,seal in zip(rows,ledger["links"],strict=True):
        branch,number = row["kind"],int(row["branch_ordinal"])
        equal([row["position"],row["specification"]],[seal["position"],seal["specification"]],"bound spec")
        name = f"{branch}-{number}.json"
        data = read(root/name,saved[name])
        result = dict(position=row["position"],branch=branch,observed_refusal_seal=seal["seal"],
                      fixture_receipt=saved[name], prior_prefix=chains[branch], prefix=number,
                      phases=8*number, forecast_ready_on_fixture=number==(5 if branch=="P" else 2),
                      real_calibration=False)
        if branch=="P":
            equal(len(data["results"]),number,"P cumulative count")
        else:
            equal(len(data["positions"]),number,"C1 cumulative count")
        chains[branch] = sha256(encode(result)).hexdigest()
        links.append(dict(result,chain=chains[branch]))
    charges = []
    for item in predictions:
        b = item["budget"]
        demand = dict(temporary=b["required_temporary_bytes"], persistent=b["required_persistent_bytes"],
                      evidence=b["required_local_bytes"])
        charges.append((item["short_position"], item["position"],demand))
    charges.append((rows[-1]["position"], "C1-forecast", dict(temporary=values["scratch"]+(512<<20),
                    persistent=values["persistent"]+values["protected_bytes"]+values["drain_reserved_bytes"],
                    evidence=values["local_peak"])))
    capacities = []
    for short, target, demand in charges:
        link, = [l for l in ledger["links"] if l["position"]==short]
        folder = trial/"attempts"/link["attempt"]
        seal = read(trial/"seals"/(link["attempt"]+".json"), link["seal"])
        obs = read(folder/"observations/report.json",seal["files"]["observations/report.json"][0])
        last = obs["checkpoints"]["recheck"]
        capacities.append(dict(local_capacity(last,demand),short=short,projection=target))
    summary = dict(prefixes=links, projections=capacities, ledger_sha256=pin,
                   p_fixture_projections=len(predictions),c1_fixture_phases=16,issued_gets=0,
                   execution_authorized=False,fresh_stand_storage=False,real_calibrations=0)
    recheck(root,saved)
    written(root/"prefix-pins.json",saved)
    written(root/"summary.json",summary)
    recheck(root,saved)
    print(len(links),len(capacities),digest(root/"summary.json"))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("out",type=Path)
    cli.add_argument("trial",type=Path)
    cli.add_argument("pin")
    args = cli.parse_args()
    replay(args.out,args.trial,args.pin)
