"""Two descriptive views with distinct axes, units, and thresholds."""
def plot(dest, data, ids, cuts, runs):
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="1140" height="725" viewBox="0 0 1140 725">',
             '<title>Фиксированная работа по позициям и устойчивый дефицит темпа в C1</title>',
             '<rect width="1140" height="725" fill="#fbfcfd"/>',
             '<g font-family="Segoe UI,Arial,sans-serif" fill="#16293a" font-size="16">']

    def label(x, y, value, size=16, color="#16293a", weight=400, align="start"):
        parts.append(f'<text x="{x}" y="{y}" text-anchor="{align}" font-size="{size}" '
                     f'font-weight="{weight}" fill="{color}">{value}</text>')

    def tile(x, y, w, h, color):
        parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="3" fill="{color}"/>')

    label(30, 45, "§205   Время потока в каждой непустой позиции", 25, weight=700)
    label(30, 77, "Отношение к медиане семи других серий в той же позиции. Выделено превышение от 10%.")
    label(30, 119, "Серия", 15)
    for j, idx in enumerate(ids):
        label(162+j*60, 119, idx, 15, align="middle")
    for row, s in enumerate((7, 8, 3)):
        y = 132+row*48
        label(30, y+28, f'{data[s, 2]["mode"]}{s}', 19, weight=700)
        for j, idx in enumerate(ids):
            x = 133+j*60
            ratio = float(data[s, idx]["inner_cpu_peer_ratio"])
            color = "#8b3912" if ratio >= 2 else "#ffc681" if ratio >= 1.1 else "#e4ecf1"
            tile(x, y, 58, 43, color)
            label(x+29, y+27, f"{ratio:.2f}".replace(".", ","), 15,
                  "#ffffff" if ratio >= 2 else "#16293a", 600, "middle")
    label(30, 304, "Нулевая работа пропущена. Ширина ячейки обозначает одну позицию, независимо от длительности.", 15)
    label(30, 371, "§201   Снижение темпа C1 после первой зачётной секунды", 25, weight=700)
    label(30, 403, "Выделены эпизоды от трёх секунд подряд с дефицитом завершений от 10% в блоке с бо́льшим p99.")
    label(30, 442, "Пара", 15)
    for i in range(2, 31):
        label(149+32*(i-2), 442, i, 14, align="middle")
    label(1093, 442, "Секунд", 15, align="middle")
    focus = [r for r in runs if r["removed_s"] == "1" and r["cutoff_pct"] == "10"]
    assert len(focus) == 4
    for j, r in enumerate(focus):
        y = 455+j*44
        selected = set()
        for span in r["sustained"].split():
            low, high = map(int, span.split("-"))
            selected.update(range(low, high+1))
        assert len(selected) == int(r["sustained_seconds"])
        label(30, y+25, r["pair"].replace("-", " → "), 17, weight=600)
        for i in range(2, 31):
            tile(134+32*(i-2), y, 30, 37, "#007777" if i in selected else "#e4ecf1")
        label(1093, y+25, f"{len(selected)}/29", 16, align="middle")
    label(30, 665, "Серый цвет включает одиночные и двухсекундные отклонения. Счёт начинается после прогрева.", 15)
    label(30, 694, "Оси и метрики двух графиков различаются. Сходство формы не устанавливает общую причину.", 15)
    parts.append("</g></svg>")
    with (dest/"comparison.svg").open("xb") as stream:
        stream.write(("\n".join(parts)+"\n").encode())
