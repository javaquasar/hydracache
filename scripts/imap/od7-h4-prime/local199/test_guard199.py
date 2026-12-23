"""Cross-check denial sites in the test fixture, including an omitted-guard mutation."""
from pathlib import Path
import unittest

BASE = Path("crates/hydracache-server/tests/support")
SITES = [
    ("_schedule", "pub(super) fn build(", "Plan"),
    ("_local189", "async fn preload(", "DriverPreload"),
    ("_planned", "pub(super) async fn preload(", "PlannedPreload"),
    ("_local189", "async fn prepare(", "Warmup"),
    ("_local190", "pub(super) async fn snapshot(", "Snapshot"),
    ("_local194", "async fn block(", "Block"),
    ("_planned", "pub(super) fn new(plan: &CellPlan", "Dispatch"),
]


def check(source, entry, tag):
    body = source.split(entry, 1)[1].split("{", 1)[1].lstrip()
    if body.startswith("#[cfg("):
        body = body.split("\n", 1)[1].lstrip()
    if not body.startswith(f"crate::imap_od7::idle_guard::entering(crate::imap_od7::idle_guard::Path::{tag});"):
        raise ValueError(f"{tag} is not protected at entry")


class GuardTests(unittest.TestCase):
    def test_denial_precedes_each_workload_entry(self):
        for name, entry, tag in SITES:
            source = (BASE / f"imap_od7{name}.rs").read_text()
            check(source, entry, tag)
            mutation = source.replace("crate::imap_od7::idle_guard::entering(",
                                      "unplanned_helper(); crate::imap_od7::idle_guard::entering(")
            with self.assertRaises(ValueError):
                check(mutation, entry, tag)
