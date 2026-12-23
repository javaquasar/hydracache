"use strict";
const vm=require("node:vm"),fs=require("node:fs"),assert=require("node:assert/strict");
const html=fs.readFileSync(process.argv[2],"utf8");
assert(!/https?:\/\/|<iframe|\sfetch\(/i.test(html));
const page={};
function element(id){
 if(!page[id])page[id]={value:"",innerHTML:"",textContent:""};
 return page[id];
}
const ctx=vm.createContext({document:{getElementById:element}});
vm.runInContext(html.match(/<script>([\s\S]+?)<\/script>/)[1],ctx,{timeout:3000});
const rows=vm.runInContext("rows",ctx);
let checklists=0,samples=0;
if(Object.keys(rows).length){
 for(const id of ["first","second","short"]){
   page[id].onclick();
   assert(page.chart.innerHTML.includes("polyline")||page.note.textContent.includes("недоступна"));
 }
} else assert.equal(page.interactive.hidden,true);
for(const [tag,data] of Object.entries(rows)){
 page.pick.value=tag;page.pick.onchange();
 for(const [idx,phases] of Object.entries(data.blocks)){
  page.block.value=idx;
  for(const [phase,b] of Object.entries(phases)){
   page.phase.value=phase;
   for(const g of ["regular","shifted"]){
    page.grid.value=g;page.grid.onchange();checklists++;
    assert.equal(b.rates[g][0].length,b.rates[g][2].length);
    assert.equal(page.sample.disabled,!b.rates[g][0].length);
    if(!b.rates[g][0].length)assert(page.local.innerHTML==="");
    for(let i=0;i<b.rates[g][0].length;i++){
     page.sample.value=i;page.sample.oninput();samples++;
     assert(!/NaN|undefined|Infinity/.test(page.chart.innerHTML+page.local.innerHTML+page.early.innerHTML));
     assert.equal(page.local.innerHTML.match(/<tr>/g).length,3);
     assert.equal(page.early.innerHTML.match(/<tr>/g).length,3);
     for(const a of b.rates[g])assert(a[i][2]-a[i][3]===a[i][5]-a[i][4]);
    }
   }
  }
 }
}
assert.equal(checklists,4*Object.values(rows).reduce((n,c)=>n+Object.keys(c.blocks).length,0));
console.log("checked",Object.keys(rows).length,"positions",checklists,"grids",samples,"intervals");
