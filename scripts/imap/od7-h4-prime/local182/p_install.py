"""Compose the prepared P recorder in a disposable copy of the archived S2 source."""
from hashlib import file_digest
import importlib.util
import json
from pathlib import Path
import shutil
import tarfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
OLD = HERE.parent / "repeat/local/buffer"
SOURCE = ROOT / "target/od7-pipeline-075/section-175c/source-s2-175c/source.tar.gz"
SOURCE_SHA = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
S2_MAIN = "27e89f459339ad268d85131eb326b4e937710d62269d859c3e67814b7bb662cb"

def sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()

def library(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

old = library(OLD / "install.py")

def rows_source():
    """Return original §162 row types with the page preparation method added."""
    source = (OLD / "capture.rs").read_text(encoding="utf-8")
    source = old.once(source, "#[derive(Debug, PartialEq, Eq)]", "#[cfg(test)]\n#[derive(Debug, PartialEq, Eq)]")
    source = old.once(source, "pub(super) fn admission(", "#[cfg(test)]\npub(super) fn admission(")
    source = old.once(source, "    pub(super) fn new(limit: usize)", "    #[cfg(test)]\n    pub(super) fn new(limit: usize)")
    return old.once(source, "impl Rows {",
        """impl Rows {
    pub(super) fn prepared(limit: usize) -> Result<Self, std::collections::TryReserveError> {
        let mut staged = Vec::<Row>::new();
        staged.try_reserve_exact(limit)?;
        let spare = staged.spare_capacity_mut();
        spare.fill_with(std::mem::MaybeUninit::zeroed);
        std::hint::black_box(spare);
        Ok(Self { staged, limit, error_bytes: 0 })
    }

    #[cfg(test)]
    pub(super) fn reserved_bytes(&self) -> usize {
        self.staged.capacity() * std::mem::size_of::<Row>()
    }
""")

def compose_window(root):
    """Provide identical row storage and window logic for standalone archive replay."""
    root.mkdir(exist_ok=True)
    for name, body in {"typed_buffer.rs": rows_source(),
                       "p_window.rs": (HERE / "p_window.rs").read_text(encoding="utf-8"),
                       "test_p_window.rs": (HERE / "test_p_window.rs").read_text(encoding="utf-8")}.items():
        with (root / name).open("x", encoding="utf-8", newline="\n") as out:
            out.write(body)
