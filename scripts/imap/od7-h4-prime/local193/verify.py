"""Run from the root of the extracted §193 kit. No network or new measurements."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from c1_prefix import ROOT, require

HERE = Path(__file__).resolve().parent
DATA = ROOT / "section-193"
H6 = DATA / "h6"
SAVED = DATA / "coordinator"
LEDGER_SHA = "cef03e2ae295a6c84f8b396dbefcb35ce4b5b37461b989aa77de9bcb616a40ec"


def main():
    env = os.environ.copy()
    env.pop("OD7_H6_INPUTS", None)
    for script, expected in (("c1_prefix", SAVED/"prefix-01/output.txt"),
                             ("d1_virtual", DATA/"d1/replay-02.stdout"),
                             ("spacing", SAVED/"spacing-01/output.txt"),
                             ("bridge", SAVED/"bridge-02/output.txt")):
        result = subprocess.check_output([sys.executable, "-B", str(HERE/(script+".py"))], env=env)
        require(json.loads(result) == json.loads(expected.read_bytes()), script+" differs")
        print(script, "matches", flush=True)
    for suite in ("c1_prefix_test", "d1_virtual_test", "h6_test"):
        subprocess.run([sys.executable, "-B", str(HERE/(suite+".py")), "-v"], check=True, env=env)
    with gzip.open(H6/"historical-01/requests.jsonl.gz") as f:
        require(hashlib.file_digest(f, "sha256").hexdigest() == LEDGER_SHA, "historical ledger")
    from h6_prefix import replay
    h = hashlib.sha256()
    count = 0

    def append(row):
        nonlocal count
        count += 1
        h.update((json.dumps(row, separators=(",", ":")) + "\n").encode())

    info = replay.analyze(H6/"inputs/evidence", H6/"inputs/diag", append)
    require(json.loads(json.dumps(info)) == json.loads((H6/"historical-01/summary.json").read_bytes()),
            "full replay summary")
    require(count == 49152 and h.hexdigest() == LEDGER_SHA, "full reader divergence")
    print("full replay", count, h.hexdigest())


if __name__ == "__main__":
    main()
