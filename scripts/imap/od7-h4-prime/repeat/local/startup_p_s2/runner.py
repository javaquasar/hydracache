"""Adapt the frozen §162 launcher for a §175a local startup-only registration."""
from hashlib import sha256
from pathlib import Path


INPUT = Path(__file__).resolve().parents[1] / 'run.py'
PIN = 'ee723eb25c864af2bb8d0e80147cf20c78a77953d5a0763d11652c7185132b69'


def controller():
    raw = INPUT.read_bytes()
    if sha256(raw).hexdigest() != PIN:
        raise ValueError('local launcher changed')
    text = raw.decode('utf8').replace('\r\n', '\n')
    patches = [
        ('    args = cli.parse_args()', '''    cli.add_argument("--no-record", action="store_false", dest="record")
    args = cli.parse_args()
    check(args.family == args.shape == "startup" and not args.reverse and args.mask == "off",
          "only local startup-only runs with both workload sensors off")
    check(args.record or (args.delays == "0,0,0" and not args.omit_tick and not args.omit_member),
          "no instrumentation controls in the recorder-off series")'''),
        ('        if args.shape == "startup":',
         '''        env["HC_OD7_LOCAL_STARTUP_RECORD"] = str(int(args.record))
        if args.shape == "startup":'''),
        ('    check((base / "owned-162").read_text().strip() == "hc162-20261217" and',
         '''    check((base / "owned-175a").read_text().strip() == "hc175a-20261217" and'''),
    ]
    for before, after in patches:
        if text.count(before) != 1:
            raise ValueError('launcher anchor differs')
        text = text.replace(before, after)
    return compile(text, str(INPUT), 'exec')


if __name__ == '__main__':
    exec(controller(), {'__file__': str(Path(__file__).resolve()), '__name__': '__main__'})
