"""Post-run descriptive comparison. Pair first and last, second and next-to-last, etc."""
from pathlib import Path
import sys
from analysis204 import METRICS, records, table
from control204 import require, replay


def change(a, b):
    return 100*(b/a-1)


def export(dest):
    positions = records(replay())
    pairs = []
    for a, b in zip(positions[:12], positions[12:][::-1], strict=True):
        n = a["iterations"]
        require(n == b["iterations"], "mirror")
        pair = dict(first=a["index"], second=b["index"], iterations=n)
        for key in METRICS:
            pair[key+"_first_ns"] = a[key]
            pair[key+"_second_ns"] = b[key]
            pair[key+"_change_pct"] = change(a[key], b[key])
        pairs.append(pair)
    table(dest/"mirrors.csv", pairs)
    work = [p for p in pairs if p["iterations"]]
    require(len(work) == 8, "pair count")
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="980" height="575" viewBox="0 0 980 575">',
           '<title>Время потока на итерацию в восьми зеркальных парах, §204</title>',
           '<rect width="980" height="575" fill="#fafbfc"/>',
           '<g font-family="Segoe UI,Arial,sans-serif" fill="#16293a" font-size="16">',
           '<text x="35" y="46" font-weight="bold" font-size="25">Время потока на итерацию, нс</text>',
           '<circle cx="42" cy="79" r="6" fill="#09698c"/>',
           '<text x="58" y="85">Первая половина</text>',
           '<rect x="244" y="73" width="12" height="12" fill="#ae491f"/>',
           '<text x="268" y="85">Вторая половина</text>',
           '<text x="35" y="133">Позиции</text><text x="137" y="133">Объём</text>',
           '<text x="935" y="133" text-anchor="end">Изменение</text>']
    def x(rate):
        return 250+(rate-.4)*4600

    def fmt(rate):
        return f"{rate:.2f}".replace(".", ",")

    bounds = [p[k]/p["iterations"] for p in work for k in ("inner_cpu_first_ns", "inner_cpu_second_ns")]
    require(min(bounds) >= .40 and max(bounds) <= .52, "check graph range")
    for tick in range(40, 53, 2):
        xx = x(tick/100)
        svg.append(f'<path d="M {xx} 145 v 348" stroke="#d8e0e6"/>')
        svg.append(f'<text x="{xx}" y="133" text-anchor="middle">{fmt(tick/100)}</text>')
    for i, p in enumerate(work):
        y = 166+44*i
        n = p["iterations"]
        a, b = [x(p[k]/n) for k in ("inner_cpu_first_ns", "inner_cpu_second_ns")]
        svg.extend([f'<text x="35" y="{y+5}">{p["first"]} → {p["second"]}</text>',
                    f'<text x="137" y="{y+5}">{n//1_000_000} млн</text>',
                    f'<path d="M {a} {y} H {b}" stroke="#7894a6" stroke-width="3"/>',
                    f'<circle cx="{a}" cy="{y}" r="6" fill="#09698c"/>',
                    f'<rect x="{b-5}" y="{y-5}" width="10" height="10" fill="#ae491f"/>',
                    f'<text x="935" y="{y+5}" text-anchor="end">{fmt(p["inner_cpu_change_pct"])}%</text>'])
    svg.extend(['<text x="35" y="533" fill="#496071">Внутренний интервал. Только непустые позиции одной серии на гостевом CPU 2.</text>',
                '</g></svg>'])
    with (dest/"mirrors.svg").open("xb") as file:
        file.write(("\n".join(svg)+"\n").encode())


if __name__ == "__main__":
    export(Path(sys.argv[1]))