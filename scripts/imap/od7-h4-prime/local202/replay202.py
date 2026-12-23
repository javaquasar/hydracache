"""Run §202 only from archived files. No live sampling, network or cluster."""
import csv
import json
from pathlib import Path
import sys
from collections import defaultdict

from pace202 import ROOT, DOC, checked, need, read, sha, table, analyze as pace
from threads202 import analyze as threads
from control_design202 import design

DATA = ROOT / "section-202"
ATTEMPT = ROOT / "section-201/attempt-01"
SOURCE = "9357b1a4dc37a96037077717a59a6ab32ed2b8454a29de09dacfc17e28c51b93"
METHOD = "650c80c8cd4c5f6dafcb98a3edca30dd6507e195c0171b2cd4082aed941c6577"


def rows(path):
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def emit(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(value, f, indent=2, sort_keys=True, allow_nan=False)
        f.write("\n")


def crosscheck(out):
    test = checked(DATA / "tester/recomputed.json",
                   "e3f4900171f04c9ebaa79d2844292b5bf372445a298ae17b68085004456fd20f")
    need(test["source_sha256"] == SOURCE, "different tester source")
    comparisons = []
    windows = {(int(r["block"]), int(r["second"])): r for r in rows(out/"windows.csv")
               if r["section"] == "201"}
    thirds = {(int(r["block"]), int(r["part"])): r for r in rows(out/"thirds.csv")
              if r["section"] == "201" and r["slot"] == "all"}
    selections = {(int(r["block"]), r["part"]): r for r in rows(out/"id-ranges.csv")
                  if r["section"] == "201"}
    need(len(test["pairs"]) == 4, "incomplete independent pairs")

    def verify_two(row, obj, side):
        need(int(row["n"]) == obj["n_"+side] and
             (int(row["p99_ns"]) if row["p99_ns"] else None) == obj["p99_"+side+"_ns"],
             "independent count or p99 differs")

    for i in range(1, 9, 2):
        key = f"{i}-{i+1}"
        p = test["pairs"][key]
        results = dict(pair=key, full_pct=p["full"]["delta_pct"])
        need(p["full"]["within_five"] is False, "unexpected disposition")
        for label, alias in [("pair", "pair"), ("core", "series"), ("left", "pre_series"), ("right", "post_series")]:
            obj = p["selections"][alias]["all"]
            for block, side in ((i, "before"), (i+1, "after")):
                verify_two(selections[block, label], obj, side)
            results[label+"_pct"] = obj["delta_pct"]
        for sec in range(1, 31):
            obj = p["seconds"][sec-1]
            need(obj["second"] == sec, "wrong second")
            for block, side in ((i, "before"), (i+1, "after")):
                verify_two(windows[block, sec], obj, side)
        for part in range(1, 4):
            obj = p["thirds"][str(10*part-9)]
            for block, side in ((i, "before"), (i+1, "after")):
                verify_two(thirds[block, part], obj, side)
            results[f"third_{part}_pct"] = obj["delta_pct"]
        comparisons.append(results)
    table(out, "contrasts.csv", comparisons)


def environment():
    old = checked(ROOT / "section-191/d1-supp/attempt-01/protocol.json",
                  "3fc5922a158dd1cdeae94b693a15f7d8a469484bd318b6107196f3eb885eb9f1")["environment"]
    prior = checked(DOC / "od7-local-197/verification.json",
                    "d90bb4e80de9d2c8dc792489d91d5abfc67c2f0c6523dac316c28fd936cb2643")
    name = "cpu-198/preflight.json"
    inv = checked(ATTEMPT / "source.json", SOURCE)["files"]["evidence"]
    start = checked(ATTEMPT / "evidence" / name, inv[name][1])
    return dict(historical_191=dict(kernel=old["kernel"], perf_cli=old["perf"],
                perf_event_paranoid=old["perf_event_paranoid"],
                frequency={k: v["cpufreq/scaling_cur_freq"] for k, v in old["cpus"].items()}),
                historical_197=prior["environment"],
                same_boot_197_201=prior["self_observation"][0]["boot_sha256"] == start["boot_sha256"],
                observed_201=dict(sched_schedstats=start["sched_schedstats"], ticks_per_second=start["ticks_per_second"],
                                  clock=start["clock"]),
                hardware_cycles=None, instructions=None, host_vcpu_time=None, new_probes=0)


def contributions(out):
    obs = rows(out / "threads.csv")
    ticks = rows(out / "thread-process-ticks.csv")
    mix, totals, kinds = [], {}, defaultdict(float)
    classes = ("grid-drive", "runtime-worker", "other")
    for i in range(1, 9):
        subset = [r for r in obs if int(r["block"]) == i]
        need(len(subset) == 69, "thread coverage")
        issued = int(subset[0]["issued"])
        for r in subset:
            label = r["kind"] if r["kind"] in classes else "other"
            kinds[i, label] += int(r["cpu_ns"]) / (1000*issued)
        totals[i] = sum(kinds[i, label] for label in classes)
        for role in ["all", "client", "member-0", "member-1", "member-2"]:
            selected = [r for r in ticks if int(r["block"]) == i and (role == "all" or r["role"] == role)]
            user, system = [sum(int(r["process"]) for r in selected if r["field"] == field)
                            for field in ("user_ticks", "system_ticks")]
            need(user > 0 and system > 0, "missing tick interval")
            mix.append(dict(block=i, role=role, issued=issued, user_ticks=user, system_ticks=system,
                            system_share_pct=100*system/(user+system),
                            user_us_per_get=10000*user/issued, system_us_per_get=10000*system/issued))
    table(out, "process-mix.csv", mix)
    table(out, "cpu-baseline.csv", [dict(block=i, cpu_us_per_get=totals[i],
           grid_us_per_get=kinds[i, "grid-drive"], runtime_us_per_get=kinds[i, "runtime-worker"],
           combined_share_pct=100*(1-kinds[i, "other"]/totals[i])) for i in range(1, 9)])
    contrast = []
    for i in range(1, 9, 2):
        total = totals[i+1]-totals[i]
        need(total != 0, "zero total change")
        for label in classes:
            first, second = kinds[i, label], kinds[i+1, label]
            contrast.append(dict(pair=f"{i}-{i+1}", kind=label, first_cpu_us_per_get=first,
                                 second_cpu_us_per_get=second, change_us_per_get=second-first,
                                 total_change_us_per_get=total, share_of_change_pct=100*(second-first)/total))
    table(out, "cpu-contributions.csv", contrast)


def draw(out):
    """Two panels share the same 30 equal-duration bins."""
    data = rows(out / "windows.csv")
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 555" width="960" height="555" role="img">',
           '<title>Пара 5 → 6. Темп и p99 по секундам зачёта</title>',
           '<rect width="960" height="555" fill="#fafbff"/>',
           '<g font-family="Segoe UI,Arial,sans-serif" fill="#17283c">']

    def label(x, y, text, size=15, color="#17283c", anchor="start"):
        svg.append(f'<text x="{x}" y="{y}" text-anchor="{anchor}" font-size="{size}" fill="{color}">{text}</text>')

    label(38, 40, "Пара 5 → 6    /    Последние пять секунд блока 6", 24)
    label(39, 67, "Серый фон отмечает время после последнего сквозного ID блока 6.", 15)
    colors = {5: "#1d6895", 6: "#b64020"}
    for i, x in [(5, 720), (6, 826)]:
        label(x, 41, f"●  Блок {i}", 17, colors[i])
    for y0, key, heading, ticks, scale in [(115, "n", "Завершено GET за секунду", [0, 250, 500, 750, 1000], 1),
                                             (341, "p99_ns", "p99 в пределах секунды, мс", [0, 3, 6, 9, 12], 1e6)]:
        label(39, y0-13, heading, 17)
        left = 80 + 28 * 25.020788319
        svg.append(f'<rect x="{left:.3f}" y="{y0}" width="{920-left:.3f}" height="144" fill="#e1e6ee"/>')
        for tick in ticks:
            y = int(y0+144*(1-tick/ticks[-1]))
            svg.append(f'<path d="M80 {y}H920" stroke="#c6d2de"/>')
            label(68, y+5, tick, 14, "#42586c", "end")
        for sec in (1, 5, 10, 15, 20, 25, 30):
            label(66+28*sec, y0+166, sec, 14, "#42586c", "middle")
        for i in [5, 6]:
            seq = [int(r[key])/scale for r in data if r["section"] == "201" and int(r["block"]) == i]
            need(len(seq) == 30 and max(seq) <= ticks[-1], "chart limits")
            xy = [(94+28*j, y0+144*(1-v/ticks[-1])) for j, v in enumerate(seq)]
            points = " ".join(f"{x},{y:.2f}" for x, y in xy)
            svg.append(f'<polyline points="{points}" stroke="{colors[i]}" stroke-width="2.6" fill="none"/>')
            for j, (x, y) in enumerate(xy):
                svg.append(f'<circle cx="{x}" cy="{y:.2f}" r="3" fill="{colors[i]}"><title>Блок {i}, секунда {j+1}, {seq[j]:g}</title></circle>')
        label(500, y0+189, "Секунда зачёта", 14, "#42586c", "middle")
    label(38, 545, "§202   ·   Секундные окна по завершению GET. Снимки CPU доступны только на границах блока.", 14)
    svg.append("</g></svg>")
    (out / "pair56.svg").write_bytes(("\n".join(svg)+"\n").encode())


def main(out):
    out.mkdir()
    need(sha(DATA / "coordinator/method.md") == METHOD, "method drift")
    checked(ATTEMPT / "source.json", SOURCE)
    info = threads(ATTEMPT, out)
    sizes = pace(out)
    crosscheck(out)
    contributions(out)
    draw(out)
    result = dict(section=202, new_gets=0, release_eligible=False, on_admitted=False,
                  source_sha256=SOURCE, method_sha256=METHOD, cpu_checks=info["published_rows_matched"],
                  independent_checks=checked(DATA / "tester/published-check.json",
                           "803cf48fea4c878b48a6cecf04c8e4930cdfac96661f9c35f882d703f0145663"), pace=sizes,
                  environment=environment())
    emit(out / "verification.json", result)
    emit(out / "control-design.json", design())
    print("Validated archived evidence only", sizes, result["cpu_checks"])


if __name__ == "__main__":
    main(Path(sys.argv[1]))
