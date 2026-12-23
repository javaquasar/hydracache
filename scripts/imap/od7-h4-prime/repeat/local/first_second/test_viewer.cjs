// Offline interaction smoke test. No browser, external assets or packages required.
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const dir = process.argv[2];
const html = fs.readFileSync(path.join(dir, "overview.html"), "utf8");
const doc = Object.fromEntries([...html.matchAll(/ id="([a-z]+)"/g)].map(m =>
  [m[1], {value:"",innerHTML:"",dataset:{}, scrollIntoView(){}}]));
const context = vm.createContext({document: {getElementById: k => doc[k]}});
assert(!html.includes("__DATA__"));
vm.runInContext(html.split("<script>")[1].split("</script>")[0], context);
const data = JSON.parse(vm.runInContext("JSON.stringify(data)", context));
assert.equal(data.length, 76);
assert.match(doc.cards.innerHTML,/926,514/);
assert.match(doc.cards.innerHTML,/38,880/);
for (const name of ["recovery","width","timer","restart"]) doc[name].onclick();
for (const slot of ["all", "0", "1", "2"]) {
  doc.slot.value = slot;
  for (const [i, row] of data.entries()) {
    doc.a.value = i;
    doc.a.onchange();
    assert(doc.cards.innerHTML.includes(row.label));
    for (const field of ["pending","replies","timeline","cards"]) {
      assert(!/NaN|undefined|Infinity|null/.test(doc[field].innerHTML));
    }
    const cells = row.flow[slot];
    assert.equal(cells.length,10);
    assert.equal(cells.reduce((v,y)=>v+y.starts-y.replies,0),cells[9].pending);
  }
}
for (const series of ["one","U","V","R","C1","C2","all"]) {
  for (const part of ["first","later","all"]) {
    doc.series.value = series;
    doc.part.value = part;
    for(const k of ["p99_ns","pending","id"]){
      doc.sort.value=k;
      doc.sort.onchange();
      const n = data.filter(x=>(series==="one"?x.width===1:series==="all"||x.series===series)
        &&(part==="all"||(part==="first")===(x.block===0))).length;
      assert.equal(doc.rows.innerHTML.split("data-index=").length-1,n*2);
    }
  }
}
doc.rows.onclick({target:{dataset:{which:"b",index:"0"}}});
assert.match(doc.cards.innerHTML,/U01/);
console.log("76 blocks, 304 slot views, 63 filters/sorts, four presets and row selection passed");
