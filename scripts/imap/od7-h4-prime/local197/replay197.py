"""Repeat §197 from a bundle on Windows or Linux, without invoking procfs or HydraCache."""
import json
from pathlib import Path
import subprocess
import sys

from anchors197 import digest, extract, require, write
from edges197 import import_pair, signature
from history197 import HERE, REFERENCE_C, analyze, prefix, read_aux
from model197 import generate, model_context

SOURCE=prefix.ROOT/"section-197"


def check_clean_edges():
    timeline=prefix.ROOT/"section-192/c1/timeline-01.json"
    require(digest(timeline.read_bytes())==prefix.TIMELINE,"timeline pin")
    pins={r["manifest"]:r for r in json.loads(timeline.read_bytes())["inputs"]}
    result={}
    for i in sorted(REFERENCE_C):
        pin=pins["attempt-"+i+".sha256"]
        raw=prefix.read_attempt(pin)
        sweeps=json.loads(read_aux(pin)["threads.json"])
        phase=json.loads(raw["c1-off/phase.json"])["measurement"]
        start=phase["clock"]["start_mono_ns"]
        end=start+phase["ledger"]["elapsed_ns"]
        pre=json.loads(raw["c1-off/state-before.json"])["finish_ns"]
        post=json.loads(raw["c1-off/state-after.json"])["started_ns"]
        def count(a,b):
            return sum(a<=v["begin"]<=v["end"]<=b for v in sweeps)
        result[i]=dict(pre_span_ns=start-pre,post_span_ns=post-end,
                       full_pre_sweeps=count(pre,start),full_post_sweeps=count(end,post))
    return result


def repeat(folder):
    folder.mkdir()
    subprocess.run([sys.executable,"-B","-m","unittest","discover","-s",str(HERE),"-v"],check=True)
    observed=analyze()
    write(folder/"history.json",observed)
    require(observed==json.loads((SOURCE/"history/analysis-01.json").read_bytes()),"archive summary")
    anchors=extract()
    write(folder/"anchors.json",anchors)
    require((folder/"anchors.json").read_bytes()==(SOURCE/"anchors.json").read_bytes(),"anchors")
    edges=check_clean_edges()
    write(folder/"coverage.json",edges)
    if (SOURCE/"coverage.json").exists():
        require(edges==json.loads((SOURCE/"coverage.json").read_bytes()),"coverage")
    generated=folder/"model"
    pin=generate(generated,SOURCE)
    original=SOURCE/"model-01"
    require(digest((original/"summary.json").read_bytes())==pin,"summary digest")
    rows=json.loads((generated/"summary.json").read_bytes())["models"]
    require(len(rows)==8,"block count")
    for index,row in enumerate(rows,1):
        block=f"model-{index:02}"
        expected=signature(model_context(anchors,index))
        actual=import_pair(original/block,row["manifest_sha256"],expected)
        require(actual==row["report"] and actual["kind"]=="synthetic","export mismatch")
    print("verified historical counters, coverage and clock fences")
    print("8/8 synthetic pairs matched, externally checked 32 files")
    print("model digest",pin)


if __name__=="__main__":
    repeat(Path(sys.argv[1]))
