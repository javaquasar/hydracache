"""Compare every byte of the §179 local RPC example with the Rust test contract."""
from hashlib import sha256
import json
from pathlib import Path
import sys


def compare(native, samples):
    files = json.loads((native/"verified.json").read_bytes())["contract_export"]
    results = []
    for phase in ("idle","under_load"):
        for bucket, run, n in [("warmup",175179,12),("measurements",75179,10002)]:
            label = f"body-{phase}-{run}.bin"
            reference = (native/"export"/label).read_bytes()
            rows = samples["phases"][phase][bucket]
            if len(rows)!=n or len(reference)!=n*128 or sha256(reference).hexdigest()!=files[label]:
                raise ValueError(f"{label}: count or seal")
            for index, row in enumerate(rows):
                for response, key in enumerate(("request_hex","response_hex")):
                    start = 128*index+64*response
                    if row[key]!=reference[start:start+64].hex():
                        raise ValueError(f"{label}: {key}, ID {index}")
            results.append(dict(phase=phase,run=run,rows=n,bytes=len(reference),sha256=files[label]))
    return dict(pairs=sum(r["rows"] for r in results),files=results,member_rtt_qualified=False,
                source="synthetic paired bodies only",live_probes=0)


if __name__=="__main__":
    result = compare(Path(sys.argv[1]),json.loads(Path(sys.argv[2]).read_bytes()))
    with Path(sys.argv[3]).open("x", encoding="utf-8") as file:
        json.dump(result,file,indent=2,sort_keys=True)
        file.write("\n")
    print(json.dumps(result,sort_keys=True))
