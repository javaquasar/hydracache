// Exercise static data and local controls without loading a browser or external resources.
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const assert=require("node:assert/strict");
const html=fs.readFileSync(path.join(process.argv[2],"overview.html"),"utf8");
const doc=Object.fromEntries([...html.matchAll(/ id="([a-z]+)"/g)].map(m=>[m[1],{value:"",innerHTML:"",dataset:{},scrollIntoView(){}}]));
Object.assign(doc.threshold,{value:"10"});
doc.part.value=doc.state.value="any";
doc.sort.value="p99";
const ctx=vm.createContext({document:{getElementById:key=>doc[key]}});
assert(!html.includes("__DATA__"));
vm.runInContext(html.split("<script>")[1].split("</script>")[0],ctx);
const data=JSON.parse(vm.runInContext("JSON.stringify(data)",ctx));
assert.equal(data.length,64);
assert.match(doc.rank.innerHTML,/926,514/);
assert.match(doc.rank.innerHTML,/285/);
doc.isolated.onclick();
assert.match(doc.caption.textContent,/4,500–5,000/);
assert.match(doc.slots.innerHTML,/52,977/);
for (const name of ["mixed","sustained","recover"]) doc[name].onclick();
let n=0;
for(const [i,row] of data.entries()){
 doc.pick.value=i; doc.pick.onchange();
 assert(doc.rank.innerHTML.includes(row.name));
 for(const [j,win] of row.w.entries()){
  doc.win.value=j;
  for(const ms of ["5","10","20"]){
   doc.threshold.value=ms;doc.threshold.onchange();n++;
   for(const e of ["slots","flow","chart","rank"]){
    assert(!/undefined|NaN|Infinity|null/.test(doc[e].innerHTML));
   }
   assert(doc.overlap.textContent.includes(ms+" мс"));
   assert.equal(win.s.length,3);
  }
 }
}
for(const part of ["any","initial","later"])for(const state of ["any","complete","stop"])for(const sort of ["p99","max","id"]){
 doc.part.value=part;doc.state.value=state;doc.sort.value=sort;doc.sort.onchange();
 const expected=data.filter(x=>(part==="any"||(part==="initial")===(x.index===0))&&(state==="any"||(state==="complete")===x.complete)).length;
 assert.equal(doc.list.innerHTML.split("data-name=").length-1,expected);
}
doc.list.onclick({target:{dataset:{name:"V01/5"}}});
doc.chart.onclick({target:{dataset:{index:"1"}}});
assert.match(doc.caption.textContent,/V01\/5 · 0,000–0,500/);
assert.equal(n,3087);
console.log("PASS 64 blocks,", n,"window/threshold views, 27 filters/sorts, four presets, row and interval selection");
