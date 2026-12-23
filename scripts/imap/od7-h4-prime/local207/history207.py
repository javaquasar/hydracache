"""Replay decisions from hash-pinned local OD-7 summaries. Does not read raw RPC or D1 sample ledgers."""
import argparse
import csv
import hashlib
from io import StringIO
import json
from pathlib import Path

DOCS = Path("docs/testing/imap/0.75")
TARGET = Path("target/od7-pipeline-075")
MANIFESTS = {
    189: "6986efa6e103b523bc5d0b04ffa27bad1c8dbc6340962851d7b0f8c204352a95",
    190: "562dcf9e08c21c33fae28d5893e9585af6e31aa5cf19d88e80d81add63e4af64",
    191: "41b1e6b0f162f07b91632db1a35e8916559010f6059e053432a318cee21b5a69",
    201: "cff8d39f19d69db4ec512f7654564a5ff70b1faf3dcbc6786a78c3e43058a3b1",
}
LOADS = ("inflight_1", "util_50", "util_80")
SIZES = (128, 4096)
CELLS = tuple(f"{size}-{load}" for size in SIZES for load in LOADS)
FULL_WINDOWS = {"04": ("128", "paired-04-02.json"), "05": ("4096", "paired-05-01.json")}


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def within_five(a, b):
    return type(a) is int and type(b) is int and min(a, b) > 0 and 100 * abs(b - a) <= 5 * a


def rank(n):
    need(type(n) is int and n > 0, "positive sample count required")
    return (99 * n + 99) // 100


class Archive:
    def __init__(self, root):
        self.root = root
        self.digests = {}

    def bytes(self, relative, digest):
        data = (self.root / relative).read_bytes()
        need(hashlib.sha256(data).hexdigest() == digest, f"source hash differs: {relative.as_posix()}")
        self.digests[relative.as_posix()] = digest
        return data

    def published(self, section, name):
        folder = DOCS / f"od7-local-{section}"
        manifest = self.bytes(folder / "SHA256SUMS", MANIFESTS[section]).decode("utf-8")
        hashes = dict((line[66:], line[:64]) for line in manifest.splitlines() if line)
        return self.bytes(folder / name, hashes[name])

    def summary(self, section):
        return json.loads(self.published(section, "verification.json"))

    def rows(self, section, name):
        return list(csv.DictReader(StringIO(self.published(section, name).decode("utf-8"))))

    def json(self, relative, digest):
        return json.loads(self.bytes(relative, digest))


def historical_189(archive, summary):
    need(summary["release_eligible"] is False and summary["dirty"] is True
         and summary["transactions"]["accepted_profiles"] == 0, "§189 publication state")
    source = TARGET / "section-189"
    stop = archive.json(source / "tester/audit-stop.json", summary["raw"]["audit-stop.json"])
    probes = {(r["attempt"], r["profile"]): r for r in archive.rows(189, "tables/r9.csv")}
    pairs = archive.rows(189, "tables/pairs.csv")
    published_cells = {(r["attempt"], r["cell"]): r for r in archive.rows(189, "tables/cells.csv")}
    need(len(published_cells) == 9, "§189 cell summary inventory")
    for row in probes.values():
        n = int(row["confirmed"])
        fully_measured = n == 10002 and row["stop_by_slot"] == "-|-|-"
        need((row["full"] == "True") == fully_measured, "§189 probe completeness")
        need((int(row["rank"]) == rank(n) and int(row["p99_ns"]) > 0) if fully_measured else
             (not row["rank"] and not row["p99_ns"]), "§189 probe rank")
    late = []
    for row in archive.rows(189, "tables/late.csv"):
        lag, rtt, value = (int(row[k]) for k in ("issue_lag_ns", "rtt_ns", "late_ns"))
        need(lag + rtt - 15_000_000 == value > 0, "§189 directional deadline")
        need(int(row["next_id"]) - int(row["id"]) == 6, "§189 probe direction sequence")
        late.append({**row, "issue_lag_ns": lag, "rtt_ns": rtt, "late_ns": value})
    need(len(late) == 6, "§189 late inventory")
    writes = []
    for item in stop["attempts"]:
        trial = item["attempt"]
        probe = probes[trial, "write-on"]
        reasons = [w["reason"] for _, w in sorted(item["probe_stops"].items())]
        need(item["probe_rows"] == int(probe["confirmed"]) == sum(w["rows"] for w in item["probe_stops"].values())
             and "|".join(reasons) == probe["stop_by_slot"] and "direction_busy" in reasons
             and probe["full"] == "False", "§189 write probe")
        for blocked in item["blocked"]:
            matched = [r for r in late if r["attempt"] == trial and int(r["id"]) == blocked["previous_id"]]
            need(len(matched) == 1 and matched[0]["late_ns"] == blocked["reply_after_due_ns"]
                 and matched[0]["issue_lag_ns"] == blocked["send_lag_ns"]
                 and matched[0]["rtt_ns"] == blocked["rtt_ns"], "§189 write stop cause")
        writes.append(dict(attempt=trial, confirmed_rtt=item["probe_rows"], cause="direction_busy",
                           fixture_label=item["write"]["stop_label_as_recorded"]))
    need(len(writes) == 2, "§189 write inventory")
    output_cells, utility = [], []
    for attempt, (size, filename) in FULL_WINDOWS.items():
        trial = archive.json(source / filename, summary["raw"][filename])
        need(trial["release_eligible"] is False and set(trial["cells"]).issubset(CELLS)
             and not trial["background"]["background_acceptable"]
             and not trial["background"]["paired_p99_acceptable"], "§189 paired scope")
        for key, cell in trial["cells"].items():
            reference = published_cells[attempt, key]
            local = cell["d1"]
            need(local["admitted"] is False and local["aa_passed"] is False
                 and local["p99_ns"] == int(reference["d1_p99_ns"]), "§189 D1 receipt")
            need(cell["withheld"] == reference["withheld"].split("|")
                 and {"local_only", "observer_cost_not_admitted", "D1_not_admitted"}.issubset(cell["withheld"])
                 and all(cell[k] is None for k in ("budget_ns", "margin_ns", "verdict"))
                 and not reference["budget_ns"] and not reference["verdict"], "historical budget withheld")
            output_cells.append(dict(attempt=attempt, cell=key, budget_ns=None, margin_ns=None, verdict=None,
                                     withheld="|".join(cell["withheld"])))
        label = f"read-{size}-util_80"
        probe = probes[attempt, label + "-on"]
        pending = trial["background"]["incomplete"]
        off, on = pending["off"], pending["on"]
        prefix = on["measured_prefix"]
        need(pending["label"] == label + "-on" and probe["full"] == "False"
             and "direction_busy" in probe["stop_by_slot"].split("|")
             and any(r["attempt"] == attempt and r["profile"] == label + "-on"
                     and r["termination"] == "direction_busy" for r in late)
             and "interrupted_R9_measurement" in on["problems"]
             and on["r9_p99_ns"] is None and on["acceptable"] is False and "growing_backlog" in prefix["problems"]
             and prefix["start_active"] + prefix["admitted"] == prefix["completed"] + prefix["end_active"]
             and prefix["end_active"] - prefix["start_active"] == prefix["growth"] > 0, "§189 util_80 stop")
        if size == "128":
            need({"release_after_close", "admission_after_close", "drain_balance"} <= set(off["problems"])
                 and "incomplete_or_failed_background_plan" in off["native_accounting_problems"],
                 "§189 128 B OFF boundaries")
        else:
            need(off["problems"] == off["native_accounting_problems"] == [], "§189 4096 B OFF boundaries")
        utility.append(dict(attempt=attempt, payload_bytes=int(size), off_problems=off["problems"],
                            off_native_problems=off["native_accounting_problems"],
                            on_probe_confirmed=int(probe["confirmed"]), on_probe_complete=False,
                            on_recorded_rows=on["observed_rows"], on_active_before=prefix["start_active"],
                            on_active_after=prefix["end_active"], on_growing_backlog=True,
                            cause="direction_busy", fixture_label=on["stop_reason"]))
    need(len(output_cells) == 9, "§189 historical budget rows")
    observed_pairs = []
    for r in pairs:
        a, b = int(r["off_p99_ns"]), int(r["on_p99_ns"])
        comparison = within_five(a, b)
        need(r["comparable"] == "True" and (r["within_five_percent"] == "True") == comparison,
             "§189 observed p99 pair")
        observed_pairs.append(dict(section=189, pair=r["profile"], p99_a_ns=a, p99_b_ns=b, within_five=comparison))
    need(len(observed_pairs) == 4 and sum(p["within_five"] for p in observed_pairs) == 1, "§189 pair gate")
    return dict(write_stops=writes, incomplete_util_80=utility, comparable_pairs=4, pairs_within_five=1,
                budgets=0, release_eligible=False), late, output_cells, observed_pairs


def d1_decision(row):
    bands = {"p99_ns": (0.97, 1.03), "goodput_operations_per_second": (0.98, 1.02),
             "cpu_ns_per_sample_process_inclusive": (0.97, 1.03)}
    need(set(row["aa_intervals"]) == set(bands), "D1 metric inventory")
    failed = []
    for metric, (floor, ceiling) in bands.items():
        lower, upper = (row["aa_intervals"][metric][k] for k in ("lower", "upper"))
        need(0 < lower <= upper, "D1 invalid interval")
        if lower < floor or upper > ceiling:
            failed.append(metric)
    return failed, not failed and row["aa_background_max_pct"] <= 20


def historical_d1(archive, sections):
    configs = {190: ("verified-repeat-02.json", "repeat"), 191: ("verified-03.json", "main")}
    decisions = []
    for section, (name, branch) in configs.items():
        summary = sections[section]["D1"]
        receipt = archive.json(TARGET / f"section-{section}/d1" / name, summary["verified_sha256"])[branch]
        need(tuple(summary["order"]) == LOADS and set(receipt["cells"]) == set(CELLS)
             and summary["cell_count"] == 6, "D1 six-cell inventory")
        aa_passes = 0
        for key in CELLS:
            row = receipt["cells"][key]
            size, load = key.split("-", 1)
            failures, passed = d1_decision(row)
            need(failures == row["aa_failure_criteria"] and row["aa_passed"] is passed
                 and row["admitted"] is False and row["p99_ns"] == summary[f"p99_ns_{size}"][LOADS.index(load)]
                 and row["count"] == 150_000 and row["candidate_rank"] == rank(row["count"]), "D1 receipt fields")
            aa_passes += passed
            decisions.append(dict(section=section, cell=key, count=row["count"], rank=row["candidate_rank"],
                                  p99_ns=row["p99_ns"], aa_passed=passed, failed_metrics="|".join(failures),
                                  background_cpu_pct=row["aa_background_max_pct"], admitted=False))
        need(aa_passes == summary["cell_pass_count"] == 0, "D1 gate")
    return decisions


def historical_control(archive, sections):
    v190, v191, v201 = (sections[n] for n in (190, 191, 201))
    for summary in (v190, v191):
        need(summary["off_on_run"] is False and summary["accepted_budgets"] == 0
             and summary["qualified_L"] is None and summary["qualified_R"] is None
             and summary["release_eligible"] is False, "historical scope")
    attempts = v190["attempts"]
    stops = []
    for key in ("01", "02", "03"):
        stop = attempts[key]["stop"]
        case = attempts[key]
        injected = key == "03"
        need(stop["imap"]["source"] == ("reserve_monitor" if injected else "r9_marker")
             and stop["imap"]["injected"] is injected and stop["publication"]["created"] is True
             and case["full_r9_p99_ns"] is None
             and sum(w["count"] for w in stop["workers"]) == case["r9_count"]
             and all(w["drained_ns"] >= w["observed_ns"] >= w["last_sent_ns"] for w in stop["workers"]),
             "§190 stop chronology")
        if not injected:
            need(stop["publication"]["reason"] == "direction_busy", "§190 delayed reply stop")
        stops.append(dict(attempt=key, confirmed_rtt=case["r9_count"],
                          cause="injected_reserve_monitor" if injected else "direction_busy",
                          rpc_after_publication=stop["rpc_after_publication"],
                          imap_after_publication=stop["imap_after_publication"]))
    controls = []
    for key in ("04", "05"):
        case = attempts[key]
        need(case["r9_count"] == 10002 and case["full_r9_p99_ns"] > 0 and case["stop"] is None
             and case["canonical_write_complete"] is (key == "05"), "§190 complete diagnostic RTT window")
        controls.append(dict(attempt=key, confirmed_rtt=case["r9_count"], rtt_p99_ns=case["full_r9_p99_ns"],
                             canonical_write_complete=case["canonical_write_complete"]))
    need(attempts["06"]["error"] == "missing journal directory before first phase"
         and attempts["06"]["process_exit"] != 0, "§190 journal preflight")
    result = []
    published = archive.rows(201, "effects.csv")
    need(len(published) == 4 and len(attempts["07"]["arms"]) == len(v201["blocks"]) == 8
         and len(attempts["07"]["pairs"]) == 4, "OFF/OFF inventory")
    for i, effect in enumerate(published, 1):
        a, b = attempts["07"]["arms"][2*i-2:2*i]
        pair = attempts["07"]["pairs"][i-1]
        decision = within_five(a["p99_ns"], b["p99_ns"])
        need([a["name"], b["name"]] == [f"pair-{i}-a", f"pair-{i}-b"]
             and a["p99_ns"] == pair["a_ns"] and b["p99_ns"] == pair["b_ns"]
             and pair["pair"] == i and pair["passed"] is decision, "§190 pair replay")
        result.append(dict(section=190, pair=str(i), p99_a_ns=pair["a_ns"], p99_b_ns=pair["b_ns"], within_five=decision))
        x, y = v201["blocks"][2*i-2:2*i]
        p, q = x["p99_ns"], y["p99_ns"]
        need([x["index"], y["index"]] == [2*i-1, 2*i] and effect["pair"] == f"{2*i-1}-{2*i}"
             and abs(100*(q-p)/p - float(effect["p99_pct"])) < 1e-10, "§201 pair replay")
        result.append(dict(section=201, pair=effect["pair"], p99_a_ns=p, p99_b_ns=q, within_five=within_five(p, q)))
    need(sum(r["within_five"] for r in result if r["section"] == 190) == 2
         and not any(r["within_five"] for r in result if r["section"] == 201)
         and all(flag is False for flag in (attempts["07"]["passed"], v191["full_series_accepted"],
                                           v201["diagnostic_pairs_passed"], v201["on_admitted"],
                                           v201["release_eligible"])), "OFF/ON remains unadmitted")
    return dict(r9_stop_controls=stops, r9_completed_windows=controls, journal_preflight_failed=True,
                off_off_passed=2, off_off_total=4, qualified_l_ns=None, qualified_r_ns=None,
                observer_cost_admitted=False, budgets=0, off_on_run=False), result


def write_csv(dest, name, rows):
    with (dest / name).open("x", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def export(dest: Path, repo: Path = Path(".")):
    archive = Archive(repo)
    sections = {section: archive.summary(section) for section in MANIFESTS}
    budget = archive.json(DOCS / "latency-budget.json", sections[189]["budget_sha256"])
    need(budget["closure"] == "open" and set(budget["measurements"]) == {"single_host", "multi_host"}
         and all(m == {"state": "not_run", "receipt": "", "receipt_sha256": ""}
                 for m in budget["measurements"].values()), "official budget state")
    result189, late, withholding, pairs189 = historical_189(archive, sections[189])
    d1 = historical_d1(archive, sections)
    result190, pairs190_201 = historical_control(archive, sections)
    result = dict(scope="hash-pinned archived summaries", release_eligible=False, publishable=False,
                  verified_inputs=archive.digests, section_189=result189, section_190=result190,
                  section_191=dict(d1_passed=0, d1_total=6, budgets=0, off_on_run=False),
                  section_201=dict(off_off_passed=0, off_off_total=4, on_admitted=False),
                  d1_decisions=d1, closure=budget["closure"],
                  measurements={k: v["state"] for k, v in budget["measurements"].items()},
                  verified=["source digests", "deadline and backlog arithmetic", "published D1 intervals and ranks",
                            "historical p99 pair decisions", "withheld budget fields"],
                  unmeasured=["bootstrap or ranks from raw D1 samples", "p99 from raw GET or RTT rows",
                              "server or network behavior", "new admission or official receipt"])
    with (dest / "history-summary.json").open("x", encoding="utf-8", newline="\n") as out:
        json.dump(result, out, indent=2, sort_keys=True, allow_nan=False)
        out.write("\n")
    write_csv(dest, "history-pairs.csv", pairs189 + pairs190_201)
    write_csv(dest, "history-r9-late.csv", late)
    write_csv(dest, "history-d1.csv", d1)
    write_csv(dest, "history-withheld.csv", withholding)
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("dest", type=Path, help="existing output folder")
    export(cli.parse_args().dest)

