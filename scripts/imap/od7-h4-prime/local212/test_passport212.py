"""Independent mutations of the virtual passport. No physical writes."""
from copy import deepcopy
import unittest

import passport212 as p


def controls():
    link = p.pin("group")
    reasons = {}
    for field, value in (("journal", {"fs": "tmpfs"}), ("clock", "realtime"),
                         ("cores", [0, 0, 2, 3, 4, 5, 6, 7, 8]), ("affinity", [0, 1, 2, 3]),
                         ("cgroup", ""), ("cpu_max", "1000 100000"), ("leader", 0),
                         ("pids", [1, 1, 2]), ("member_generation", [1, 2, False]),
                         ("map_sha256", p.pin("other"))):
        plan, raw = p.example(link)
        if field == "journal":
            plan[field].update(value)
        else:
            plan[field] = value
        raw.update(before=deepcopy(plan), after=deepcopy(plan), plan_sha256=p.pin(plan))
        try:
            p.verify(plan, raw, p.pin(plan), link)
        except ValueError as exc:
            reasons[field] = str(exc)
        else:
            raise AssertionError(field)

    mutations = dict(directory=lambda x: x["after"]["journal"].update(directory=p.pin("other")),
                     lost_machine=lambda x: x["after"].pop("machine"),
                     boot=lambda x: x["after"].update(boot=p.pin("other")),
                     free_before=lambda x: x.update(free_before=x["free_before"]-1),
                     free_after=lambda x: x.update(free_after=x["free_after"]-1),
                     no_cleanup=lambda x: x.update(cleaned=False),
                     disk=lambda x: x["results_free"].__setitem__(1, p.RESERVE-1),
                     cpu=lambda x: x.update(no_migration=False),
                     load=lambda x: x.update(background_interference=True),
                     shared=lambda x: x.update(isolated=False),
                     clock_span=lambda x: x.update(end_ns=x["end_ns"]-1),
                     rank=lambda x: x.update(p99_ns=199),
                     omitted=lambda x: x["samples"].pop(),
                     broken_sync=lambda x: x["samples"][5].__setitem__(3, 1),
                     short_write=lambda x: x["samples"][50].__setitem__(2, 4095),
                     offset=lambda x: x["samples"][44].__setitem__(1, 0),
                     zero_duration=lambda x: x["samples"][5].__setitem__(4, 0),
                     duplicate=lambda x: x["samples"].__setitem__(99, x["samples"][98]))
    for name, mutate in mutations.items():
        plan, raw = p.example(link)
        mutate(raw)
        raw["rows_sha256"] = p.pin(raw["samples"])
        try:
            p.verify(plan, raw, p.pin(plan), link)
        except ValueError as exc:
            reasons[name] = str(exc)
        else:
            raise AssertionError(name)
    return reasons


class PassportTests(unittest.TestCase):
    def test_exact_reserve_and_rank(self):
        plan, raw = p.example(p.pin("one"))
        summary = p.verify(plan, raw, p.pin(plan), plan["link"])
        self.assertEqual(summary["model_p99_ns"], 198)
        self.assertEqual(summary["minimum_before_bytes"], 108068864)
        self.assertFalse(summary["release_eligible"])

    def test_registered_source(self):
        plan, raw = p.example(p.pin("one"))
        with self.assertRaisesRegex(ValueError, "source"):
            p.verify(plan, raw, p.pin(plan), p.pin("different"))
        with self.assertRaisesRegex(ValueError, "plan pin"):
            p.verify(plan, raw, p.pin("other"), plan["link"])

    def test_controls(self):
        self.assertEqual(len(controls()), 28)
