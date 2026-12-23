// Exercise each archived state with a minimal DOM. Do not fetch anything.
const fs=require("node:fs"), vm=require("node:vm"), assert=require("node:assert/strict");
const html=fs.readFileSync(process.argv[2],"utf8");
assert(!/https?:\/\/|<iframe|\sfetch\(/i.test(html));
const page={};
function element(id){
 if(!page[id]) page[id]={value:"",innerHTML:"",textContent:""};
 return page[id];
}
element("pick").value="p00-baseline";
element("phase").value="measurement";
vm.runInNewContext(html.match(/<script>([\s\S]+?)<\/script>/)[1],{document:{getElementById:element}},{timeout:2000});
assert.equal(page.common.innerHTML.match(/<tr>/g).length,4);
const cases=["p00-baseline","p01-off-off","p02-off-off","p03-off-off"];
let count=0;
for(const name of cases)for(const mode of ["measurement","warmup"]){
 page.pick.value=name;
 page.phase.value=mode;
 page.pick.onchange();
 assert(page.stats.textContent.includes(mode==="measurement"?[2672,1821,1704,2500][cases.indexOf(name)]:1024));
 if(mode==="measurement")assert(page.selected.innerHTML.endsWith("<td>1024</td></tr>"));
 for(let i=0;i<=page.slider.max;i++){
  page.slider.value=i;page.slider.oninput();
  assert(!/NaN|undefined|Infinity/.test(page.chart.innerHTML+page.selected.innerHTML));
  assert.equal(page.chart.innerHTML.match(/<polyline/g).length,3);
  assert.equal(page.selected.innerHTML.match(/<tr>/g).length,4);
  count++;
 }
 assert(page.selected.innerHTML.endsWith("<td>0</td></tr>"));
}
console.log("Passed",cases.length*2,"windows and",count,"slider points.");
