# H3.4a evidence replay

The preserved §147 and §148 input archives are the original evidence. Their verification logs, the independently counted evidence and the reader hashes are included here. The exact reader corresponding to the historical `2bea365b…` entry could not be established.

Run the archived and current `od7_verify_fixture.py` with `python3 -I -B`, the same §148 synthetic directory, the original `kit/manifest-digest.txt` as `--manifest-sha256`, and distinct `--output` paths outside the input directory. Compare the JSON objects to `kit/replay.json`. The current reader and its tests are preserved in `tools/`.

For the focused tests, set `HYDRACACHE_OD7_H34_TEST_INPUT` to the §148 synthetic directory, `HYDRACACHE_OD7_H34_BACKGROUND` to its loopback window JSON and `HYDRACACHE_OD7_H33A_INPUT` to the §149 long evidence directory. Run `python3 -B -m unittest discover -s scripts/imap -p 'test_od7_verify*.py' -v` from the repository root in WSL. The two new controls create temporary copies. Each is rejected with the original manifest hash, accepted by the archived reader after resealing, and rejected with a semantic error by the strengthened reader.

The background JSON files are independent replays of the §147, §148 and §149 windows. They use the preserved §147 scripted scenario as the first argument to `od7_verify_h33.py`.
