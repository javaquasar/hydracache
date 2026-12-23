"use strict";
const fs = require("node:fs");
const vm = require("node:vm");
const check = require("node:assert/strict");
const html = fs.readFileSync(process.argv[2], "utf8");
const hooks = {};
const values = {run:"C1", role:"follower", group:"owner_wait"};
const els = {panel:{innerHTML:""}};
for (const [id,value] of Object.entries(values)) {
    els[id] = {value, addEventListener(event, callback) {
        check.equal(event, "change");
        hooks[id] = callback;
    }};
}
const src = html.match(/<script>([\s\S]+?)<\/script>/)[1];
const context = {document:{getElementById:id=>els[id]}};
vm.runInNewContext(src, context);
check.match(els.panel.innerHTML, /332,59/);
const data = vm.runInNewContext("data", context);
let total = 0;
for (let run of Object.keys(data)) {
    els.run.value = run;
    for (let role of ["follower","leader"]) {
        els.role.value = role;
        for (let group of ["owner_wait","schedule","all"]) {
            els.group.value = group;
            hooks.group();
            const text = els.panel.innerHTML;
            check(!/NaN|undefined|Infinity/.test(text));
            const v = data[run][role+"."+group];
            check(v && v.n > 0);
            check.equal(text.includes("Покрытие входящих чтений"),role==="follower");
            const sum = ["http_pair","ack_phase","both_ready_to_submit","both_envelope_to_step",
                         "release_to_resume","other_local"].reduce((a,k)=>a+(v[k]||0),0);
            check(Math.abs(v.owner_wait-sum)<1e-6);
            if (role==="follower") {
                check.equal(text.includes("Часы TCP отклонены"),["L","T"].includes(run));
                check(v.forward[0]<=v.n && v.response[0]<=v.n);
            }
            total++;
        }
    }
}
check.equal(total,42);
console.log("PASS", total, "combinations, causal sums, role-specific support and TCP stops");
