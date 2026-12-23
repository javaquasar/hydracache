"""Post-run descriptive checks and plot. Use only after control205.py replay."""
import csv
from pathlib import Path
from statistics import median
import sys

dest = Path(sys.argv[1])


def read(name):
    with (dest/(name+".csv")).open() as stream:
        return list(csv.DictReader(stream))


def write(name, rows):
    with (dest/(name+".csv")).open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def shift(v):
    mid = len(v)//2
    return 100*(median(v[mid:])/median(v[:mid])-1)


positions = read("positions")
shifts = read("shifts")
series = read("series")
timeline = read("timeline")
sensitivity, details = [], []
for s in series:
    group = dict(series=s["series"], mode=s["mode"])
    rows = [p for p in positions if p["series"] == s["series"] and p["iterations"] == "10000000"]
    assert [int(r["index"]) for r in rows] == [2, 4, 9, 12, 13, 16, 21, 23]
    for metric in ("inner_cpu", "inner_wall", "outer_cpu", "outer_wall"):
        values = [int(p[metric]) for p in rows]
        sensitivity.append(dict(**group, metric=metric, first_ns=values[0], last_ns=values[-1],
                                other_six_median_ns=median(values[1:-1]), full_pct=shift(values),
                                without_2_and_23_pct=shift(values[1:-1])))
    subset = [p for p in timeline if p["series"] == s["series"]]
    parts = ("prev_finish_to_receive_ns", "store_ns", "check_ns", "prepare_ns",
             "hold_ns", "dispatch_ns", "startup_ns")
    total = {k: sum(int(p[k]) for p in subset) for k in parts}
    assert sum(total.values()) == int(s["gap_total_ns"])
    late = [int(p["start_late_ns"]) for p in subset if p["start_late_ns"]]
    details.append(dict(**group, **total, min_start_late_ns=min(late) if late else None,
                        max_start_late_ns=max(late) if late else None,
                        median_start_late_ns=median(late) if late else None))
write("sensitivity", sensitivity)
write("gap_parts", details)

svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="1040" height="625" viewBox="0 0 1040 625">',
       '<title>§205. Изменение медианы внутреннего времени потока между половинами серии</title>',
       '<rect width="1040" height="625" fill="#fbfcfd"/>',
       '<g font-family="Segoe UI,Arial,sans-serif" fill="#16293a" font-size="16">',
       '<text x="34" y="46" font-weight="bold" font-size="25">Вторая половина серии относительно первой</text>',
       '<text x="34" y="82">A — паузы по плану §204      B — выдача сразу после проверок      Правее нуля — медленнее</text>']
for j, label in enumerate(["Серия", "Пауза¹, мс", "10 млн итераций", "20 млн итераций"]):
    svg.append(f'<text x="{[34,117,344,725][j]}" y="130" font-weight="bold">{label}</text>')
for i in range(4):
    svg.append(f'<rect x="22" y="{148+i*99}" width="996" height="92" fill="#edf2f6"/>')
for axis in [490, 869]:
    for tick in [-20,-10,0,5]:
        x = axis+tick*9
        color = "#8093a2" if tick == 0 else "#d7dfe7"
        svg.append(f'<path d="M{x} 148v389" stroke="{color}" stroke-width="1"/>')
        svg.append(f'<text x="{x}" y="560" text-anchor="middle" fill="#465f71">{tick}%</text>')
for i, s in enumerate(series):
    y = 172+99*(i//2)+43*(i%2)
    color = "#006c84" if s["mode"] == "A" else "#a94c20"
    gap = format(int(s["gap_median_ns"])/1e6, ".3f").replace(".", ",")
    svg.append(f'<text x="36" y="{y+6}" fill="{color}" font-weight="bold">{i+1}   {s["mode"]}</text>')
    svg.append(f'<text x="160" y="{y+6}" text-anchor="middle">{gap}</text>')
    for axis, n in [(490, "10000000"), (869, "20000000")]:
        value, = [float(p["late_change_pct"]) for p in shifts if p["clock"] == "inner_cpu"
                  and p["series"] == s["series"] and p["iterations"] == n]
        assert -25 <= value <= 5
        end = axis+9*value
        label = f"{value:+.2f}%".replace(".", ",")
        svg.append(f'<path d="M{axis} {y}H{end:.3f}" stroke="{color}" stroke-width="12"/>')
        svg.append(f'<circle cx="{end:.3f}" cy="{y}" r="3" fill="{color}"/>')
        svg.append(f'<text x="{axis+131}" y="{y+6}" text-anchor="end">{label}</text>')
svg += ['<text x="34" y="600">¹ Медиана 23 промежутков. Изменение рассчитано по внутренним часам потока.</text>',
        '</g></svg>']
with (dest/"shifts.svg").open("xb") as file:
    file.write(("\n".join(svg)+"\n").encode())

# Remove the same one mirror pair in each series, for one length at a time.
contrasts = []
for k in ("inner_cpu", "inner_wall", "outer_cpu", "outer_wall"):
    for n in (10_000_000, 20_000_000):
        indices = [int(p["index"]) for p in positions if int(p["series"]) == 1
                   and int(p["iterations"]) == n and int(p["half"]) == 1]
        for first in indices:
            omitted = (first, 25-first)
            deltas = {}
            for s in range(1, 9):
                selected = [int(p[k]) for p in positions if int(p["series"]) == s
                            and int(p["iterations"]) == n and int(p["index"]) not in omitted]
                assert len(selected) == 6
                deltas[s] = shift(selected)
            diff = [deltas[a]-deltas[b] for a, b in ((1, 2), (4, 3), (6, 5), (7, 8))]
            contrasts.append(dict(metric=k, iterations=n, omit_first=first, omit_second=25-first,
                                  **{f"pair{i}_pp": x for i, x in enumerate(diff, 1)},
                                  positive=sum(x > 0 for x in diff), negative=sum(x < 0 for x in diff)))
write("omit_pairs", contrasts)
