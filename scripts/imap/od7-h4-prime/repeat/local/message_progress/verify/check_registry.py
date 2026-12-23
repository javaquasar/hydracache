"""Verify the replay result uses the seven registered exports."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from independent import CASES, ROOT, need

REG = Path("docs/testing/imap/0.75/od7-h5-h6-156/ax42-registry.json")
REG_SHA256 = "11603899dac81f2d648f92235395bee4ea2645418de207ddbb4026212572dd90"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result",type=Path)
    args = parser.parse_args()
    published = REG.read_bytes()
    need(sha256(published).hexdigest() == REG_SHA256,"changed §156 registry")
    registered = json.loads(published)["attempts"]
    results = json.loads(args.result.read_bytes())["cases"]
    need(len(results) == len(CASES),"missing H6 cases")
    for campaign, name, _, size in CASES:
        path = ROOT/f"controller-01/campaign-{campaign:02}"/name/"archive/verified-transfer.json"
        seal = json.loads(path.read_bytes())
        row = [r for r in registered if r["id"] == name and r["tar_sha256"] == seal["archive_sha256"]]
        need(len(row)==1 and row[0]["measured"] == size*2 and row[0]["file_count"] == seal["files_checked"]
             and row[0]["export_sha256"] == seal["manifest_sha256"]
             and results[name]["archive_sha256"] == seal["archive_sha256"]
             and results[name]["count"] == size, f"wrong campaign pin {name}")
        print(name,"PASS registered archive, manifest, count")
    print("7/7 registration checks")


if __name__ == "__main__":
    main()

