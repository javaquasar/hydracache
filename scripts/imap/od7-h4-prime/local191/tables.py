import json
from pathlib import Path
import sys


def describe(section):
    data=json.loads((section/'summary.json').read_bytes())
    counters=json.loads((section/'counters.json').read_bytes())
    first=json.loads((section/'historical-summary.json').read_bytes())
    def fmt(number):
        return f'{number:.3f}'.replace('.', ',')
    def pct(number):
        return f'{number:+.2f}%'.replace('.', ',')
    out=['# §191 · Измерения C1 без R9', '',
        '[Итог](README.md) · [Ревью](REVIEW.md) · [Протокол](design.md) · [Пересчёт](REPLAY.md)',
        '', '## Повтор 09–14 и отдельная пара 17–18', '',
        'Задержки приведены в мс. Зачёт определяется временем завершения. В каждом окне 2 с прогрева и 30 с измерения. В общей задержке учитывается время от планового срока до первичного ответа. Интервал SDK начинается в момент вызова. Оба ранга вычислены по одним ID раздельно.', '',
        '| № | Вариант | Лидер | GET | GET/с | p50 | p99 | p99 SDK | p99 слота 0 | 1 | 2 |',
        '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for a in data['arms']:
        fields=[a['name'],a['variant'],str(a['leader']),str(a['completed']),fmt(a['rate'])]
        fields.extend(fmt(x/1e6) for x in [a['all'][k] for k in ['p50','p99','sdk99']]+[s['p99'] for s in a['slots']])
        out.append('| '+' | '.join(fields)+' |')
    out+=['','## Сопоставление на одних ID', '',
          'A — исходные маски без опроса, B — опрос, C — опрос и закрепление группы grid, D — те же маски и кампания слота 0. Все разницы ориентированы от первого варианта ко второму, независимо от порядка их выполнения. Для частоты и общего p99 взято полное окно. Остальные ранги пересчитаны на пересечении зачётных ID двух плеч. Пара 17→18 и сравнение через разрыв серии описательные. У 01–08 наблюдения CPU не дошли до конца. Их строки приведены для сопоставления распределений GET.', '',
          '| № | Пара | GET/с | p99 окна | p99 общих ID | SDK | Слот 0 | 1 | 2 | 0 относительно 1 | 2 относительно 1 |',
          '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for src in [first,data]:
        for c in src['contrasts']:
            cols=[c['rate_pct'],c['whole_pct']['p99'],c['matched_pct']['p99'],c['matched_pct']['sdk99']]
            cols+=[s['p99'] for s in c['slot_pct']]+[c['relative_to_1'][k]['p99'] for k in [0,2]]
            out.append('| '+'→'.join(c['arms'])+' | '+c['pair']+' | '+' | '.join(map(pct,cols))+' |')
    out+=['', '## Потоки и медленные вызовы', '',
          'Медленный вызов достигает p99 своего окна. В таблице приведены частоты вынужденных переключений в секунду для интервалов, пересекающих такой вызов SDK, и остальных полных интервалов. Последние два столбца показывают количество смен последнего наблюдавшегося CPU между снимками группы grid и максимальный шаг опроса. Для наблюдения учитывается только время внутри окна. Снимки без соседней границы не экстраполируются.', '',
          '| № | Интервалы с / без | Grid с / без | Клиент с / без | Остальные потоки серверов с / без | Смены CPU | Шаг, мс |',
          '|---|---:|---:|---:|---:|---:|---:|']
    for row in counters:
        a=next(a for a in data['arms'] if a['name']==row['name'])
        labels=['overlap','no_overlap']
        cols=[row['name'],' / '.join(str(row['grid'][l]['bins']) for l in labels)]
        cols.extend(' / '.join(fmt(row[k][l]['invol_per_s']) for l in labels) for k in ['grid','client','other'])
        cols.extend([str(row['grid']['all']['migrations']),fmt(a['scheduler']['max_gap']/1e6)])
        out.append('| '+' | '.join(cols)+' |')
    return '\n'.join(out)+'\n'


if __name__ == '__main__':
    print(describe(Path(sys.argv[1])), end='')
