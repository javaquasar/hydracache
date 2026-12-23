"""One-file local plot and SDK order inspection for §176a."""
import json
import sys
from pathlib import Path
from publish import rows

VIEW = """<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>OD-7 · §176а · Порядок GET</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f2f5f8;color:#182a3f;font:16px/1.5 system-ui,sans-serif}
main{width:min(1120px,96%);margin:22px auto}section,header{background:#fff;margin-bottom:14px;border:1px solid #d5deea;border-radius:12px;padding:20px}
h1,h2,p{margin:0 0 10px}h1{font-size:clamp(22px,3vw,34px)}h2{font-size:20px}
small,.hint{color:#495f75}a{color:#015b91}select{font-size:16px;padding:8px;max-width:100%}label{display:inline-grid;margin:3px 12px 3px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:17px 0}
.grid strong{display:block;font-size:26px;font-variant-numeric:tabular-nums}.grid div{background:#f3f6f9;padding:12px;border-radius:8px}
.scroll{overflow:auto}svg{display:block;width:100%;min-width:620px}table{border-collapse:collapse;min-width:630px;width:100%;font-variant-numeric:tabular-nums}
th,td{text-align:right;border-bottom:1px solid #e0e6eb;padding:5px 12px}th{background:#eef3f8}tr.mark{background:#fff1cf}
#state{font-weight:600}footer{margin:10px 0 42px}#legend b{margin-right:15px}
</style>
<main><header><small>HydraCache 0.75 · OD-7 · §176а · 18 декабря 2026 г.</small>
<h1>Порядок GET на трёх локальных процессах</h1>
<p>Четыре отдельные тройки S2 завершили 53 248 GET с проверкой ключей и значений. Опыт проверяет работу фикстуры. Эффект на p99 пока неизвестен.</p>
<label>Попытка<select id="case"></select></label>
<label>Фаза<select id="phase"><option value="measurement">Измерение</option><option value="warmup">Прогрев</option></select></label>
<div id="stats" class="grid"></div><div id="state" aria-live="polite"></div></header>
<section><h2>Сколько вызовов SDK ещё ждут ответа</h2>
<p id="legend"><b style="color:#1364ab">F0</b><b style="color:#aa4c17">F1</b><b style="color:#167153">L2</b></p>
<div class="scroll"><svg id="chart" viewBox="0 0 950 245" role="img" aria-label="Число вызовов без ответа по владельцу и времени"></svg></div>
<p class="hint">Срез каждые 0,5 с и при последнем выпуске. Масштаб подбирается для каждой фазы. Пик в карточке относится к счётчику контроллера. В снимках показаны только запросы между стартом SDK и ответом.</p>
</section>
<section><h2>Как в cap4 возникла серия из пяти стартов</h2>
<p>Фрагмент полного темпа, попытка 03. Вызов 5824 начался на 4,979 мс позже своего срока. Он оказался перед четырьмя обращениями к F1. Выделены пять последовательных стартов SDK.</p>
<div class="scroll"><table><thead><tr><th>Место с нуля</th><th>ID по плану</th><th>Узел</th><th>ID по старту</th><th>Узел</th><th>До SDK, мкс</th></tr></thead><tbody id="window"></tbody></table></div>
<p class="hint">Номер относится к слоту cap4. Старт SDK не определяет время прихода на сервер.</p></section>
<footer><a href="../README.md">Выводы</a> · <a href="../PROTOCOL.md">Протокол</a> · <a href="phases.csv">Все фазы</a> · <a href="queue.csv">Очередь</a> · <a href="cohorts.csv">Все 12 288 ID</a></footer>
</main><script>
const data=__PAYLOAD__, el=id=>document.getElementById(id);
const fmt=x=>Number(x).toLocaleString('ru-RU'),key=r=>r.run+'-'+r.variant;
const names={loopback01:'01 · общий кластер · 100%',loopback02:'02 · новая тройка · 100%',loopback03:'03 · новая тройка · 100%',loopback04:'04 · новая тройка · 25%',loopback05:'05 · новая тройка · 25%'};
const choices=data.phases.filter(r=>r.phase==='measurement').reverse();
el('case').innerHTML=choices.map(r=>'<option value="'+key(r)+'">'+names[r.run]+' · '+r.variant+'</option>').join('');
el('case').value='loopback03-cap4';
function draw(){
 const selected=r=>key(r)===el('case').value&&r.phase===el('phase').value;
 const metric=data.phases.find(selected),rows=data.queue.filter(selected);
 const boxes=[['Успешные GET',fmt(metric.completed)+' / '+fmt(metric.planned)],['Пик в полёте',fmt(metric.peak_active)],['Инверсии старта SDK',metric.sdk_adjacent_drops],['5+ по плану / по SDK',metric.planned_deep_in_admitted+' / '+metric.sdk_deep]];
 el('stats').innerHTML=boxes.map(b=>'<div><small>'+b[0]+'</small><strong>'+b[1]+'</strong></div>').join('');
 const ok=metric.passed==='True';
 el('state').style.color=ok?'#176346':'#9c3a0d';
 el('state').textContent=ok?'Все операции фазы завершены.':'Остановка до допуска ID '+metric.first_failed_id+' при лимите 1 024. Показаны данные до отказа.';
 const series=[['f0','#1364ab'],['f1','#aa4c17'],['l2','#167153']];
 const peak=Math.max(2,...rows.flatMap(r=>series.map(([k])=>+r[k]))),max=2*Math.ceil(peak/2);
 const end=Number(rows.at(-1).t_ns),x=n=>60+855*n/end,y=n=>198-176*n/max;
 let html='';
 for(const a of [0,.5,1])html+='<line x1="60" x2="915" y1="'+y(a*max)+'" y2="'+y(a*max)+'" stroke="#d4dfe8"/><text x="50" y="'+(y(a*max)+5)+'" text-anchor="end">'+fmt(a*max)+'</text>';
 for(let i=0;i<5;i++)html+='<text x="'+x(end*i/4)+'" y="228" text-anchor="middle">'+(end*i/4e9).toFixed(2).replace('.',',')+' с</text>';
 for(const [k,c] of series){
  html+='<polyline stroke="'+c+'" stroke-width="2.4" fill="none" points="'+rows.map(r=>x(r.t_ns)+','+y(r[k])).join(' ')+'"/>';
  html+=rows.map(r=>'<circle fill="'+c+'" r="3" cx="'+x(r.t_ns)+'" cy="'+y(r[k])+'"><title>'+k.toUpperCase()+' · '+(+r.t_ns/1e9).toFixed(3)+' с · '+r[k]+' GET</title></circle>').join('');
 }
 el('chart').innerHTML=html;
}
const slot=n=>['F0','F1','L2'][+n];
el('window').innerHTML=data.window.map(r=>'<tr class="'+(r.rank>=5832&&r.rank<=5836?'mark':'')+'">'+[r.rank,r.scheduled_id,slot(r.scheduled_owner),r.actual_id,slot(r.actual_owner),(r.pre_ns/1000).toFixed(3).replace('.',',')].map(t=>'<td>'+t+'</td>').join('')+'</tr>').join('');
el('case').addEventListener('change',draw);el('phase').addEventListener('change',draw);draw();
</script></html>
"""

if __name__ == "__main__":
    folder = Path(sys.argv[1])
    payload = dict(phases=rows(folder, "phases"), queue=rows(folder, "queue"), window=rows(folder, "sdk-window"))
    with (folder / "overview.html").open("x", encoding="utf-8", newline="") as stream:
        stream.write(VIEW.replace("__PAYLOAD__", json.dumps(payload, separators=(",", ":")).replace("<", "\\u003c")))
