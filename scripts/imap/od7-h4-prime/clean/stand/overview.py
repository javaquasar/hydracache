"""Make a self-contained offline view of the accepted observations."""
import argparse
import csv
import json
from pathlib import Path

PAGE = """<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>OD-7 · Чистое сравнение B и E · §175</title>
<style>
*{box-sizing:border-box}body{font:16px/1.48 system-ui,sans-serif;color:#142a3e;background:#f4f6f7;margin:0}
main{width:min(1120px,96%);margin:24px auto}section{border:1px solid #d6e0e5;border-radius:12px;background:white;padding:18px 22px;margin-top:16px}
h1,h2,p{margin:0 0 .6em}h1{font-size:clamp(23px,3vw,34px);line-height:1.15}h2{font-size:20px}
a{color:#145faf}header{padding:10px 4px}small,.hint{color:#485e73;font-size:14px}
label,select{font:inherit}select{color:#183949;border:1px solid #aebcc6;border-radius:6px;padding:6px 12px;background:#fff;margin:3px 4px}
.controls{display:flex;flex-wrap:wrap;gap:14px;margin:12px 0}.scroll{overflow:auto}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;white-space:nowrap;font-size:14px}
th,td{text-align:right;border-bottom:1px solid #e8edef;padding:7px 10px}th{font-size:13px;font-weight:600;background:#eff4f6}
th:first-child,td:first-child{text-align:left}.miss{color:#9e342b;background:#ffefeb;font-weight:650}.ok{color:#125f50;background:#e4f6ee}
.track{display:block;width:170px;height:12px;border-radius:2px;background:#ebeff3;position:relative;margin:0 0 0 auto}
.track i{position:absolute;top:0;bottom:0;background:#167869;border-radius:2px}.track i.bad{background:#be4939}
.track:after{content:'';position:absolute;left:50%;height:100%;width:1px;background:#162d40}
#summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(168px,1fr));gap:8px;margin:16px 0}
.card{padding:12px 16px;border-radius:9px}.card strong{display:block;font-size:24px}#legend{margin-top:14px}footer{padding:20px 4px}
@media(max-width:600px){section{padding:14px 10px}.controls{gap:4px}td,th{padding:6px}}
</style>
<main><header><small>HydraCache 0.75 &nbsp; / &nbsp; OD-7 &nbsp; / &nbsp; §175 &nbsp; / &nbsp; Диагностика AX42</small>
<h1>Повторяемость и эффект QUICKACK</h1>
<p>Owner GET, 128 Б. B отключает QUICKACK, E включает его для Value и подходящих WINDOW_UPDATE. Оба варианта используют один транспорт. Внутренние плечи A и B повторяют одну политику.</p>
<div id="summary"></div>
<div class="controls"><label>Режим <select id="mode"><option value="linux">Linux</option><option value="c1">C1</option></select></label>
<label>Выборка <select id="pop"><option value="all">Все GET</option><option value="follower_slot_0">Фолловер 0</option><option value="follower_slot_1">Фолловер 1</option></select></label>
<label>Начало отсчёта <select id="clock"><option value="reply_from_schedule">Расписание</option><option value="reply_from_sdk">Старт SDK</option></select></label></div>
<p class="hint">Конец интервала — первичный ответ. Калибровочные GET исключены. У каждого плеча своя выборка. Числа округлены только для показа.</p></header>
<section><h2>Проверка A/A по раундам</h2><p id="aaText"></p><div class="scroll" id="aa"></div>
<div class="hint" id="legend">Полоса показывает отклонение выбранного p99 второго плеча от первого. Центр равен нулю, края соответствуют ±5%. При выходе за шкалу точное отклонение указано рядом. Решение по паре учитывает все шесть p99.</div></section>
<section><h2>Сравнение на свежих тройках</h2><p id="effectText"></p><div class="scroll" id="effects"></div>
<p class="hint" id="drift"></p></section>
<section><h2>Редкие паузы C1</h2><p class="hint">Все владельцы, от старта SDK. Порог включительный. Это отдельный показатель, он не входит в допуск p99.</p>
<div class="scroll" id="rare"></div></section>
<section><h2>CPU и завершённые GET</h2><p class="hint">На один GET суммируются тики генератора и трёх участников. Темп учитывает дренаж. Значения включают все слоты.</p>
<div class="scroll" id="cpu"></div></section>
<footer><a href="../README.md">Выводы и ограничения</a> · <a href="../PROTOCOL.md">Условия</a> · <a href="roster.csv">Все позиции</a> · <a href="aa.csv">Шесть проверок</a> · <a href="arms.csv">Первичные сводки</a> · <a href="decision.json">Решение</a></footer>
</main><script>
"use strict";
const D = __BUNDLE__;
const el = id => document.getElementById(id);
const fmt = (x,k=3) => Number(x).toLocaleString("ru-RU",{minimumFractionDigits:k,maximumFractionDigits:k});
const ms = x => fmt(x/1e6);
const signed = (x,k=3) => (x>0?"+":"")+fmt(x,k);
function table(id, cols, rows){
 el(id).innerHTML = rows.length ? "<table><thead><tr>"+cols.map(x=>"<th>"+x+"</th>").join("")+"</tr></thead><tbody>"+rows.map(row=>"<tr>"+row.map(x=>"<td>"+x+"</td>").join("")+"</tr>").join("")+"</tbody></table>":"";
}
function band(pct,pass){
 const w = Math.min(50,Math.abs(pct)*10);
 return '<span class="track"><i class="'+(pass?'':'bad')+'" style="left:'+(pct<0?50-w:50)+'%;width:'+w+'%"></i></span>';
}
function paint(){
 const mode=el("mode").value,metric=el("pop").value+"/"+el("clock").value;
 const n=({all:'n',follower_slot_0:'n_f0',follower_slot_1:'n_f1'})[el("pop").value];
 const attempts=D.decision.attempts.filter(x=>x.mode===mode && x.phase==="aa");
 const labels={passed:'Пройдена',aa_miss:'Промах',withheld:'Не выдана',technical_stop:'Остановка',unissued:'Не выдана'};
 el("aaText").textContent="Завершено пар — "+attempts.filter(x=>x.p99).length+" из 8. Каждая политика требует 4/4.";
 table("aa",["Политика · раунд","GET в плече","A, мс","B, мс","Разница","Шкала ±5%","Все 6"],attempts.map(x=>{
  const id=x.policy+" · "+x.replicate;
  if(!x.p99)return [id,"—","—","—","—","",labels[x.status]];
  const p=x.p99[metric],pct=p.delta_ns*100/p.baseline_ns;
  return [id,fmt(D.arms.find(a=>a.name===x.attempt_id)[n],0),ms(p.baseline_ns),ms(p.candidate_ns),signed(pct)+"%",band(pct,p.within_5_percent),'<span class="'+(x.status==='passed'?'ok':'miss')+'">'+labels[x.status]+'</span>'];
 }));
 const complete=D.decision.comparison_complete[mode];
 const eff=D.decision.effects.filter(v=>v.mode===mode);
 el("effectText").textContent=complete?"Знак разности E минус B. Отрицательная величина означает меньший p99 у E. Допуск ±5% относится только к A/A.":"Полного допуска или двух завершённых обходов нет. Оценка эффекта режима не выносится.";
 const rows=[];
 if(complete)for(const e of eff)for(const a of ["A","B"]){
  const m=e.p99[a][metric];
  rows.push([e.process_order.join(" → ")+" · "+a,e.order,ms(m.baseline_ns),ms(m.candidate_ns),signed(m.delta_ns/1e6),signed(m.delta_ns*100/m.baseline_ns,2)+"%"]);
 }
 table("effects",["Порядок · плечо","Блоки","B, мс","E, мс","E − B, мс","К B"],rows);
 el("drift").textContent=complete?"Изменение разности между обходами по плечам "+["A","B"].map(a=>a+" "+signed((eff[1].p99[a][metric].delta_ns-eff[0].p99[a][metric].delta_ns)/1e3,1)+" мкс").join(", ")+".":"";
 table("rare",["Позиция · плечо","GET","≥25 мс","≥40 мс","p99,99, мс"],D.arms.filter(a=>a.mode==="c1").map(a=>[a.name+" · "+a.arm,fmt(a.sdk_n,0),a.sdk_ge_25_ms,a.sdk_ge_40_ms,ms(a.sdk_p9999_ns)]));
 table("cpu",["Позиция · плечо","CPU, мкс/GET","Генератор, мкс/GET","GET/с","Макс. дренаж, мс"],D.arms.filter(a=>a.mode===mode).map(a=>[a.name+" · "+a.arm,fmt(a.cpu_ns_per_get/1000,1),fmt(a.generator_cpu_ns_per_get/1000,1),fmt(a.completed_per_s,1),ms(a.max_drain_ns)]));
}
el("summary").innerHTML=["B-linux","E-linux","B-c1","E-c1"].map(key=>{
 const a=D.decision.aa[key];
 return '<div class="card '+(a.passed===4?'ok':'miss')+'">'+key.replace("-linux"," / Linux").replace("-c1"," / C1")+'<strong>'+a.passed+' из 4</strong>'+(a.failed?'Промах A/A':a.passed===4?'A/A пройдены':'Серия неполна')+'</div>';
}).join("");
for(const id of ["mode","pop","clock"])el(id).addEventListener("change",paint);
paint();
</script></html>
"""


def build(source, dest):
    with (source/'arms.csv').open(encoding='utf8') as f:
        arms = [r for r in csv.DictReader(f) if r['phase'] != 'calibration']
    decision = json.loads((source/'decision.json').read_bytes())
    payload = json.dumps(dict(arms=arms, decision=decision), separators=(',', ':'), allow_nan=False)
    assert '<' not in payload and '>' not in payload
    with dest.open('x',encoding='utf8') as f:
        f.write(PAGE.replace('__BUNDLE__',payload))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path)
    parser.add_argument('dest',type=Path)
    args = parser.parse_args()
    build(args.source,args.dest)
