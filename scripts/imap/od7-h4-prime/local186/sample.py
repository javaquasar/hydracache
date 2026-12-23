"""Sample local Linux processes only. Each claim already has its build and map bound."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re

import os_probe


def collect(trial):
    order = json.loads((trial/"requests.json").read_bytes())
    if len(order) != 7:
        raise ValueError("expected seven local probes")
    for key in order:
        attempt = key["attempt"]
        if not re.fullmatch(r"trial-[0-9]+-(P-[1-5]|C1-[12])", attempt):
            raise ValueError("attempt")
        folder = trial/"attempts"/attempt
        pin = sha256((folder/"binding.json").read_bytes()).hexdigest()
        if (json.loads((trial/"claims"/attempt).read_bytes()) != key or
                json.loads((folder/"probe-request.json").read_bytes()) != dict(**key,binding_sha256=pin)):
            raise ValueError("probe identity")
        report = os_probe.collect(folder/"observations", **key)
        receipt = dict(**key, binding_sha256=pin, inventory_sha256=report["inventory_sha256"])
        with (trial/"claims"/(attempt+".probe")).open("xb") as f:
            f.write(json.dumps(receipt,sort_keys=True).encode()+b"\n")
        print(attempt, pin, receipt["inventory_sha256"], flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("trial", type=Path)
    collect(cli.parse_args().trial)
