"""Compose the instrumented H4′ controller while retaining plain validation."""

import hashlib
import json
from pathlib import Path

import compose


H56 = Path(__file__).resolve().parents[1] / "od7-h56"
TCP_OUTPUTS = ("tcp-command.json", "tcp-output.log", "tcp-raw.tsv", "tcp.tsv",
               "tcp.json", "tcp-clock.tsv", "tcp-clock-all.tsv")


def instrumented_controller(scope, attempts, budget, scratch_forecast):
    source = compose.compose().decode("utf-8")

    def insert(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError(f"instrumented controller anchor changed: {old!r}")
        source = source.replace(old, new)

    # Reuse the current prime validators and add a single immutable instrumented
    # roster. Plain receipts are accepted only by the unchanged plain controller.
    insert('and spec["profile"] == "plain"', 'and spec["profile"] == "instrumented"')
    insert('    rows = request["attempts"]\n', '''    rows = request["attempts"]
    need(request["scope"] == PROFILE_SCOPE and request["budget"] == PROFILE_BUDGET
         and rows == PROFILE_ATTEMPTS, "wrong instrumented registration")
''')
    insert('    short = spec["stage"] == "calibration"', '''    need(scope == PROFILE_SCOPE and spec["kind"] == "owner_get"
         and spec["quickack_variant"] in ("B", "C", "D", "E")
         and spec["stage"] in ("calibration", "observation")
         and {k:v for k,v in spec.items() if k != "reference_sha256"} in PROFILE_ATTEMPTS,
         "attempt differs from the instrumented profile")
    short = spec["stage"] == "calibration"''')
    insert('    for child in ("evidence", "control", "tmp"):',
           '    for child in ("evidence", "control", "tmp", "diag"):')
    insert('shutil.disk_usage(root).free >= SCRATCH_FLOOR, "insufficient protected storage to start"',
           'shutil.disk_usage(root).free >= SCRATCH_FLOOR + PROFILE_SCRATCH, "insufficient protected storage to start"')
    insert('    if reference is not None:\n        env.extend(f"{k}={v}" for k, v in prime_env(attempt, reference).items())',
           '''    if reference is not None:
        env.extend(f"{k}={v}" for k, v in prime_env(attempt, reference).items())
    diag = stage / "diag"
    need(diag.resolve() == diag and diag.is_dir() and diag.stat().st_uid == uid
         and diag.stat().st_mode & 0o077 == 0 and filesystem(diag) == "tmpfs",
         "observer needs its preallocated private tmpfs")
    env.extend((f"OD7_156_DIR={diag}", "OD7_156_PORT_GATE=1",
                f"HYDRACACHE_OD7_H4_PRIME_OBSERVER_DIR={diag}"))
'''.rstrip())
    insert('    post = False\n    with (stage / "resources.jsonl")',
           '''    post = False
    observer = request["_h4_observer"]
    scratch_before = shutil.disk_usage(stage).free
    with (stage / "resources.jsonl")''')
    insert('            try:\n                for token in ("placement", "placement_post"):',
           '''            try:
                if reason is None:
                    observer.start()
                for token in ("placement", "placement_post"):''')
    insert('                    current_stop = disk_stop(snapshot, baseline, budget)',
           '''                    current_stop = disk_stop(snapshot, baseline, budget)
                    if scratch_before - snapshot["tmpfs_free_bytes"] > PROFILE_SCRATCH:
                        current_stop = current_stop or "instrumented tmpfs forecast exceeded"''')
    insert('        network.start()\n        try:',
           '''        network.start()
        request["_h4_observer"] = observer = PrimeHeaderClock(stage, host, uid, gid)
        try:''')
    insert('            network.join(timeout=3)',
           '''            network.join(timeout=3)
            observer.finish()
        capture = stage / "tcp.json"
        if not capture.is_file() or load(capture.read_bytes())["valid"] is not True:
            reason = reason or "transport metadata incomplete"
'''.rstrip())
    insert('    with (stage / "resources.jsonl").open("a", encoding="utf-8") as samples:',
           '''    if storage["tmpfs_free_bytes"] < SCRATCH_FLOOR:
        reason = reason or "tmpfs safety margin after observer drain"
    with (stage / "resources.jsonl").open("a", encoding="utf-8") as samples:''')
    insert('    create_file(stage / "storage-final.json", json_bytes(storage))',
           '''    if storage["retained_tmpfs_allocated_bytes"] > PROFILE_SCRATCH:
        reason = reason or "instrumented tmpfs forecast exceeded after drain"
    create_file(stage / "storage-final.json", json_bytes(storage))''')
    insert('                 "harness.stdout.log", "harness.stderr.log", "resources.jsonl"):',
           '                 "harness.stdout.log", "harness.stderr.log", "resources.jsonl", *PROFILE_TCP):')
    insert('    if head == "evidence" and PRIME_EVIDENCE.fullmatch(tail):',
           r'''    if name in PROFILE_TCP:
        return True
    if head == "diag" and re.fullmatch(
            r"(?:ports\.json|h5-\d+\.(?:jsonl|receipt|flush)|window-\d{3}-(?:warmup|measurement)\.json|"
            r"h4-native-seal\.json|h4-member-[0-2]\.tsv|h4-gate-\d{3}\.json)", tail):
        return True
    if head == "evidence" and PRIME_EVIDENCE.fullmatch(tail):''')

    extra = "\n".join((H56 / f"{name}.py").read_text("utf-8") for name in ("tcp_meta", "clock_recovery"))
    own = '''
class PrimeHeaderClock(NarrowHeaderClock):
    def start(self):
        roster = self.diag / "ports.json"
        if self.process is not None or not roster.is_file():
            return
        need(roster.resolve() == roster and roster.stat().st_uid == self.owner[0]
             and roster.stat().st_size <= 1024, "invalid registered public ports")
        need(load(roster.read_bytes()) == {"member": PRIME_PORTS[:3], "public": PRIME_PORTS[9:]},
             "observer was asked to read ports outside the registered fixture")
        super().start()
'''
    # The saved JSON sorts every dictionary, including nested arm definitions.
    attempts = json.loads(json.dumps(attempts, sort_keys=True))
    budget = json.loads(json.dumps(budget, sort_keys=True))
    constants = (
        f"PROFILE_TCP = {TCP_OUTPUTS!r}\n"
        f"PROFILE_SCOPE = {scope!r}\n"
        f"PROFILE_ATTEMPTS = {attempts!r}\n"
        f"PROFILE_BUDGET = {budget!r}\n"
        f"PROFILE_SCRATCH = {scratch_forecast!r}\n"
    )
    anchor = 'if __name__ == "__ax42__":'
    insert(anchor, constants + "\n" + extra + "\n" + own + "\n" + anchor)
    compile(source, "controller.py", "exec")
    return source.encode("utf-8")


class Compose:
    PROTOCOL = compose.PROTOCOL

    def __init__(self, scope, attempts, budget, scratch_forecast):
        self.body = instrumented_controller(scope, attempts, budget, scratch_forecast)

    def compose(self):
        return self.body

    @property
    def sha256(self):
        return hashlib.sha256(self.body).hexdigest()
