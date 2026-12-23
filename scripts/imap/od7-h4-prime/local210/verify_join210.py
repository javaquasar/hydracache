"""Challenge the primary group join with copied records from a completed local replay."""
import argparse
from copy import deepcopy
import json
from pathlib import Path

from join210 import bind_group, checked_json
from d1_verify import check


def load(path):
    return json.loads(path.read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("passport", type=Path)
    parser.add_argument("--passport-sha256", required=True)
    parser.add_argument("section189", type=Path)
    parser.add_argument("results", type=Path)
    args = parser.parse_args()
    control = checked_json(args.passport, args.passport_sha256)
    campaign = load(args.results / "d1-check/receipts-189.json")
    rejected = {}
    for group in control["groups"]:
        attempt = group["attempt"]
        manifest = checked_json(args.section189 / f"manifest-{attempt}.json", group["manifest_sha256"])
        native = load(args.results / f"recount-{attempt}.json")
        machine, boot = [line.split()[0] for line in
                         (args.section189 / "unpacked" / attempt / "machine.txt").read_text().splitlines()]
        inputs = dict(group=group, campaign=campaign, native=native, manifest=manifest,
                      machine=machine, boot=boot)
        original = bind_group(**inputs)
        check(original == load(args.results / f"joined-{attempt}.json"), "export differs from recount")
        key = "4096-util_50"
        other = "4096-util_80"
        mutations = {
            "wrong_boot": lambda x: x.update(boot="0" * 64),
            "wrong_host": lambda x: x.update(machine="0" * 64),
            "foreign_registration": lambda x: x["native"]["r9"].update(registration_sha256="0" * 64),
            "wrong_campaign": lambda x: x["group"].update(completed_sha256="0" * 64),
            "missing_ladder": lambda x: x["native"]["ladders"].pop("4096"),
            "missing_key": lambda x: x["native"]["cells"].pop(key),
            "wrong_rank": lambda x: x["native"]["cells"][key]["get"].update(rank=9901),
            "swapped_d1": lambda x: x["campaign"]["cells"].update({key: campaign["cells"][other]}),
            "substituted_pair": lambda x: x["manifest"].update(
                {f"d1/primary/{key}/pairs.json": manifest[f"d1/primary/{other}/pairs.json"]}),
            "promoted_budget": lambda x: x["native"]["cells"][key].update(budget_ns=1),
            "promoted_admission": lambda x: x["campaign"]["cells"][key].update(admitted=True),
        }
        rejected[attempt] = {}
        for name, mutate in mutations.items():
            copy = deepcopy(inputs)
            mutate(copy)
            try:
                bind_group(**copy)
            except ValueError as error:
                rejected[attempt][name] = str(error)
            else:
                raise ValueError(f"{attempt} accepted {name}")
    print(json.dumps(rejected, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
