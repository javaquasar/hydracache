"""Cross-check full C1 decisions, including source refusals outside the GET ledger."""
from copy import deepcopy
from pathlib import Path
import sys
from unittest.mock import patch

import c1_controller as c


def refusals(source):
    meta,plan,expected,slots,owners=c.bound_manifest(source)
    entry=meta["positions"][0]
    key=entry["position"]
    blocks=entry["blocks"]
    originals=[c.read_gzip(source/r["file"],r) for r in blocks]
    failed=[]

    def apply(changed):
        with patch.object(c,"read_gzip",side_effect=changed):
            return c.position_summary(source,entry,plan[0],expected[key],slots,meta["value_sha256"],owners)

    c.need(apply(originals)["phases"]==8,"positive control")
    for where in ("block","warmup","measurement","between"):
        for fault in (("write_counter",) if where=="between" else ("missing","false","numeric")):
            sample=list(originals)
            index=1 if where=="between" else 0
            row=sample[index]=deepcopy(originals[index])
            if where=="between":
                for edge in ("before","after"):
                    row["write_counters"][edge][0]+=1
            else:
                target=row if where=="block" else row[where]
                if fault=="missing":
                    del target["passed"]
                else:
                    target["passed"]=False if fault=="false" else 1
            try:
                apply(sample)
            except (ValueError,KeyError) as err:
                print(where,fault,"rejected",str(err))
            else:
                print(where,fault,"unrejected")
                failed.append((where,fault))
    c.need(not failed,"unexpected acceptances "+str(failed))


if __name__=="__main__":
    refusals(Path(sys.argv[1]))
