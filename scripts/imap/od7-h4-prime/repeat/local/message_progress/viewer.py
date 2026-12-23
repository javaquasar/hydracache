"""Build the portable §169 viewer using only verified aggregates."""
from pathlib import Path
import argparse
import csv
import json

from common import need


def table(folder, name):
    with (folder / name).open(encoding="utf-8") as file:
        return list(csv.DictReader(file))


def model(folder):
    data = {}
    for z in table(folder, "stages.csv"):
        key = z["selection"]
        if key not in ("owner_wait.delta_x5", "schedule.delta_x5", "all"):
            continue
        name = z["metric"]
        if name not in ("schedule", "owner_wait", "http_pair", "ack_phase", "both_ready_to_submit",
                        "both_envelope_to_step", "release_to_resume", "other_local"):
            continue
        item = data.setdefault(z["run"], {}).setdefault(z["role"]+"."+key.split(".")[0], {})
        need(item.setdefault("n", int(z["n"])) == int(z["n"]), "cohort mismatch")
        item[name] = int(z["total"]) / item["n"] / (1000 if key == "all" else 5000)
    for z in table(folder, "coverage.csv"):
        item = data[z["run"]]["follower."+z["selection"]]
        need(item["n"] == int(z["n"]), "I/O count")
        item[z["direction"]] = [int(z["exclusive"]), int(z["majority_submit_to_epoll"]),
                                int(z["majority_waker_to_poll"]), int(z["packets"])]
    return data


PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>OD-7 · Из чего складывалось ожидание ReadIndex</title>
<style>
*{box-sizing:border-box}body{margin:0;color:#142e40;background:#f5f6f2;font:16px/1.53 system-ui,sans-serif}
main{max-width:1090px;margin:auto;padding:36px 20px 60px}h1{font-size:clamp(26px,4vw,39px);line-height:1.15;letter-spacing:-.03em;margin:12px 0}
h2{font-size:19px;margin:6px 0 16px}p{max-width:86ch} .over{font-size:13px;font-weight:700;letter-spacing:.1em;color:#00746b}
.controls,.tiles{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin:22px 0}
label{font-weight:550;font-size:14px}select{font:inherit;color:#132e40;padding:10px;width:100%;margin-top:5px;border:1px solid #96aeb7;border-radius:6px;background:white}
section,.tile{background:white;border:1px solid #d5dfdf;border-radius:12px;padding:20px;margin-top:12px}.tile{margin:0;padding:16px}
strong{font-variant-numeric:tabular-nums} .tile strong{display:block;font-size:clamp(20px,3vw,31px);color:#006d65}
.row{display:grid;grid-template-columns:minmax(190px,32%) 1fr 112px;align-items:center;gap:12px;padding:10px 0;border-top:1px solid #e8eded}
.track{height:16px;background:#f1f5f5;position:relative;border-radius:4px;overflow:hidden}.track i{display:block;height:100%;position:absolute}
.track b{height:100%;position:absolute;width:1px;background:#516971;z-index:1}.row strong{text-align:right}
small,.small{font-size:14px;color:#425969}.note{border-left:4px solid #c78031;padding-left:13px}
a{color:#006d65}footer{margin-top:20px}a:focus,select:focus{outline:3px solid #c78031}#io p{margin:9px 0}
@media(max-width:680px){main{padding:24px 12px}.tiles,.controls{grid-template-columns:1fr;gap:8px}.tile{display:flex;justify-content:space-between;align-items:center}.row{grid-template-columns:1fr auto}.track{grid-row:2;grid-column:span 2}.tile strong{font-size:19px}}
</style></head>
<body><main><div class="over">HYDRACACHE 0.75 &nbsp; / &nbsp; OD-7 &nbsp; / &nbsp; §169</div>
<h1>Из чего складывалось ожидание ReadIndex</h1>
<p>Архивы H6 · 249 856 GET. Сравните долгие ожидания доказательства с медленными ответами клиенту. Linux и Tokio обозначают таймер генератора.</p>
<div class="controls">
<label>Серия<select id="run"><option value="C1">C1</option><option value="L">Linux</option><option value="T">Tokio</option><option value="Lr">Linux · повтор</option><option value="Tr">Tokio · повтор</option><option value="K">Калибровка</option><option value="Kr">Калибровка · повтор</option></select></label>
<label>Роль владельца<select id="role"><option value="follower">Фолловер</option><option value="leader">Лидер</option></select></label>
<label>Выборка<select id="group"><option value="owner_wait">Хвост ожидания ReadIndex</option><option value="schedule">Хвост от расписания</option><option value="all">Все GET этой роли</option></select></label></div>
<div aria-live="polite" id="panel"></div>
<p class="note">В HTTP входят работа отправителя, передача, ожидание исполнения получателя и разбор сообщения. Времени первого опроса готовой задачи в архиве нет.</p>
<footer><a href="RESULTS.md">Разбор</a> · <a href="PROTOCOL.md">Методика</a> · <a href="stages.csv">Стадии</a> · <a href="coverage.csv">Покрытие</a></footer>
</main><script>
"use strict";
const data=__DATA__;
const get=id=>document.getElementById(id);
const fmt=x=>x.toLocaleString("ru-RU",{minimumFractionDigits:2,maximumFractionDigits:2});
function render(){
 const role=get("role").value, group=get("group").value, run=get("run").value;
 const v=data[run][role+"."+group], f=role==="follower", all=group==="all";
 if(!v){get("panel").innerHTML="<section>В этой выборке нет GET указанной роли.</section>";return;}
 let text=all?"Средние по всем GET выбранной роли.":"Разности средних в мкс. Каждый выбранный GET сравнивается с пятью соседями по ID из середины распределения своего блока и слота.";
 if(!all)text+=group==="schedule"?" Отбор выше p99 по всему B, затем фильтр по роли.":" Отбор выше p99 ожидания внутри роли.";
 let s='<div class="tiles">'+[["Число GET",v.n.toLocaleString("ru-RU")],[(all?"":"Δ ")+"До ответа",fmt(v.schedule)+" мкс"],[(all?"":"Δ ")+"Ожидание",fmt(v.owner_wait)+" мкс"]].map(([name,value])=>'<div class="tile">'+name+'<strong>'+value+'</strong></div>').join("")+"</div>";
 const labels=[["http_pair","Два участка HTTP"],["ack_phase",f?"Шаг лидера → ACK":"Начало → ACK"],["both_ready_to_submit","Два Ready → submit"],["both_envelope_to_step","Два приёма → step"],["release_to_resume","Выпуск → продолжение"],["other_local","Остальные этапы"]];
 const max=Math.max(0,...labels.map(([k])=>v[k]||0)), min=Math.min(0,...labels.map(([k])=>v[k]||0));
 const scale=100/(max-min||1),zero=-min*scale;
 s+='<section><h2>'+(all?'Среднее ожидание':'Изменение ожидания')+' по этапам, мкс</h2><p class="small">'+text+'</p>';
 for(const [k,name] of labels){
  if(v[k]===undefined)continue;
  const x=v[k],left=zero+Math.min(0,x)*scale;
  s+='<div class="row"><span>'+name+'</span><div class="track"><b style="left:'+zero+'%"></b><i style="left:'+left+'%;width:'+Math.abs(x)*scale+'%;background:'+(x<0?"#ae571d":k==="http_pair"?"#006b66":"#427396")+'"></i></div><strong>'+fmt(x)+'</strong></div>';
 }
 s+='<p class="small">Шкала меняется с выборкой. От расписания до ответа вне ожидания остаётся '+fmt(v.schedule-v.owner_wait)+' мкс'+(all?".":" разности.")+'</p></section>';
 if(f){
  s+='<section id="io"><h2>Покрытие входящих чтений</h2>';
  for(const [k,name] of [["forward","Запрос"],["response","Ответ"]]){
   const [n,b,w,p]=v[k];
   s+="<p><strong>"+name+" · "+n+" из "+v.n+"</strong> совместимы по времени и не пересекаются с другими окнами GET. Из них у "+b+" до возврата epoll прошло более половины времени HTTP. От метки waker до входа в чтение более половины доказано у "+w+".</p>";
  }
  s+='<small>'+(v.forward[3]?"Есть границы пакетов.":"Часы TCP отклонены. Использованы только монотонные события.")+" Пропущенные сообщения могут быть медленнее. Связь с байтами конкретного запроса не доказана.</small></section>";
 }else{s+='<section>Локальному чтению лидера не требуется пересылка MsgReadIndex. Обмен heartbeat до решающего ACK остаётся внутри первого интервала.</section>';}
 get("panel").innerHTML=s;
}
for(const id of ["run","role","group"])get(id).addEventListener("change",render);
render();
</script></body></html>
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("output", type=Path)
    opt = parser.parse_args()
    with opt.output.open("x", encoding="utf-8", newline="") as out:
        out.write(PAGE.replace("__DATA__", json.dumps(model(opt.folder), sort_keys=True)))
