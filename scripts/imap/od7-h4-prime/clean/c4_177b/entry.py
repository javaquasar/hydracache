"""Install the short C4 test entry in a disposable §177a diagnostic copy."""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from c4_177 import matrix


HERE = Path(__file__).resolve().parent
MODULE = Path("crates/hydracache-server/tests/support/c4_177.rs")
PARENT_MANIFEST = "c4-177a.json"
TEST = "imap_od7::h4_ax42::c4_local::c4_177b_short"
OLD_ENTRY = b'#[ignore = "explicit S2 loopback only"]\nasync fn c4_177a_adapted()'
NEW_ENTRY = b'#[ignore = "explicit S2 C4 short calibration only"]\nasync fn c4_177b_short()'
LOADER_START = b"\n// Bound to one reservation. This entry cannot consume a deployment registration.\nfn load_issue("
GATE_START = b"\nfn gate(output: &Path, block: usize, phase: &str) {"


def _info(path):
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    matrix.need(not (stat.S_ISLNK(info.st_mode) or reparse), f"link or reparse point: {path}")
    return info


def _regular(path):
    info = _info(path)
    matrix.need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"not a private regular file: {path}")
    return info


def _registry():
    entries = []
    for row in matrix.roster()[:4]:
        configuration = matrix.expected_inputs(row)
        del configuration["row"]
        entries.append(dict(row=asdict(row), configuration=configuration))
    return entries


def install(tree: Path) -> dict:
    """Replace only the short workload entry and issue loader in an installed copy."""
    tree = Path(os.path.abspath(tree))
    for folder in (*reversed(tree.parents), tree, *((tree / MODULE).parents)[:4]):
        matrix.need(stat.S_ISDIR(_info(folder).st_mode), f"not a directory: {folder}")
    matrix.need(not any(item.name == ".git" for item in tree.iterdir()), "a disposable diagnostic copy is required")
    manifest_path = tree / PARENT_MANIFEST
    _regular(manifest_path)
    manifest_raw = manifest_path.read_bytes()
    manifest = json.loads(manifest_raw)
    matrix.need(manifest["adapter"] == "c4-177a" and manifest["runtime"] == "s2-loopback"
                and manifest["profile"] == "P" and manifest["map_sha256"] == matrix.MAP
                and manifest["local_only"] is True and manifest["qualification"] is False
                and type(manifest["authorized_stand_positions"]) is int and manifest["authorized_stand_positions"] == 0,
                "expected the locally sealed §177a overlay")
    module = tree / MODULE
    info = _regular(module)
    old = module.read_bytes()
    old_sha = matrix.digest(old)
    matrix.need(old_sha == manifest["test_files"][MODULE.as_posix()], "parent module hash differs")
    adapter = (HERE.parent / "c4_177a" / "adapter.rs").read_bytes()
    matrix.need(old.endswith(adapter) and matrix.digest(adapter) == manifest["adapter_sha256"],
                "parent loader or gates differ")
    matrix.need(old.count(OLD_ENTRY) == old.count(LOADER_START) == old.count(GATE_START) == 1,
                "diagnostic template has different entry or loader boundaries")
    start, end = old.index(LOADER_START), old.index(GATE_START)
    matrix.need(old.index(OLD_ENTRY) < start < end, "unexpected diagnostic module ordering")
    rust_path = HERE / "entry.rs"
    rust = rust_path.read_bytes()
    marker = b"@C4_SHORT_REGISTRY@"
    matrix.need(rust.count(marker) == 1, "short roster template differs")
    registry = _registry()
    rendered = rust.replace(marker, matrix.json_bytes(registry).rstrip(b"\n"))
    content = old[:start].replace(OLD_ENTRY, NEW_ENTRY) + b"\n" + rendered + old[end:]

    with NamedTemporaryFile(dir=module.parent, prefix=".c4-177b-", delete=False) as pending:
        staged = Path(pending.name)
        try:
            pending.write(content)
            pending.flush()
            os.fsync(pending.fileno())
            pending.close()
            staged.chmod(stat.S_IMODE(info.st_mode))
            _regular(module)
            matrix.need(module.read_bytes() == old, "diagnostic module changed during installation")
            os.replace(staged, module)
        finally:
            staged.unlink(missing_ok=True)
    return dict(adapter="c4-177b", runtime="s2-c4-short", entry=TEST,
                positions=[entry["row"]["attempt_id"] for entry in registry],
                parent_manifest_sha256=matrix.digest(manifest_raw),
                entry_source_sha256=matrix.digest(rust),
                changes={MODULE.as_posix(): dict(before=old_sha, after=matrix.digest(content))})


def install_package(tree: Path) -> dict:
    """Bind the S2 fixture launcher to its own release directory after transport."""
    receipt = install(tree)
    target = MODULE.parent.parent / "hc2_daemon_process.rs"
    path = tree / target
    _regular(path)
    original = path.read_bytes()
    before = matrix.digest(original)
    expected = json.loads((tree / PARENT_MANIFEST).read_bytes())["test_files"][target.as_posix()]
    matrix.need(before == expected, "S2 launcher changed")
    old = b'''            value_profile,
            Path::new(env!("CARGO_BIN_EXE_hydracache-server")),'''
    new = b'''            value_profile,
            &std::env::current_exe().unwrap().parent().unwrap().parent().unwrap()
                .join("hydracache-server"),'''
    matrix.need(original.count(old) == 1, "unexpected S2 binary selection")
    path.write_bytes(original.replace(old, new))
    receipt["changes"][target.as_posix()] = dict(before=before, after=matrix.digest(path.read_bytes()))
    return receipt


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("tree", type=Path)
    print(json.dumps(install_package(cli.parse_args().tree), indent=2, sort_keys=True))
