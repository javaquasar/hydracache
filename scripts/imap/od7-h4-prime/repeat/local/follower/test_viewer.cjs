"use strict";
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path"), assert = require("node:assert/strict");
const html = fs.readFileSync(path.join(process.argv[2], "overview.html"), "utf8");
const nodes = Object.fromEntries([...html.matchAll(/id="(\w+)"/g)].map(m=>[m[1],{}]));
const buttons = [...html.matchAll(/data-pick="(.+?)"/g)].map(m=>({dataset:{pick:m[1]}}));
assert.equal(buttons.length,4);
const ctx = vm.createContext({document:{getElementById:id=>nodes[id],querySelectorAll:()=>buttons}});
vm.runInContext(html.split("<script>")[1].split("</script>")[0],ctx);
const keys = vm.runInContext("Object.keys(data)",ctx);
assert.equal(keys.length,63);
let n=0, matched=0;
for(const key of keys){
  nodes.pick.value=key;
  nodes.pick.onchange();
  if(nodes.parts.innerHTML.includes("track")) matched++;
  for(const slot of [0,1,2])for(const step of ["short","full"]){
    nodes.slot.value=slot;
    nodes.step.value=step;
    nodes.step.onchange();
    assert(nodes.name.textContent.startsWith(key+" ·"));
    const rows=(nodes.body.innerHTML.match(/<tr /g)||[]).length;
    assert.equal(rows,step==="short"?10:key==="T12/6"?6:16);
    for(const el of Object.values(nodes))assert(!/NaN|undefined|Infinity/.test((el.innerHTML||"")+(el.textContent||"")));
    n++;
  }
}
assert.equal(matched,31);
for(const button of buttons){
  button.onclick();
  assert.equal(nodes.pick.value,button.dataset.pick);
}
assert(nodes.parts.innerHTML.includes("привязка отсутствует"));
console.log("PASS",keys.length,"blocks,",matched,"linked ranks,",n,"slot/window views,",buttons.length,"presets");
