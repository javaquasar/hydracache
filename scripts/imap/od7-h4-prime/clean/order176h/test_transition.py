"""Exercise the local transition without creating a stand registration or an issue."""
import argparse
from copy import deepcopy
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from order176h import transition as tr, gates as g
from order176e import stops
from order176d import matrix as m


def exercise(section, dest):
    files = ("transition.py", "gates.py", "accept_comparison.py", "independent_comparison.py", "dispatch.py", "test_transition.py")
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
        except (ValueError, KeyError, OSError, FileExistsError) as exc:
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
    for phase in ("aa","calibration"):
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
                      stage="aa",operations_per_block=1024,attempt_id="aa-1-original").items():
        reject("spec "+key,lambda:validate(request | dict(attempt=reg[0] | {key:v})))
    space = stops.space
    available = dict(ext4=384<<20,tmpfs=1536<<20,local=2560<<20,preflight=64<<20,
                     scratch=68<<20,evidence=424<<20)
    need = space(rows[g.NAMES[0]],env,available,0)
    m.same(need, available, "position budget")
    for volume in available:
        reject("short "+volume,lambda:space(rows[g.NAMES[0]],env,available|{volume:available[volume]-1},0))
    from order176h import dispatch
    import tempfile
    from types import SimpleNamespace
    full = prior + [prior[0] | dict(position=n, blocks_attempted=8) for n in g.NAMES]
    for i, n in enumerate(g.NAMES):
        m.need(g.decide(rows, full[:10+i])["next_position"] == n, "wrong next slot")
        failed = full[:10+i]+[full[10+i] | dict(technical_result="STOP")]
        m.need(g.decide(rows, failed)["reason"] == "technical-stop"
               and g.decide(rows, failed)["next_position"] is None, "technical stop")
    end = g.decide(rows, full)
    m.need(end["comparison_complete"] and end["next_position"] is None, "missing terminal")
    reject("fifth", lambda:g.decide(rows,full+[full[-1]]))
    reject("repeated", lambda:g.decide(rows,full[:11]+[full[10]]))
    reject("reversed", lambda:g.decide(rows,prior+[full[11]]))
    reject("old authority", lambda:g.decide(rows,prior[:2]))
    reject("absent history", lambda:g.decide(rows,prior[:7]+prior[8:]))
    wrong = deepcopy(prior)
    wrong[-1]["p99_ns"]["B"]["F0"]["sdk"] *= 2
    reject("one failed A/A", lambda:g.decide(rows, wrong))
    name = g.NAMES[0]
    for action in ("export", "cleanup-journal"):
        limit = env["budget"]["local_peak_bytes"] // 3
        packet = dict(session=adapter.build["session"], scope=tr.STAGE, area="attempts", key=name, action=action)
        packet.update(dict(byte_limit=limit) if action=="export" else dict(manifest_sha256="a"*64))
        def aux(p):
            return dispatch.auxiliary(p, action, name, adapter.build["session"], limit, "a"*64)
        aux(packet)
        for k, v in dict(key=g.NAMES[1], session="other", scope=tr.PARENT, area="builds",
                         action="other", unexpected=True).items():
            reject(action+" "+k,lambda:aux(packet|{k:v}))
    planned = validate(request)
    marker = planned["order176e_dispatch"]
    stamp = dict(position=name, marker=tr.ap.digest(marker), packet_sha256=tr.ap.digest(planned))
    answer = dict(attempt=planned["attempt"], scope=tr.STAGE, registration_sha256=planned["registration_sha256"],
                  build_receipt_sha256=planned["attempt"]["build_receipt_sha256"])
    journal = []
    for case in ("mkdir","passport","remote-command","reserve","spawn","lost","wrong","valid"):
        with tempfile.TemporaryDirectory(dir=section) as tmp:
            root = Path(tmp)
            (root/"reserved").mkdir()
            (root/"issued").mkdir()
            folder = root/"test"/name
            if case != "mkdir":
                folder.parent.mkdir()
            reserve = root/"reserved"/(name+".json")
            issued = root/"issued"/(name+".json")
            def write(path, value):
                if case == path.stem or case == "reserve" and path == reserve:
                    raise OSError("injected "+case)
                stops.durable(path, value)
            def transport():
                m.need(reserve.is_file() and not issued.exists(), "execution before reservation")
                if case == "spawn":
                    raise OSError("injected transport failure")
                body = answer if case != "wrong" else answer | dict(scope="unrelated")
                return SimpleNamespace(returncode=1 if case == "lost" else 0,
                                       stdout=b"" if case == "lost" else tr.ap.raw(body), stderr=b"")
            def send():
                return dispatch.record(folder,reserve,issued,stamp,dict(request=planned),transport,write)
            if case == "valid":
                m.need(send()==tr.ap.raw(answer), "transport failed")
            else:
                reject("dispatch "+case,send)
            m.need(reserve.exists()==(case in ("spawn","lost","wrong","valid")) and
                   issued.exists()==(case=="valid"), "false issue")
            if reserve.exists():
                reject("no retry "+case,send)
            journal.append(dict(case=case, reserved=reserve.exists(), confirmed=issued.exists()))
    m.need(not (section/"issued").exists() and not (section/tr.STAGE).exists(),"local test with live output")
    m.save(dest,dict(only_local=True,issued=0,accepted_parent=10,planned_slots=[s["slot"] for s in specs],
                     denied=denied,technical_stops=4,journal=journal,modeled_only_pass_checks=48,limits=need,
                     inputs=pins,protocol=adapter.protocol,
                     controller_sha256=tr.ap.hashlib.sha256(ctl.__controller_bytes__).hexdigest()))
    print("local only",len(denied),"denials, 4 technical stops and 8 journal cases, no issue",m.sha(dest))


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("section",type=Path)
    cli.add_argument("dest",type=Path)
    exercise(**vars(cli.parse_args()))
