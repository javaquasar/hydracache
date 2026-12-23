"""Reproducible, offline integration checks for the closed §176e diagnostic adapter."""
import argparse
import ast
from types import SimpleNamespace
from copy import deepcopy
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176d import matrix as m
from order176e import s2_adapter as ap, stops as st

need = m.need
HISTORICAL = "old-history-03.json"


def model(p, history):
    base = history[0 if p["phase"] == "calibration" else 1]
    even = {role: dict(schedule=1000000, sdk=1000000) for role in (*st.ROLES, "L2")}
    return dict(position=p["position"], technical_result="PASS", status="complete", simulated=True,
                blocks_attempted=len(p["blocks"]), elapsed_ns=base["elapsed_ns"], drain_ns=base["drain_ns"],
                peaks=deepcopy(base["peaks"]), p99_ns=dict(A=deepcopy(even), B=deepcopy(even)))


def rejected(output, name, fn, contains=None):
    try:
        fn()
    except (ValueError, AssertionError, RuntimeError, FileExistsError) as err:
        need(contains is None or contains in str(err), "wrong refusal " + name + " " + str(err))
        output.append(dict(control=name, error=type(err).__name__, detail=str(err)[:160]))
    else:
        raise AssertionError("unexpected pass " + name)


def local_adapter(section):
    source = section / "source-01"
    trial = m.read(section / "trial-01/summary.json")
    binaries = trial["build"]
    need(trial["issued"] is False and trial["gets"] == 0 and trial["entries"] == 14, "invalid preflight")
    listing = [line.split()[0] for line in (section / "rust01/binaries.sha256").read_text().splitlines()]
    need(listing == [binaries["harness_sha256"], binaries["daemon_sha256"]], "local binary pins")
    build = dict(purpose="local-preflight", execution_authorized=False,
                 source_lock_sha256=m.sha(source / "source-lock.json"), archive_sha256=m.sha(source / "source.tar.gz"),
                 source_files_checked=1056, binaries={"hc2_daemon_process":dict(sha256=listing[0]),
                                                     "hydracache-server":dict(sha256=listing[1])})
    return ap.Adapter(section / "rust01/export", source, build, "order176e-offline")


def integrations(out, section, adapter, envelope, refusals):
    need(ap.OWNER_PIN is None, "this CLI requires the closed offline adapter")
    for filename in ("order176c/witness.py", "order176d/reader.py", "order176e/runtime.py"):
        need(any(n.endswith(filename) for n in adapter.dependencies), "unpinned reader or controller")
    m.save(out / "controller-inputs.json", adapter.dependencies)
    m.save(out / "registration-shape.json", adapter.registration)
    m.save(out / "offline-build.json", adapter.build)
    m.save(out / "unissued.json", dict(issued=False, diagnostic_only=True, execution_authorized=False,
                                        qualification=False, observations_simulated=True))
    results = []
    rejected(refusals, "unissued-dispatch", lambda: st.next_dispatch(adapter, None, None, {}, None, [], {}),
             "unissued package")
    for field in ("archive_sha256", "source_lock_sha256", "source_files_checked", "purpose"):
        bad = adapter.build | {field: "0"*64}
        rejected(refusals, "wrong-"+field, lambda: ap.registration(section / "rust01/export",
                 section / "source-01", bad))
    for phase in ap.SUFFIX:
        active = st.SHORT if phase == "calibration" else envelope
        src, specs = adapter.compose(phase, active["budget"], active["scratch"])
        path = out / (phase+"-controller.py")
        with path.open("x", encoding="utf8", newline="\n") as f:
            f.write(src)
        mod = ap.s2.module("_offline_controller", path, src)
        need(mod.TEST == ap.ISSUED and mod.E_REG_SHA == m.sha(out / "registration-shape.json")
             and mod.PRIME_SHA == adapter.protocol and mod.E_AUTHORITY_SHA is None, "wrong controller binding")
        # Run the real dispatcher body with a local input frame and inert spies.
        branch, = [node for node in ast.parse(src).body if isinstance(node, ast.If)
                   and isinstance(node.test, ast.Compare) and isinstance(node.test.left, ast.Name)
                   and node.test.left.id == "__name__"]
        actions = []
        guard = vars(mod) | dict(os=SimpleNamespace(umask=lambda _: None),
                                 read_frame=lambda _: b'{"action":"private"}',
                                 private_attempt=lambda _: actions.append("private"),
                                 give_private_artifacts_to_owner=lambda _: actions.append("ownership"))
        compiled = compile(ast.Module(body=branch.body, type_ignores=[]), "<private dispatcher>", "exec")
        rejected(refusals, phase+"-early-dispatch", lambda: exec(compiled, guard), "no separate owner")
        need(not actions, "unissued request reached the attempt or ownership handler")
        for selector in (mod.prime_register, mod.remote_attempt, mod.private_attempt):
            rejected(refusals, phase+"-"+selector.__name__, lambda: selector({}), "no separate owner")
        for spec in specs:
            name = spec["attempt_id"]
            p = adapter.rows[name]
            need(all(mod.export_allowed("attempts", n) for n in ap.export.EXTRA), "new receipt excluded")
            need(not any(mod.export_allowed("attempts", n) for n in
                         ("evidence/preflight.json", "tmp/order176e-issue.json", "evidence/authority.json")),
                 "offline or private file export")
            mod.prime_inputs(spec, spec["scope"], adapter.build)
            for key, value in (("slot", 1.0 if spec["slot"] == 1 else True), ("sensors", "server"),
                               ("quickack_variant", "B"), ("attempt_id", "aa-e-linux-1"),
                               ("operations_per_block", p["measured"]+1), ("arm_b", dict(generator="linux", marked=True)),
                               ("map_sha256", "0"*64), ("protocol_sha256", "0"*64)):
                rejected(refusals, name+"-"+key, lambda: mod.prime_inputs(spec | {key:value}, spec["scope"], adapter.build))
            folder = section / "trial-01/registration" / name
            ref = m.read(folder / "reference.json")
            m.check_reference(ref, p, adapter.registration["build"])
            env = mod.prime_env(spec, folder / "reference.json")
            need(env["HC_OD7_ORDER176B_POSITION"] == name and env["HC_OD7_REPEAT_OBSERVATION"] == "off",
                 "position not propagated")
            rejected(refusals, name+"-local-affinity", lambda: mod.e_reference(spec, ref), "placement")
            # Arithmetic-only shape check with the previous S2 mask, never an issued reference.
            shape = ref | dict(cpu=dict(harness="0,5-7", members=["0,5-7"]*3, grid=["1", "2", "3"]))
            mod.e_reference(spec, shape)
            for field in ("owners", "roster", "blocks", "order176b", "plans", "build", "cpu"):
                rejected(refusals, name+"-"+field, lambda: mod.e_reference(spec, shape | {field: None}))
            pack = section / "exporter/preflight-01" / name
            row = m.read(pack / "local-transfer.json")
            fresh = out / name
            fresh.mkdir()
            check = ap.export.verify_transfer(mod, pack / "evidence.tar.gz", fresh / "data", row, row)
            need(check["files_checked"] == 5, "dry inventory")
            rejected(refusals, name+"-unissued-archive", lambda: ap.export.check_order_receipts(fresh / "data"),
                     "missing required")
            results.append(dict(position=name, controller_sha256=m.sha(path), registration_sha256=mod.E_REG_SHA,
                                config_sha256=m.sha(folder / "config.json"), reference_sha256=m.sha(folder / "reference.json"),
                                files_checked=check["files_checked"], phase_contracts=2*len(p["blocks"]),
                                shape_only=True, inherited_affinity_accepted=False, issued=False))
    need(len(results) == 14 and sum(r["phase_contracts"] for r in results) == 208, "matrix coverage")
    return results


def progression(out, rows, history, refusals):
    items = [model(p, history) for p in rows.values()]
    order = list(rows)
    nexts = []
    for i in range(15):
        result = st.decide(rows, items[:i])
        need(result["next_position"] == (order[i] if i < 14 else None), "progression")
        nexts.append(dict(completed=i, next_position=result["next_position"], checks=len(result["checks"])))
    need(result["reason"] == "sequence-ended" and len(result["checks"]) == 48, "length")
    envelope = result["envelope"]
    m.save(out / "arithmetic-only.json", dict(simulated=True, execution_authorized=False, issued=False,
           historical_basis=history[0]["attempt"], note="same old control duplicated for arithmetic only",
           inputs=items, progression=nexts, result=result))
    for i in range(14):
        crash = items[:i] + [items[i] | {"status":"partial", "technical_result":"STOP"}]
        stopped = st.decide(rows, crash)
        need(stopped["next_position"] is None and stopped["reason"] == "technical-stop", "partial advanced")
        rejected(refusals, "continue-after-stop-"+str(i), lambda: st.decide(rows, crash+[items[i]]))
        rejected(refusals, "repeated-"+str(i), lambda: st.decide(rows, items[:i+1]+[items[i]]))
    for label, sequence in (("one", items[:1]), ("duplicate", items[:1]*2), ("reversed", items[1::-1]),
                            ("short-block", [items[0], items[1] | dict(blocks_attempted=3)]),
                            ("partial", [items[0], items[1] | dict(status="partial")])):
        rejected(refusals, "calibration-"+label, lambda: st.forecast(sequence))
    for field, cap in (("elapsed_ns", 25*10**9), ("drain_ns", 1250000000)):
        st.forecast([items[0], items[1] | {field: cap}])
        rejected(refusals, "over-"+field, lambda: st.forecast([items[0], items[1] | {field:cap+1}]))
    controls = []
    for i in range(2, 10):
        for role in st.ROLES:
            for clock in st.CLOCKS:
                for delta in (-50001, -50000, 50000, 50001):
                    item = deepcopy(items[i])
                    item["p99_ns"]["B"][role][clock] += delta
                    val = st.decide(rows, items[:i]+[item])
                    need(len(val["checks"]) == 6*(i-1), "number of A/A checks")
                    failed = abs(delta) == 50001
                    name = item["position"]
                    variant = rows[name]["variant"]
                    need(val["stopped_orders"] == ([variant] if failed else []), "integer boundary")
                    if failed:
                        rest = [r for r in items[i+1:10] if rows[r["position"]]["variant"] != variant]
                        end = st.decide(rows, items[:i]+[item]+rest)
                        need(end["reason"] == "comparison-closed" and end["next_position"] is None and
                             all(rows[k]["variant"] == variant for k in end["skipped"]), "cross admitted")
                        rejected(refusals, "blocked-cross-"+str(len(controls)),
                                 lambda: st.decide(rows, items[:i]+[item]+rest+[items[10]]))
                    controls.append(dict(position=name, role=role, clock=clock, delta_ns=delta, passed=not failed,
                                         next_position=val["next_position"]))
    need(len(controls) == 192, "A/A boundary cases")
    m.save(out / "aa-boundaries.json", dict(arithmetic_only=True, cases=controls))
    rejected(refusals, "before-both-aa", lambda: st.decide(rows, items[:9]+[items[10]]))
    bad = deepcopy(items[:4])
    for entry in bad[2:]:
        entry["p99_ns"]["B"]["F1"]["sdk"] += 50001
    need(len(st.decide(rows, bad)["stopped_orders"]) == 2, "both orders must stop")
    altered = deepcopy(items[:10])
    altered[2]["p99_ns"]["B"]["L2"]["sdk"] *= 2
    need(st.decide(rows, altered)["next_position"] == order[10], "L2 is reported separately")
    return envelope


def safety(out, section, rows, history, envelope, refusals):
    # Each limit is legal at equality. Decrease each available amount by a byte.
    checks = []
    for p in rows.values():
        for block in range(len(p["blocks"])):
            active = st.SHORT if p["phase"] == "calibration" else envelope
            names = ("preflight", "scratch", "evidence", "ext4", "tmpfs", "local")
            exact = st.space(p, active, dict.fromkeys(names, 1 << 50), block)
            st.space(p, active, exact, block)
            for key, value in exact.items():
                rejected(refusals, f"{p['position']}-{block}-{key}", lambda:
                         st.space(p, active, exact | {key:value-1}, block), "insufficient")
            checks.append(dict(position=p["position"], block=block, limits=exact))
    need(len(checks) == 104, "remaining block coverage")
    m.save(out / "storage-boundaries.json", dict(simulated=True, checks=checks))
    pair = [model(p, history) for p in list(rows.values())[:2]]
    for key, limit in (("raw", (4096 << 20)//72), ("free", 384 << 20), ("mem", 1536 << 20)):
        test = deepcopy(pair)
        test[1]["peaks"][key] = limit
        st.forecast(test)
        test[1]["peaks"][key] += 1 if key == "raw" else -1
        rejected(refusals, "forecast-"+key, lambda: st.forecast(test))
    for k in ("free", "mem", "temp", "persistent", "raw"):
        test = deepcopy(pair)
        test[1]["peaks"][k] = 0
        rejected(refusals, "missing-"+k, lambda: st.forecast(test))
    marker = out / "closed-marker.json"
    st.durable(marker, dict(issued=False, simulated=True))
    for value in (False, True):
        rejected(refusals, "marker-reuse-"+str(value), lambda: st.durable(marker, dict(issued=False, simulated=value)))
    need(m.read(marker) == dict(issued=False, simulated=True), "marker changed on retry")
    previous = section.parent / "section-175c"
    for r in history:
        name = r["attempt"]
        suffix = {"aa":"aa", "comparison":"be", "calibration":"cal"}[name.split("-")[0]]
        folder = previous / ("s2-175c-"+suffix) / "attempts" / name
        transfer = m.read(folder / "archive/verified-transfer.json")
        st.check_cleanup(folder, transfer)
        rejected(refusals, "session-"+name, lambda: st.check_cleanup(folder, transfer | {"session":"changed"}))
        rejected(refusals, "transfer-"+name, lambda: st.check_cleanup(folder, transfer | {"manifest_sha256":"0"*64}))
    # Reuse a genuine receipt outside its history to test negative controls on copied data only.
    cleanup = m.read(folder / "journal/journal-disposal.json")
    for label, patch, code in (("journal", {"journal_removed":False}, 0),
                               ("marks", {"private_tmpfs_removed":["tmp"]}, 0),
                               ("exit", {}, 1)):
        f = out / label / name
        (f / "journal").mkdir(parents=True)
        m.save(f / "journal/journal-disposal.json", cleanup | patch)
        with (f / "journal/ssh.exit-code").open("x") as stream:
            print(code, file=stream)
        rejected(refusals, "cleanup-"+label, lambda: st.check_cleanup(f, transfer))


def rehearse(section, output):
    output.mkdir()
    refusals = []
    adapter = local_adapter(section)
    history = m.read(section / "tester" / HISTORICAL)["rows"]
    need(len(history) == 7 and all(r["can_close_position"] is False for r in history), "unknown history")
    envelope = progression(output, adapter.rows, history, refusals)
    safety(output, section, adapter.rows, history, envelope, refusals)
    receipts = integrations(output, section, adapter, envelope, refusals)
    m.save(output / "refusals.json", refusals)
    report = dict(qualification=False, execution_authorized=False, issued=0, measured_gets=0,
                  external_positions_accepted=0, stage_documents=3, rows=receipts, stage_shapes=[2,8,4],
                  controller_inputs=len(adapter.dependencies), protocol_sha256=adapter.protocol,
                  refusal_controls=len(refusals), simulated_aa_checks=48, simulated_aa_edges=192,
                  block_limits=104, simulated_only=True, status="PASS")
    m.save(output / "summary.json", report)
    print({k:v for k,v in report.items() if k != "rows"})


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("section", type=Path)
    cli.add_argument("output", type=Path)
    rehearse(**vars(cli.parse_args()))
