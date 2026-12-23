// Run the offline viewer in a minimal DOM and exercise every selector.
const fs = require("node:fs");
const vm = require("node:vm");
const check = require("node:assert/strict");
const html = fs.readFileSync(process.argv[2], "utf8");
check.equal((html.match(/<script>/g) || []).length, 1);
check(!html.includes("__DATA__"));
check(!/https?:\/\/|<iframe|\bfetch\(/i.test(html));
const entries = {};
for (const [,id] of html.matchAll(/\bid="([^"]+)"/g)) {
    check(!entries[id]);
    entries[id] = {innerHTML:"", value:""};
}
const scope = vm.createContext({document: {getElementById: id=>entries[id]}});
vm.runInContext(html.split("<script>")[1].split("</script>")[0], scope, {timeout:3000});
const data = vm.runInContext("D",scope);
check.equal(data.cases.length,8);
check.equal(data.matches.length,4);
check.equal((entries.cases.innerHTML.match(/<tr>/g)||[]).length,8);
let compared = 0;
for (const [i,pair] of data.matches.entries()){
    entries.round.value=String(i);
    entries.round.onchange();
    for (const [j,block] of pair.blocks.entries()) {
        entries.block.value=String(j);
        entries.block.onchange();
        check.equal((entries.plots.innerHTML.match(/<rect /g)||[]).length,6*block.points);
        check.equal((entries.parts.innerHTML.match(/class="meter"/g)||[]).length,2);
        for (const name of ["plots","series","parts","cases"]) {
            check(!/NaN|undefined|Infinity/.test(entries[name].innerHTML));
        }
        compared++;
    }
}
console.log("Passed viewer data and selector checks for",compared,"paired blocks in",data.matches.length,"rounds");

check.equal(data.blocks.length,48);
check.equal(data.blocks[Number(entries.trace.value)].samples[6][2],803);
for(const [i,entry] of data.blocks.entries()){
    entries.trace.value=String(i);
    entries.trace.onchange();
    check.equal((entries.tracePlot.innerHTML.match(/<circle /g)||[]).length,3*entry.samples.length);
    check(!/NaN|undefined|Infinity/.test(entries.tracePlot.innerHTML));
}
console.log("Passed flow chart controls for",data.blocks.length,"measurement blocks");
