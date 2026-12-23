"""Compose a pinned H4 prime controller without changing the historical launcher."""

import hashlib
from pathlib import Path


PARENT = "f57c92e5fd37b91f84599d0ffd58d49867c2b1afa2087d6ba437a67e780b7fd3"
PROTOCOL = "bec42077d01bc05c2001bd93cef66de4c67f314a2224834627d8beac2267d56f"


def compose():
    base = Path(__file__).resolve().parents[1] / "od7_h4_ax42.py"
    source = base.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(source).hexdigest() != PARENT:
        raise ValueError("historical controller changed")
    source = source.decode()

    def replace(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError("expected exactly one matching controller location " + old[:60])
        source = source.replace(old, new)

    extra = Path(__file__).with_name("registration.py").read_text("utf8")
    replace("def private_attempt(request):", f'PRIME_SHA = "{PROTOCOL}"\n' + extra + "\n\ndef private_attempt(request):")
    replace('handler = {"build": remote_build,', 'handler = {"prime-register": prime_register, "build": remote_build,')
    replace('    name = request["attempt"]["attempt_id"]\n    need(ID.fullmatch(name), "invalid attempt name")',
            '    validate_prime(root, request)\n    name = request["attempt"]["attempt_id"]\n'
            '    need(ID.fullmatch(name), "invalid attempt name")')
    replace('    cfg = stage / "config.json"', '''    reference = None
    if attempt["kind"] == "owner_get":
        config.update(schema_version=2, quickack_variant=attempt["quickack_variant"])
        reference = prime_reference(root, request, attempt)
    cfg = stage / "config.json"''')
    replace('    command = unprivileged(uid, gid, "taskset",', '''    if reference is not None:
        env.extend(f"{k}={v}" for k, v in prime_env(attempt, reference).items())
    command = unprivileged(uid, gid, "taskset",''')
    replace('        child = subprocess.Popen(command, cwd=source,',
            '''        if reference is not None:
            marker = " ".join(("OD7_H4_PRIME_ATTEMPT", request["scope"], attempt["attempt_id"],
                               file_sha(reference), file_sha(binaries[HARNESS]), file_sha(binaries[SERVER])))
            stdout.write((marker + "\\n").encode())
            stdout.flush()
        child = subprocess.Popen(command, cwd=source,''')
    replace('    final = net_snapshot()\n    create_file(stage / "namespace-final.json",',
            '''        if reference is not None:
            manifest = stage / "evidence" / "manifest.json"
            if manifest.is_file():
                footer = " ".join(("OD7_H4_PRIME_MANIFEST", request["scope"], attempt["attempt_id"], file_sha(manifest)))
                stdout.write((footer + "\\n").encode())
                stdout.flush()
    if reference is not None:
        prime_reference(root, request, attempt)
    final = net_snapshot()
    create_file(stage / "namespace-final.json",''')
    replace('    head, _, tail = name.partition("/")\n    return (name in ATTEMPT_OUTPUTS',
            '''    head, _, tail = name.partition("/")
    if head == "evidence" and PRIME_EVIDENCE.fullmatch(tail):
        return True
    return (name in ATTEMPT_OUTPUTS''')
    compile(source, "controller.py", "exec")
    return source.encode("utf8")
