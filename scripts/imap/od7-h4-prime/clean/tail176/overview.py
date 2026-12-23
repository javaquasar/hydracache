"""Generate the standalone view from the public tables. No dependencies or network."""
import csv
import json
from pathlib import Path
import sys


def data(folder):
    def load(name, fields, choose=lambda row: True):
        with (folder / (name + ".csv")).open(encoding="utf-8") as f:
            return [{k: int(r[k]) if r[k].lstrip("-").isdigit() else r[k]
                     for k in fields.split()} for r in csv.DictReader(f) if choose(r)]
    return dict(steps=load("steps", "phase role level n sdk_tail active_same sdk_median_ns inside_tail",
                           lambda r: r["role"] == "follower"),
                zones=load("partition", "phase group inside n sdk_tail"),
                periods=load("periods","phase method period_ms shift_ms radius_ms n inside sdk_tail sdk_inside",
                             lambda r: r["state"] == "no_same" and r["radius_ms"] == "2"),
                ids=load("residual-321", "round_id block arm id owner sdk_ns pre_ns phase_ns state zone "
                         "other later_same later_other held_block_distance_ns"))


PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OD-7 · §176 · Хвост Linux</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f2f5f8;color:#142e40;font:16px/1.5 system-ui,sans-serif}
main{width:min(1160px,96%);margin:24px auto}section,header{background:white;border:1px solid #d5dfe6;border-radius:12px;padding:22px;margin-bottom:16px}
h1,h2,p{margin:0 0 10px}h1{font-size:clamp(23px,3vw,34px);line-height:1.2}h2{font-size:20px}a{color:#035d84}small,.hint{color:#445e6f;font-size:14px}
label,select{font-size:15px}select{border:1px solid #b5c5ce;padding:7px;border-radius:6px;color:#143143;background:#fff}
.row{display:flex;gap:12px;flex-wrap:wrap;justify-content:space-between;align-items:center;margin-bottom:15px}
.strip{display:flex;overflow:hidden;height:23px;border-radius:5px;margin:12px 0}.legend{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px}
.card{padding:9px 12px;border-left:5px solid;background:#f6f8fa}.card b{display:block;font-size:20px}
.scroll{overflow:auto}#list{max-height:440px}table{border-collapse:collapse;min-width:100%;font-variant-numeric:tabular-nums;font-size:14px}
td,th{padding:7px 8px;white-space:nowrap;text-align:right;border-bottom:1px solid #e3eaee}th{position:sticky;top:0;background:#ebf1f5}td:first-child,th:first-child{text-align:left}
tbody tr:hover{background:#f3f8f9}.bar{height:11px;width:150px;background:#e6edf2;border-radius:3px;overflow:hidden}.bar i{display:block;height:100%;background:#167f78}
#plot{display:block;width:100%;min-width:680px}svg text{font:14px system-ui;fill:#415664}
strong{color:#085d5c}.count{font-size:18px;font-weight:650}footer{margin:15px 3px 36px}
@media(max-width:680px){section,header{padding:14px}main{margin-top:8px}}
</style>
<main><header><small>HydraCache 0.75　/　OD-7　/　§176　/　18.12.2026</small>
<h1>Почему GET попадают в хвост Linux</h1>
<p>Политика E, owner GET 128 Б. Порог для каждого плеча — общий p99 от старта SDK. Позиция 5+ означает пятый и следующие GET подряд к одному фолловеру.</p>
<div class="row"><label>Выборка для разделов 1 и 2 <select id="sample"><option value="comparison">Сравнение B и E · только E</option><option value="aa">Контроль A/A · только E</option></select></label><span class="count" id="totals"></span></div>
<div class="strip" id="strip"></div><div class="legend" id="cards"></div>
<p class="hint">Группы не пересекаются. Сначала выделены все GET в окнах ±2 мс с периодом 750 мс. Остальные распределены по серии и наличию незавершённого вызова к тому же владельцу при старте.</p></header>
<section><h2>1. Чем длиннее серия к фолловеру, тем чаще GET попадает в хвост</h2>
<div id="series" class="scroll"></div>
<p class="hint">Знаменатель — все GET на указанной позиции у обоих фолловеров. Длина полосы соответствует доле от 0 до 40%. Перекрытие вызовов на клиенте не локализует очередь на сервере.</p></section>
<section><h2>2. Периодичность задержек без активного вызова к тому же владельцу</h2>
<p id="summary"></p><div id="periods" class="scroll"></div>
<p class="hint">Для каждого блока окна получены из семи остальных. В проверке по времени использованы первые два блока для выбора окон и последние шесть для подсчёта. Данные прогрева относятся к тем же процессам. По этим часам нельзя установить, что именно делал сервер.</p></section>
<section><h2>3. Разбор 321 GET из основного сравнения</h2>
<p>Каждая точка — один хвостовой GET. Фаза отсчитана от начала измерения блока 0 внутри каждой тройки. Окна у разных троек различаются.</p>
<div class="row"><label>Порядок <select id="order"><option value="">Оба</option><option value="1">B → E</option><option value="2">E → B</option></select></label>
<label>Владелец <select id="slot"><option value="">Все</option><option value="0">Фолловер 0</option><option value="1">Фолловер 1</option><option value="2">Лидер</option></select></label>
<label>На старте <select id="state"><option value="">Все</option><option value="empty">Нет активных</option><option value="other">Другие владельцы</option></select></label>
<label>Окно <select id="zone"><option value="">Все</option><option value="inside">Внутри</option><option value="outside">Вне</option></select></label></div>
<div class="scroll"><svg id="plot" viewBox="0 0 1000 244" role="img" aria-label="Время ответа SDK по фазе запланированного старта"></svg></div>
<div class="row"><span id="selected" class="count"></span><span class="hint"><b style="color:#08766f">● В окне</b>　<b style="color:#aa5224">● Вне окна</b>　В таблице сначала самые долгие GET.</span></div>
<div id="list" class="scroll"></div>
<p class="hint">«До SDK» — время от плановой выдачи до старта вызова. Следующие вызовы начались после старта выбранного GET и до его ответа. Блоки и ID нумеруются с нуля.</p></section>
<footer><a href="../README.md">Выводы</a> · <a href="../PERIODS.md">Методика</a> · <a href="residual-321.csv">Все 321 ID</a> · <a href="outside-33.csv">33 вне окон</a> · <a href="periods.csv">Контроли периодов</a></footer></main>
<script>
const D = __DATA__;
const el=id=>document.getElementById(id);
const fmt=(x,n=0)=>x.toLocaleString("ru-RU",{minimumFractionDigits:n,maximumFractionDigits:n});
const pct=(a,b)=>b?fmt(100*a/b,2)+"%":"—";
const sum=(a,f)=>a.reduce((s,r)=>s+r[f],0);
const table=(id,head,rows)=>el(id).innerHTML="<table><thead><tr>"+head.map(x=>"<th>"+x+"</th>").join("")+"</tr></thead><tbody>"+rows.map(row=>"<tr>"+row.map(x=>"<td>"+x+"</td>").join("")+"</tr>").join("")+"</tbody></table>";
function totals(){
 const selected=el("sample").value, filter=r=>r.phase===selected;
 const z=D.zones.filter(filter),n=sum(z,"n"),t=sum(z,"sdk_tail");
 const cards=[["Окна 750 мс","#08766f",r=>r.inside],["Пятые и далее вне окон","#355b98",r=>!r.inside&&r.group==="same_deep"],
 ["Прочие с перекрытием вне окон","#907339",r=>!r.inside&&r.group==="same_rest"],["Без перекрытия вне окон","#aa5224",r=>!r.inside&&["empty","other"].includes(r.group)]];
 el("totals").textContent=fmt(t)+" в хвосте из "+fmt(n)+" GET";
 el("cards").innerHTML=el("strip").innerHTML="";
 for(const [name,color,select] of cards){
  const v=sum(z.filter(select),"sdk_tail");
  el("strip").innerHTML+='<div style="background:'+color+';width:'+v*100/t+'%"></div>';
  el("cards").innerHTML+='<div class="card" style="border-color:'+color+'"><b>'+fmt(v)+' · '+pct(v,t)+'</b>'+name+'</div>';
 }
 table("series",["Позиция","Всего GET","Уже активен","Медиана SDK, мкс","В хвосте","Доля","0–40%"],D.steps.filter(filter).map(r=>[
  r.level===5?"5+":r.level,fmt(r.n),fmt(r.active_same),fmt(r.sdk_median_ns/1000,1),fmt(r.sdk_tail),pct(r.sdk_tail,r.n),
  '<div class="bar"><i style="width:'+r.sdk_tail/r.n*250+'%"></i></div>']));
 const ps=D.periods.filter(filter),a=ps.find(r=>r.method==="held_block"&&!r.shift_ms);
 el("summary").innerHTML="В узкие окна попали <strong>"+a.sdk_inside+" из "+a.sdk_tail+" хвостовых GET ("+pct(a.sdk_inside,a.sdk_tail)+")</strong>. На эти окна приходится "+pct(a.inside,a.n)+" всех стартов исследуемой группы.";
 const label={held_block:"Семь других блоков",forward:"Первые два блока",warmup:"Только прогрев"};
 table("periods",["По каким данным","Период, мс","Сдвиг, мс","GET в окнах / всего","Хвосты в окнах / всего","Риск внутри","Риск снаружи"],ps.filter(r=>!r.shift_ms||r.method==="held_block").map(r=>[
  label[r.method],r.period_ms,r.shift_ms,fmt(r.inside)+" / "+fmt(r.n),r.sdk_inside+" / "+r.sdk_tail,
  pct(r.sdk_inside,r.inside),pct(r.sdk_tail-r.sdk_inside,r.n-r.inside)]));
}
function detail(){
 const match=(id,x)=>el(id).value===""||el(id).value===String(x);
 const a=D.ids.filter(r=>match("order",r.round_id)&&match("slot",r.owner)&&match("state",r.state)&&match("zone",r.zone)).sort((x,y)=>y.sdk_ns-x.sdk_ns);
 const slot=r=>["F0","F1","Лидер"][r.owner];
 let svg="";
 for(let i=0;i<=6;i++){let x=58+i*152;svg+='<path d="M'+x+' 10v189" stroke="#d7e1e9"/><text x="'+x+'" y="217" text-anchor="middle">'+i*125+'</text>';}
 for(let i=1;i<=3;i++){let y=199-(i-1)*90;svg+='<path d="M58 '+y+'h912" stroke="#d7e1e9"/><text x="12" y="'+(y+5)+'">'+i+' мс</text>';}
 for(const r of a){let x=58+912*r.phase_ns/750000000,y=199-90*(r.sdk_ns/1e6-1);
  svg+='<circle cx="'+x+'" cy="'+y+'" r="3.3" opacity=".72" fill="'+(r.zone==="inside"?"#08766f":"#aa5224")+'"><title>Проход '+r.round_id+' · блок '+r.block+' · ID '+r.id+' · '+slot(r)+' · '+fmt(r.sdk_ns/1e6,3)+' мс</title></circle>';}
 el("plot").innerHTML=svg+'<text x="513" y="239" text-anchor="middle">Фаза планового старта, мс</text>';
 el("selected").textContent="Выбрано "+a.length+" из "+D.ids.length+" · без активных на старте "+a.filter(r=>!r.other).length;
 table("list",["Проход","Блок","ID","Узел","SDK, мс","До SDK, мкс","Другие на старте","Позднее к тому же","Позднее к другим","В окне"],a.map(r=>[
  r.round_id,r.block,r.id,slot(r),fmt(r.sdk_ns/1e6,3),fmt(r.pre_ns/1000,1),r.other,r.later_same,r.later_other,r.zone==="inside"?"Да":"Нет"]));
}
el("sample").addEventListener("change",totals);
for(const id of ["order","slot","state","zone"])el(id).addEventListener("change",detail);
totals();detail();
</script></html>
"""

if __name__ == "__main__":
    root = Path(sys.argv[1])
    payload = json.dumps(data(root), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    with (root / "overview.html").open("x", encoding="utf-8", newline="") as stream:
        stream.write(PAGE.replace("__DATA__", payload.replace("<", "\\u003c")))
