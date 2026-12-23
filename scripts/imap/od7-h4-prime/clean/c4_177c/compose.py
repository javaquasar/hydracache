"""Specialize the checked §177a/§177b algorithms without modifying either earlier series."""
from pathlib import Path
from c4_177b import compose as short
from c4_177b.compose import BASE, change


def journal():
    code = short.journal().replace("s2-c4-short", "s2-c4-full").replace("short", "full").replace("four full", "eight full")
    return change(code, [
        ("roster()[:4]", "roster()[4:]"),
        ("full=False", "full=True"),
        ("from contextlib import contextmanager",
         "from contextlib import contextmanager\nfrom c4_177c.decision import next_slot, decide"),
        ('''    folders = {item["row"]["attempt_id"] for item in ledger.registry[:count + pending]}
    _entries(ledger.root, JOURNAL_ENTRIES | folders)''', '''    folders = set()'''),
        ("    for position in range(count):", """    for physical in range(count):
        position = next_slot(confirmations)
        folders.add(ledger.registry[position]["row"]["attempt_id"])"""),
        ("lines[2 * position]", "lines[2 * physical]"),
        ("lines[2 * position + 1]", "lines[2 * physical + 1]"),
        ("        reservation = ledger.reservation(count, previous)",
         "        reservation = ledger.reservation(next_slot(confirmations), previous)"),
        ("    return confirmations, previous",
         "    _entries(ledger.root, JOURNAL_ENTRIES | folders)\n    decide(confirmations)\n    return confirmations, previous"),
        ("through <= len(confirmations)+1", "through == len(confirmations)+1"),
        ("            for position in range(len(confirmations), through):",
         """            if through > len(confirmations):
                position = next_slot(confirmations)"""),
        ("                raw = json_bytes(confirmation)",
         "                decide(confirmations + [confirmation])\n                raw = json_bytes(confirmation)"),
    ])


def engine():
    code = short.engine().replace("SHORT_RESERVE", "FULL_RESERVE").replace("s2-c4-short", "s2-c4-full")
    return change(code, [
        ("reserved short", "reserved full"), ("invalid short", "invalid full"),
        ("roster()[:4]", "roster()[4:]"), ("c4_177b_short", "c4_177c_full"),
        ("external_short_controller", "external_full_controller"),
        ("256 + 1536 + 512 + 64 + 64", "256 + 1536 + 512 + 224 + 64"),
        ('policy["full"] is policy["qualification"] is False',
         'policy["full"] is True and policy["qualification"] is False'),
        ('"calibration-only"', '"full-comparison"'), ("calibration scope", "full comparison scope"),
        ("DISK = []", "DISK = []\nMEMORY = []"),
        ("    DISK.append(", '''    available = int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
                         if line.startswith("MemAvailable:"))) * 1024
    MEMORY.append([begin, available])
    need(available >= required, "insufficient available memory")
    DISK.append('''),
        ("dict(binary_space=DISK,", "dict(binary_space=DISK, available_memory=MEMORY,"),
    ])


def verifier():
    return change(short.verifier().replace("s2-c4-short","s2-c4-full"), [
        ("short-position", "full-position"),
        ("external_short_controller", "external_full_controller"),
        ('req["local_only"] is False and row.phase == "cal"',
         'req["local_only"] is False and row.phase == "full"'),
    ])


def materialize(output: Path):
    output.mkdir()
    for name, builder in (("engine.py", engine), ("full_journal.py", journal), ("verifier.py", verifier)):
        code = builder()
        compile(code, name, "exec")
        (output / name).write_bytes(code.encode())
