"""Produce a labeled, v2-shaped format fixture from the sealed §183 C1 controls."""
from argparse import ArgumentParser
from collections import Counter
import gzip
from hashlib import sha256
import io
from pathlib import Path

import c1_readback as c

SOURCE = c.ROOT / "section-183/c1"
SCOPE = "format_fixture"
SCENARIOS = {
    "full": ("full-02", "3675dce6c5a4078a6a38ebfeb625ae94f007400566e72d0323f9e7dc9b09acb9"),
    "forecast_free": ("forecast_free-02", "a576144bff2700296cb0e60eb436e8089457b1f9f09e45a491d9b7b98894c435"),
    "aa_failure": ("aa_failure-02", "825bf640829392f2751099700718f7d5807d5509e710329c5a3ba226d60397a4"),
    "before_warmup": ("before_warmup-03", "a6971acce0e110fb9777c64a3ee024853810e3084cf4884d9986d02df5cfaf9c"),
    "between_phases": ("between-03", "cfcb0ce2cb6b08feac2d89dd7ce66235d2e44b2d5a8fea1bfeccd079270a059c"),
    "first_id_preparation": ("first_id_preparation-03", "8d9c8da48b0b014d705d1a48c819e70736c2904fe32ba1e2fc4bf54eb169b18d"),
}
CLUSTER = sha256(b"local185 C1 format fixture").hexdigest()
IDENTITIES = [dict(slot=i,endpoint_sha256=endpoint,cluster_sha256=CLUSTER,
                   connection_generation=75001+i,protocol_generation=6)
              for i,endpoint in enumerate(c.native.NATIVE_ENDPOINTS)]


def unpack(root, member):
    rel = member["file"]
    path = root / rel
    c.require(path.resolve().is_relative_to(root.resolve()) and not path.is_symlink(), "unsafe §183 model path")
    packed = path.read_bytes()
    c.expect([len(packed),sha256(packed).hexdigest()],
             [member["gzip_bytes"],member["gzip_sha256"]],"§183 packed input")
    c.require(0 < member["raw_bytes"] <= c.CAP,"§183 cap")
    with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
        raw = stream.read(member["raw_bytes"]+1)
    c.expect([len(raw),sha256(raw).hexdigest()],
             [member["raw_bytes"],member["raw_sha256"]],"§183 raw input")
    return c.json_read(raw)


def write(root, name, data, files):
    raw = c.canonical(data)+b"\n"
    if name.endswith(".gz"):
        raw = gzip.compress(raw,compresslevel=1,mtime=0)
    with (root/name).open("xb") as file:
        file.write(raw)
    files[name] = dict(bytes=len(raw),sha256=sha256(raw).hexdigest())


def native_resources(a,b):
    def one(edge,key,number):
        return {"Ok": dict(available_bytes=edge["free_bytes"],total_bytes=1<<41,
                           directory_allocated_bytes=edge[key],device=8,inode=number)}
    def edge(raw):
        return dict(scratch=one(raw,"temp_bytes",11),evidence=one(raw,"persistent_bytes",12))
    return dict(before=edge(a),after=edge(b),sampled_peak=dict(method="max_allocated_bytes_at_two_boundaries",
                scratch=max(a["temp_bytes"],b["temp_bytes"]),evidence=max(a["persistent_bytes"],b["persistent_bytes"])))


def primary(count, rows, calls, value, resources, issue=None):
    return dict(schema=2,source="native_sdk",planned=count,accepted=len(rows),complete=issue is None,
                issue=issue,sdk_trace=False,server_trace=False,connections=IDENTITIES,calls_before=[0,0,0],
                calls_after=calls,rows=rows,expected_value=value,resources=resources)


def translate_phase(raw,part,counts,fixture_value):
    old = raw.pop("c1_primary")
    a,b = (old[key] for key in ("before","after"))
    rows = []
    for attempt,record in zip(raw["phase"]["attempts"],old["observations"],strict=True):
        i,generation,partition,use,_ = record
        c.require(generation == IDENTITIES[attempt["owner_slot"]]["connection_generation"],"model connection identity")
        rows.append(dict(id=i,partition=partition,use_index=use,slot=attempt["owner_slot"],
                         started_ns=attempt["primary"]["start_ns"],
                         value_sha256=attempt["observed_value_sha256"],bytes_equal=True))
    raw["schema_version"] = 1
    raw["c1_primary"] = primary(raw["phase"]["planned"],rows,
                                [y-x for x,y in zip(a["get_calls"],b["get_calls"],strict=True)],
                                fixture_value,native_resources(a,b))
    # A worker may have finished even though the task has yet to be collected.
    # Preserve the measured window here and use a later observed reap in this explicit control.
    if part == "block-000-warmup":
        last = raw["phase"]["attempts"][-1]
        cut = last["done_ns"]
        clock = raw["clock"]["start_mono_ns"]
        raw["window_end_ns"] = cut
        raw["reaps"][-1]["reaped_ns"] = cut+1
        for proc,sample in enumerate(raw["resources"]["window_end"]):
            sample["read_begin_mono_ns"] = clock+cut+1+proc*2
            sample["read_end_mono_ns"] = clock+cut+2+proc*2
        # The model places the final CPU bracket 50 ns after the full elapsed time.
    return dict(source=SCOPE,part=part,block_effects=counts,
                before=dict(mono_ns=a["mono_ns"],mem_available_bytes=a["memory_available"]),
                after=dict(mono_ns=b["mono_ns"],mem_available_bytes=b["memory_available"]))


def position_run(old,spec,source_pin):
    c.expect([old["position"],old["quickack_variant"],old["order"],old["payload_bytes"]],
             [spec["position"],spec["policy"],spec["order"],4096],"format source run")
    return dict(
        schema_version=2,seed=spec["seed"],kind=old["kind"],stage=c.STAGES[old["stage"]],
        order=old["order"],quickack_variant=old["quickack_variant"],payload_bytes=old["payload_bytes"],
        partitions=old["partitions"],map_sha256=old["map_sha256"],network_kind=old["network_kind"],
        observation_sensors=old["observation_sensors"],arm_a=c.PROFILE,arm_b=c.PROFILE,
        clk_tck=old["clk_tck"],operations_per_block=old["operations_per_block"],
        warmup_operations=old["warmup_operations"],tcp_wire=old["tcp_wire"],replication_factor=2,
        rate=c.RATE,paced_in_flight_limit=1024,reference_sha256=source_pin,processes=old["processes"],
        members=[dict(slot=i,pid=p["pid"],node_id=f"fixture-{i}",
                      connection_generation=old["generations"][i]) for i,p in enumerate(old["processes"][1:])])


def stop_info(old,index,counts):
    choices = {"before_warmup":"before_warmup","between":"between_phases","first_id_preparation":"first_id_preparation"}
    return dict(source=SCOPE,at=choices[old["at"]],index=index,reason=old["reason"],
                stop_mono_ns=old["stop_mono_ns"],prepared_mono_ns=old["prepared_mono_ns"],
                candidate_id=old["candidate_id"],counts=counts,repeat_claim_refused=old["retry"] is False)


def translate_block(old,run,fixture_value,shape,index,total):
    old["schema_version"] = 1
    effects = old["write_counters"]["before"]
    records = {}
    saved_stop = old.pop("controller_stop",None)
    for stage in ("warmup","measurement"):
        part = f"block-{index:03}-{stage}"
        raw = old[stage]
        if raw is not None:
            records[part] = translate_phase(raw,part,effects,fixture_value)
            total[int(stage=="measurement")] += len(raw["phase"]["attempts"])
    if saved_stop:
        if saved_stop["at"] == "first_id_preparation":
            parents = old["warmup"]["c1_primary"]["resources"]
            old["measurement"] = dict(phase=dict(attempts=[],peak_active=0), passed=False,
                                      transport=None,releases=[],reaps=[],active_at_window_end=0,
                                      stop_reason="clean_c1_first_id_stop",
                                      c1_primary=primary(shape["measured"],[],[0,0,0],fixture_value,parents,
                                                         issue="clean_c1_first_id_stop"))
        return old, records, stop_info(saved_stop,index,total)
    placement = old["placement"]
    for key in ("before","after"):
        former = placement[key]
        leader = run["members"][former["leader_slot"]]["node_id"]
        placement[key] = {"Ok":dict(primary=former["primary"],
                                    leader=dict(node_id=leader,term=former["term"],epoch=former["term"]),
                                    members=[dict(node_id=m["node_id"],generation=m["connection_generation"])
                                             for m in run["members"]])}
    readiness = dict(status=200,imap=dict(reason="ready",epoch=shape["term"]),
                     consensus=dict(quorum_ok=True, members=3,voters=3,
                                    voter_ids=[m["node_id"] for m in run["members"]],epoch=shape["term"]))
    old.update(readiness={k:{"Ok":[readiness]*3} for k in ("before","at_window","after")},
               server_off=None,placement_stable=True,write_counters_unchanged=True,
               write_counters={k:{"Ok":v} for k,v in old["write_counters"].items()},
               free_root_bytes=old["warmup"]["c1_primary"]["resources"]["before"]["scratch"]["Ok"]["available_bytes"],
               free_evidence_bytes=old["warmup"]["c1_primary"]["resources"]["before"]["evidence"]["Ok"]["available_bytes"])
    return old,records,None


def generate(path, scenario):
    specs,_,_ = c.binding()
    registered = {s["position"]:s for s in specs}
    dirname,pin = SCENARIOS[scenario]
    source = SOURCE / dirname
    require_manifest = source / "manifest.json"
    c.require(c.digest(require_manifest) == pin,"sealed §183 fixture manifest")
    manifest = c.read(require_manifest)
    data = (source/"value.bin").read_bytes()
    value = dict(hex=data.hex(),sha256=sha256(data).hexdigest())
    c.require(len(data)==4096 and value["sha256"]==c.native.NATIVE_VALUE,"test Value")
    path.mkdir()
    files,entries = {},[]
    for planned in manifest["positions"]:
        name = planned["position"]
        spec = registered[name]
        folder = f"p{spec['ordinal']:02}"
        (path/folder).mkdir()
        run_name,obs_name = f"{folder}/run.json",f"{folder}/observations.json"
        run = position_run(planned["run"],spec,pin)
        write(path,run_name,run,files)
        blocks,records = [],{}
        total = [0,0]
        stop = None
        for i,member in enumerate(planned["blocks"]):
            old = unpack(source,member)
            old,phases,stop = translate_block(old,run,value,spec,i,total)
            block_name = f"{folder}/block-{i:03}.json.gz"
            write(path,block_name,old,files)
            blocks.append(block_name)
            records.update({part:dict(fields,block_sha256=files[block_name]["sha256"]) for part,fields in phases.items()})
        observe = dict(scope=SCOPE,position=name,run_sha256=files[run_name]["sha256"],
                       bind_sha256=spec["binding"]["build_sha256"],binaries=spec["binding"]["binaries"],
                       reference_sha256=pin,map_sha256=spec["binding"]["map_sha256"],
                       placement=None,network=None,position_complete=stop is None,phases=records,stop=stop)
        write(path,obs_name,observe,files)
        entries.append(dict(position=name,run=run_name,observations=obs_name,blocks=blocks))
        print(name,len(records),flush=True)
    c.emit(path/"manifest.json",dict(schema=c.SCHEMA,scope=SCOPE,registration_sha256=c.REGISTRATION_PIN,
                                   provenance=dict(mode="transcoded_from_183",scenario=scenario,source_sha256=pin),
                                   files=files,positions=entries))


if __name__=="__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("out",type=Path)
    cli.add_argument("--scenario",choices=SCENARIOS,default="full")
    args = cli.parse_args()
    c.require(args.out.resolve().parent == c.DEST.resolve(),"§185 C1 fixture location")
    generate(args.out,args.scenario)
