"""Exercise the local transition without creating a stand registration or an issue."""
import argparse
from copy import deepcopy
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from order176g import transition as tr, gates as g
from order176e import stops
from order176d import matrix as m


def exercise(section, dest):
    files = ("transition.py", "gates.py", "accept_aa.py", "independent_aa.py", "test_transition.py")
    pins = {k: m.sha(tr.HERE / k) for k in files}
    adapter, ctl, specs, link, authority = tr.compose(section, g.HANDOFF, pins)
    old = section.parent / "section-176f"
    prior = g.history(section, link)
    rows = adapter.rows
    env = tr.envelope(link)
    denied = []

    def reject(label, fn):
        try:
            fn()
        except (ValueError, KeyError) as exc:
            denied.append(dict(case=label, reason=str(exc)))
        else:
            raise AssertionError("admitted " + label)

    reject("wrong transition SHA", lambda:tr.compose(section, "e"*64, pins))
    for k in ("map_sha256", "source", "build", "prior_stage", "prior_controller", "owner", "prior_seal"):
        reject(k, lambda:g.history(section,link | {k:"0"*64}))
    reject("reversed admitted order",lambda:g.history(section,link | dict(series=list(reversed(g.NAMES)))))
    for key in ("cleanup", "report", "archive", "marker"):
        wrong = deepcopy(link)
        wrong["evidence"][0][key] = ""
        reject("wrong "+key,lambda:g.history(section,wrong))
    for phase in ("comparison","calibration"):
        reject(phase, lambda:adapter.compose(phase, **env))
    reject("pending reply",lambda:g.verify_files([g.NAMES[0]+".json"], [], []))
    reject("missing issue",lambda:g.verify_files([], [g.NAMES[0]], []))
    reject("duplicate",lambda:g.verify_files([g.NAMES[0]+".json"], [g.NAMES[0]],
                                             [{"position":g.NAMES[0]}]*2))
    loc = old / "paired/section-176f/trial-01"
    reg = []
    for spec in specs:
        name = spec["attempt_id"]
        path = loc / "registration" / name / "reference.json"
        ref = m.read(path)
        m.check_reference(ref,rows[name],m.read(loc/"summary.json")["build"])
        reject("local reference "+name,lambda:ctl.e_reference(spec,ref))
        reg.append(spec | dict(reference_sha256=m.sha(path)))
    # These are inert in-memory validation inputs. No registration files or issue records are written.
    stage = dict(scope=tr.STAGE,protocol_sha256=adapter.protocol,budget=env["budget"],attempts=reg,qualified=False)
    request = dict(action="attempt",session=adapter.build["session"],build=adapter.build,
                   registration_sha256=tr.ap.digest(stage),attempt=reg[0],order176e_authority=authority,
                   scope=tr.STAGE,protocol_sha256=adapter.protocol,budget=env["budget"])
    def validate(packet):
        return g.validate_request(packet,adapter,ctl,stage,g.decide(rows,prior),authority)
    validate(request)
    for k,v in dict(action="export",session="other",scope=tr.PARENT,build={},registration_sha256="0"*64,
                    protocol_sha256=link["prior_protocol"],budget=stops.SHORT["budget"],order176e_authority={},
                    attempt=reg[1],unexpected=True).items():
        reject("request "+k,lambda:validate(request | {k:v}))
    for key,v in dict(order="BAABABBA",map_sha256="0"*64,slot=3,reference_sha256="1"*64,
                      stage="policy_comparison",operations_per_block=1024,attempt_id="comparison-1-original").items():
        reject("spec "+key,lambda:validate(request | dict(attempt=reg[0] | {key:v})))
    space = stops.space
    available = dict(ext4=384<<20,tmpfs=1536<<20,local=2560<<20,preflight=64<<20,
                     scratch=68<<20,evidence=424<<20)
    need = space(rows[g.NAMES[0]],env,available,0)
    m.same(need, available, "position budget")
    for volume in available:
        reject("short "+volume,lambda:space(rows[g.NAMES[0]],env,available|{volume:available[volume]-1},0))
    def case(name, passed=True):
        sample = {role:{clock:100 for clock in stops.CLOCKS} for role in stops.ROLES}
        b=deepcopy(sample)
        b["F0"]["sdk"] = 105 if passed else 106
        return prior[0] | dict(position=name, blocks_attempted=8, p99_ns={"A":sample,"B":b})
    full = prior+[case(n) for n in g.NAMES]
    for i, name in enumerate(g.NAMES):
        m.need(g.decide(rows,full[:2+i])["next_position"] == name, "wrong next slot")
    end=g.decide(rows,full)
    m.need(end["aa_passed"] and end["next_position"] is None and len(end["checks"])==48,"A/A cap")
    reject("ninth issue",lambda:g.decide(rows,full+[case(g.NAMES[0])]))
    reject("crossover",lambda:g.decide(rows,prior+[case("comparison-1-original")]))
    for i, name in enumerate(g.NAMES):
        stopped=g.decide(rows,full[:2+i]+[case(name) | dict(technical_result="STOP")])
        m.need(stopped["next_position"] is None and stopped["reason"]=="technical-stop","technical stop")
        resume=full[:2+i]+[case(name,False)]
        remaining=[s for s in g.NAMES[i+1:] if rows[s]["variant"]!=rows[name]["variant"]]
        for s in remaining:
            m.need(g.decide(rows,resume)["next_position"]==s,"wrong skip")
            resume.append(case(s))
        m.need(g.decide(rows,resume)["next_position"] is None,"resumed stopped order")
    m.need(g.decide(rows,prior+[case(n,False) for n in g.NAMES[:2]])["next_position"] is None,
           "both orders stopped")
    m.need(not (section/"issued").exists() and not (section/tr.STAGE).exists(),"local test with live output")
    m.save(dest,dict(only_local=True,issued=0,accepted_parent=2,planned_slots=[s["slot"] for s in specs],
                     denied=denied,technical_stops=8,per_order_stops=8,
                     modeled_only_pass_checks=48,limits=need,inputs=pins,protocol=adapter.protocol,
                     controller_sha256=tr.ap.hashlib.sha256(ctl.__controller_bytes__).hexdigest()))
    print("local only",len(denied),"denials, 8 technical + 8 per-order stops, no issue",m.sha(dest))


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("section",type=Path)
    cli.add_argument("dest",type=Path)
    exercise(**vars(cli.parse_args()))
