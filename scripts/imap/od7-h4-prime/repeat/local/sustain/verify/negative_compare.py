"""Exercise the comparison rejection with one changed primary reply count."""
import argparse
import json
from pathlib import Path
from unittest.mock import patch

import compare_flow
from metrics import require


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("flow", type=Path)
    parser.add_argument("independent", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    original = compare_flow.rows

    def change(folder, name):
        rows = original(folder, name)
        if folder == args.flow and name == "windows":
            rows[0]["reply_count"] += 1
        return rows
    with patch.object(compare_flow,"rows",side_effect=change):
        status = compare_flow.compare(args.flow,args.independent,args.output)
    result = json.loads(args.output.read_bytes())
    require(status==1 and result["total_differences"]==1 and
            result["differences"][0]["field"]=="reply_count" and result["differences"][0]["dataset"]=="windows",
            "counter mutation escaped detection")
    print("Counter mutation rejected")


if __name__=="__main__":
    main()
