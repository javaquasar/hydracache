"""Controls for the §185 C1 native position reader."""
from copy import deepcopy
from pathlib import Path
import shutil
import tempfile
import unittest

import c1_readback as c


class Receipt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.specs,cls.contracts,_ = c.binding()
        cls.folder = c.DEST/"bundle-01"
        cls.manifest = c.read(cls.folder/"manifest.json")
        cls.entry = cls.manifest["positions"][0]
        bundle = c.Bundle(cls.folder,None)
        cls.run_doc,_ = bundle.member(cls.entry["run"])
        cls.observed,_ = bundle.member(cls.entry["observations"])
        cls.block_name = cls.entry["blocks"][0]
        cls.block,_ = bundle.member(cls.block_name)
        cls.part = "block-000-warmup"
        cls.contract = cls.contracts[cls.entry["position"],cls.part]
        cls.expected = cls.observed["phases"][cls.part]

    def phase(self, raw=None, context=None, previous=None):
        return c.phase_summary(deepcopy(self.block["warmup"]) if raw is None else raw,
                               self.contract,self.run_doc["processes"],self.run_doc["members"],None,
                               deepcopy(self.expected) if context is None else context,
                               self.manifest["files"][self.block_name]["sha256"],"format_fixture",
                               dict(clock=None,cpu=None) if previous is None else previous)

    def test_completed_not_reaped_at_cutoff(self):
        raw = deepcopy(self.block["warmup"])
        self.assertEqual(raw["phase"]["attempts"][-1]["done_ns"],raw["window_end_ns"])
        self.assertGreater(raw["reaps"][-1]["reaped_ns"],raw["window_end_ns"])
        self.assertEqual(sum(self.phase(raw)["calls"]),271)
        raw["active_at_window_end"] = 0
        with self.assertRaisesRegex(ValueError,"reap-based activity"):
            self.phase(raw)

    def test_counter_swap_preserves_total(self):
        raw = deepcopy(self.block["warmup"])
        counts = raw["c1_primary"]["calls_after"]
        counts[0],counts[1] = counts[0]+1,counts[1]-1
        self.assertEqual(sum(counts),271)
        with self.assertRaisesRegex(ValueError,"per-slot invocations"):
            self.phase(raw)

    def test_same_calls_with_swapped_partitions(self):
        raw = deepcopy(self.block["warmup"])
        rows = raw["c1_primary"]["rows"]
        first = rows[0]
        later = next(r for r in rows[1:] if r["slot"] == first["slot"])
        first["partition"],later["partition"] = later["partition"],first["partition"]
        with self.assertRaisesRegex(ValueError,"S2 ID route"):
            self.phase(raw)

    def test_generation_is_not_protocol_version(self):
        raw = deepcopy(self.block["warmup"])
        link = raw["c1_primary"]["connections"][0]
        link["connection_generation"],link["protocol_generation"] = link["protocol_generation"],link["connection_generation"]
        with self.assertRaisesRegex(ValueError,"observed generation"):
            self.phase(raw)

    def test_reap_duplicate(self):
        raw = deepcopy(self.block["warmup"])
        raw["reaps"][-1]["id"] = 0
        with self.assertRaisesRegex(ValueError,"release or drain ID order"):
            self.phase(raw)

    def test_value_byte_mutation(self):
        raw = deepcopy(self.block["warmup"])
        reference = raw["c1_primary"]["expected_value"]
        reference["hex"] = ("00" if reference["hex"][:2] != "00" else "ff") + reference["hex"][2:]
        with self.assertRaisesRegex(ValueError,"Value digest"):
            self.phase(raw)

    def test_marks_refused(self):
        raw = deepcopy(self.block["warmup"])
        raw["c1_primary"]["sdk_trace"] = True
        with self.assertRaisesRegex(ValueError,"clean C1 marks"):
            self.phase(raw)

    def test_cpu_process_identity_despite_unchanged_ticks(self):
        raw = deepcopy(self.block["warmup"])
        processes = raw["resources"]["window_end"]
        processes[1]["process"],processes[2]["process"] = processes[2]["process"],processes[1]["process"]
        with self.assertRaisesRegex(ValueError,"CPU process identity"):
            self.phase(raw)

    def test_reused_storage_mount_fails_if_identity_changes(self):
        with self.assertRaisesRegex(ValueError,"storage device or directory"):
            self.phase(previous=dict(clock=None,cpu=None,volumes=[(8,12),(8,11)]))

    def test_changed_phase_witness(self):
        context = deepcopy(self.expected)
        context["block_sha256"] = "0"*64
        with self.assertRaisesRegex(ValueError,"phase observation source or raw binding"):
            self.phase(context=context)
        context = deepcopy(self.expected)
        context["before"].pop("mem_available_bytes")
        with self.assertRaisesRegex(ValueError,"MemAvailable"):
            self.phase(context=context)

    def test_lowered_reserve(self):
        raw = deepcopy(self.block["warmup"])
        raw["c1_primary"]["resources"]["after"]["scratch"]["Ok"]["available_bytes"] = c.FLOOR-1
        with self.assertRaisesRegex(ValueError,"protected reserve"):
            self.phase(raw)

    def test_mutation_counter_reshuffle(self):
        b = self.block
        writes = deepcopy(b["write_counters"])
        counters = writes["after"]["Ok"]
        counters[0],counters[1] = counters[0]+1,counters[1]-1
        with self.assertRaisesRegex(ValueError,"mutation within block"):
            c.check_placement(writes,b["readiness"],b["placement"],self.specs[0],self.run_doc,None)

    def test_run_has_native_rate_field_and_c1_arm(self):
        run = deepcopy(self.run_doc)
        run["rate"] = None
        with self.assertRaisesRegex(ValueError,"native run rate"):
            c.run_profile(run,self.specs[0])
        run["rate"] = c.RATE
        run["arm_a"]["generator"] = "linux"
        with self.assertRaisesRegex(ValueError,"native run arm"):
            c.run_profile(run,self.specs[0])

    def test_real_capture_lacks_network_observation(self):
        obs = deepcopy(self.observed)
        obs["scope"] = "native_capture"
        with self.assertRaisesRegex(ValueError,"missing native network observation"):
            c.position_observation(obs,"native_capture",self.specs[0],self.run_doc,
                                   self.manifest["files"][self.entry["run"]]["sha256"])

    def test_one_and_two_calibration_prefix(self):
        for size in (1,2):
            with self.subTest(size=size),tempfile.TemporaryDirectory(dir=c.DEST) as work:
                folder = Path(work)
                entries = self.manifest["positions"][:size]
                names = {path for record in entries for path in (record["run"],record["observations"],*record["blocks"])}
                for name in names:
                    source,target = self.folder/name,folder/name
                    target.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copyfile(source,target)
                candidate = dict(self.manifest,positions=entries,files={n:self.manifest["files"][n] for n in names})
                c.emit(folder/"manifest.json",candidate)
                result = c.analyze(folder)
                self.assertEqual(result["state"],"incomplete")
                self.assertEqual(result["phase_count"],8*size)
                self.assertEqual(len(result["positions"]),size)
                self.assertEqual(result["forecast"] is not None,size==2)
                self.assertFalse(result["execution_authorized"])
                self.assertEqual(result["aa"],[])
                self.assertEqual(result["contrasts"],[])

    def test_native_scope_requires_external_manifest_pin(self):
        with tempfile.TemporaryDirectory(dir=c.DEST) as work:
            folder = Path(work)
            copied = dict(self.manifest,scope="native_capture")
            c.emit(folder/"manifest.json",copied)
            with self.assertRaisesRegex(ValueError,"external native manifest pin"):
                c.Bundle(folder,None)

    def test_rank_and_inclusive_pause_thresholds(self):
        raw = deepcopy(self.block["warmup"])
        attempts, reaps = raw["phase"]["attempts"],raw["reaps"]
        last = attempts[-1]
        previous_window = raw["window_end_ns"]
        last["primary"]["reply_ns"] = last["primary"]["start_ns"] + 40_000_000
        last["done_ns"] = last["primary"]["reply_ns"]+1
        addition = last["done_ns"]-previous_window
        raw["window_end_ns"] += addition
        raw["phase"]["elapsed_ns"] += addition
        reaps[-1]["reaped_ns"] += addition
        for edge in ("window_end","after"):
            for sample in raw["resources"][edge]:
                sample["read_begin_mono_ns"] += addition
                sample["read_end_mono_ns"] += addition
        context = deepcopy(self.expected)
        context["after"]["mono_ns"] += addition
        result = self.phase(raw,context)
        self.assertEqual(result["pauses"],[[270],[270]])
        self.assertEqual(c.rank(list(range(1,101))),99)

    def test_first_id_requires_explicit_zero_evidence(self):
        import gzip
        from hashlib import sha256
        original = c.DEST / "bundle-first_id_preparation-01"
        with tempfile.TemporaryDirectory(dir=c.DEST.parent) as tmp:
            dst = Path(tmp) / "bundle"
            shutil.copytree(original, dst)
            manifest = c.read(dst / "manifest.json")
            files = manifest["files"]
            record = manifest["positions"][0]
            key = record["blocks"][0]
            observations = record["observations"]
            context = c.read(dst / observations)
            initial = c.json_read(gzip.decompress((dst / key).read_bytes()))

            def publish(name, raw):
                (dst / name).write_bytes(raw)
                files[name] = dict(sha256=sha256(raw).hexdigest(), bytes=len(raw))

            for field in ("control", "measurement", "c1_primary", "releases", "reaps", "attempts",
                          "peak_active", "active_at_window_end", "passed", "complete", "stop_reason"):
                with self.subTest(field=field):
                    block = deepcopy(initial)
                    measurement = block["measurement"]
                    if field == "measurement":
                        block[field] = None
                    elif field in ("attempts", "peak_active"):
                        del measurement["phase"][field]
                    elif field == "passed":
                        measurement[field] = True
                    elif field == "complete":
                        measurement["c1_primary"][field] = True
                    elif field != "control":
                        del measurement[field]
                    publish(key, gzip.compress(c.canonical(block), mtime=0))
                    context["phases"]["block-000-warmup"]["block_sha256"] = files[key]["sha256"]
                    publish(observations, c.canonical(context))
                    (dst / "manifest.json").write_bytes(c.canonical(manifest))
                    if field == "control":
                        self.assertEqual(c.analyze(dst)["stop"]["counts"], [271, 0])
                    else:
                        with self.assertRaises((ValueError, KeyError)):
                            c.analyze(dst)

    def test_s2_archive_native_placement_and_counters(self):
        import common
        import tarfile
        with tarfile.open(common.ARCHIVE) as ar:
            run = c.json_read(ar.extractfile("evidence/run.json").read())
            block = c.json_read(ar.extractfile("evidence/block-000.json").read())

        def verify(b):
            c.check_placement(b["write_counters"], b["readiness"], b["placement"],
                              self.specs[0], run, None, "native_capture")
        verify(block)
        for obj, change in (
                ("placement", lambda x: x["before"]["Ok"]["members"][0].update(generation=75001)),
                ("readiness", lambda x: x["at_window"]["Ok"][0]["consensus"].update(voter_ids=[1, 1, 1])),
                ("readiness", lambda x: x["after"]["Ok"][2]["consensus"].pop("member_ids")),
                ("write_counters", lambda x: x["before"]["Ok"][0].update(ack_failed=1)),
                ("write_counters", lambda x: x["after"].update(Ok=[91,90,90]))):
            b = {name:deepcopy(block[name]) for name in ("write_counters","readiness","placement")}
            change(b[obj])
            with self.assertRaises((ValueError, KeyError)):
                verify(b)
        with self.assertRaises(ValueError):
            verify(self.block)

    def test_prior_model_check(self):
        result = c.read(c.DEST/"receipt-01.json")
        reference = c.read(c.ROOT/"section-183/c1/full-02-summary.json")
        self.assertEqual(result["observed_rows"],[100472,1581056])
        self.assertEqual(result["phase_count"],208)
        self.assertEqual(result["aa_admitted"],{"B":4,"E":4})
        self.assertEqual(len(result["contrasts"]),24)
        self.assertEqual(result["contrasts"],reference["contrasts"])
        for actual,previous in zip(result["positions"],reference["positions"],strict=True):
            for name in "AB":
                checked,base = actual["arms"][name],previous["arms"][name]
                self.assertEqual(checked["counts"],base["counts"])
                if actual["stage"] != "cal":
                    for key in ("p99_ns","sdk_p9999_ns","sdk_ge25_ids","sdk_ge40_ids","cpu"):
                        self.assertEqual(checked[key],base[key],key)
        self.assertFalse(result["execution_authorized"])
        self.assertEqual(result["issued_gets"],0)

    def test_aa_failure_and_partial_receipt_outcomes(self):
        low = c.read(c.DEST/"receipt-low-01.json")
        self.assertEqual(low["stop"]["reason"],"forecast: persistent plus drain and floor")
        self.assertEqual(low["phase_count"],16)
        aa = c.read(c.DEST/"receipt-aa_failure-01.json")
        self.assertEqual(aa["aa_admitted"],{"B":0,"E":4})
        self.assertEqual(aa["contrasts"],[])
        points = {"before_warmup":[0,0],"between_phases":[271,0],"first_id_preparation":[271,0]}
        for scenario,counts in points.items():
            stop = c.read(c.DEST/f"receipt-{scenario}-01.json")
            self.assertEqual(stop["state"],"stop")
            self.assertEqual(stop["stop"]["at"],scenario)
            self.assertEqual(stop["stop"]["counts"],counts)
            self.assertIs(stop["stop"]["repeat_claim_refused"],True)


if __name__ == "__main__":
    unittest.main()
