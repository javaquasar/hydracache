import json
from pathlib import Path
import runpy
import sys
entry=runpy.run_path(sys.argv[1])
docs=Path('docs/testing/imap/0.75/od7-local-166')
pos=json.loads((docs/'positions.json').read_bytes())['U01']
path=f"target/od7-pipeline-075/section-163/runs/{pos['tag']}.tar.gz"
original=Path(path).read_bytes()
altered=bytearray(original)
altered[len(altered)//2] ^= 1
try:
    entry['evidence'](altered,pos['sha256'],pos)
except entry['InvalidEvidence'] as error:
    if str(error) != 'archive SHA-256 or size':
        raise
    print('PASS U01 in-memory same-size one-byte corruption rejected by SHA-256')
else:
    sys.exit('FAIL in-memory corruption accepted')
