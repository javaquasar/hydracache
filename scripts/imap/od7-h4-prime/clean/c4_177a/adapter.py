"""C4 adapter, export receipts and lossless local rehearsal. No remote transport."""
import argparse
import os
import hashlib
import io
import zlib
from pathlib import Path
import sys
import tarfile
import time
import shutil

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import native
import matrix
import loopback
from matrix import need, digest, json_bytes, save
from loopback import read, sha
from c4_177a import edges, journal, placement, witness
import replay_local

EXPORT = {"evidence.tar.gz", "export-receipt.json", "model.json"}
FILES = ["adapter.py", "native.py", "edges.py", "placement.py", "journal.py", "witness.py", "netns.py"]


def controller():
    return digest(json_bytes({p: sha(HERE / p) for p in FILES}))


def inventory(source):
    index = {}
    for p in sorted(source.rglob("*"), key=lambda item: item.relative_to(source).parts):
        need(p.resolve() == p.absolute() and not p.is_symlink(), "redirected raw data")
        if p.is_dir() or p == source / "confirmed.json":
            continue
        need(p.is_file() and p.stat().st_nlink == 1, "invalid raw file")
        index[p.relative_to(source).as_posix()] = [p.stat().st_size, sha(p)]
    return index


def receipt(req, dest, files):
    archive = dest / "evidence.tar.gz"
    return dict(schema=1, attempt_id=req["attempt_id"], key=req["key"], request_sha256=digest(json_bytes(req)),
                native_sha256=req["native_sha256"], archive_sha256=sha(archive), archive_bytes=archive.stat().st_size,
                model_sha256=sha(dest / "model.json"), files=files, local_only=True,
                stand_authorized=False, qualification=False, complete=True)


def response(req, dest):
    return dict(attempt_id=req["attempt_id"], key=req["key"], request_sha256=digest(json_bytes(req)),
                receipt_sha256=sha(dest / "export-receipt.json"), status="delivered", local_only=True)


def pack(req, source, dest, model):
    dest.mkdir()
    files = inventory(source)
    need(sum(size for size, _ in files.values()) + (128 << 20) < shutil.disk_usage(dest).free,
         "insufficient export space")
    with tarfile.open(dest / "evidence.tar.gz", "x:gz", compresslevel=2) as archive:
        for name in files:
            archive.add(source / name, arcname=name, recursive=False)
    save(dest / "model.json", model)
    save(dest / "export-receipt.json", receipt(req, dest, files))
    return response(req, dest)


def verify_pack(req, source, dest, reply):
    need({p.name for p in dest.iterdir()} == EXPORT, "unexpected or missing export file")
    need(json_bytes(reply) == json_bytes(response(req, dest)), "response not bound to export")
    files = inventory(source)
    need((dest / "export-receipt.json").read_bytes() == json_bytes(receipt(req, dest, files)),
         "archive SHA or receipt contents differ")
    # Prove byte identity with the retained primary tree without extracting untrusted names.
    # tarfile's stream reader stops at the tar end marker before gzip CRC/ISIZE.
    # Require exactly one complete member, bounded output and canonical tar padding.
    bound = sum(size for size, _ in files.values()) + 4096 * len(files) + 10240
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        tar_bytes = decoder.decompress((dest / "evidence.tar.gz").read_bytes(), bound + 1)
    except zlib.error as exc:
        raise ValueError("invalid gzip stream or trailer") from exc
    need(len(tar_bytes) <= bound and decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail,
         "truncated, oversized or trailing gzip stream")
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as archive:
        for name, (size, expected) in files.items():
            entry = archive.next()
            need(entry is not None and entry.isfile() and entry.name == name and entry.size == size
                 and not entry.issparse(), "incorrect archive file, type, size or order")
            with archive.extractfile(entry) as stream:
                h = hashlib.sha256()
                while chunk := stream.read(1024 * 1024):
                    h.update(chunk)
                need(h.hexdigest() == expected, f"incorrect file contents: {name}")
        end = archive.offset
        need(archive.next() is None, "additional export member")
        tail = tar_bytes[end:]
        need(1024 <= len(tail) < 10240 + 1024 and len(tar_bytes) % 10240 == 0 and not any(tail),
             "incomplete tar trailer or additional data")
    return len(files)


def observe(req, source, row, grid):
    ev = source / "evidence"
    need(read(ev/"issue-consumed.json") == dict(issue_sha256=digest(json_bytes(req)), key=req["key"],
         profile="P", position=row.attempt_id, runtime="s2-loopback", stand_authorized=False),
         "native issue mismatch")
    obs = read(ev / "resources.json")
    samples = obs["samples"]
    private = req["network_evidence"] == "private_lo_tc"
    need(obs["network"] == "loopback" and obs["isolated"] is private and obs["measured_r9"] is False
         and obs["pid"] == grid["harness_pid"] and obs["handshakes"] == 2 and
         obs["required"] >= native.SHORT_RESERVE and len(samples) >= 2, "wrong local resource record")
    need(all(len(v) == 6 and all(type(n) is int and n >= 0 for n in v) and
             v[0] <= v[1] and min(v[-2:]) >= obs["required"] for v in samples)
         and all(p[1] <= q[0] and p[2] <= q[2] and p[3] <= q[3] for p,q in zip(samples,samples[1:])),
         "space reserve or monotonic counters lost")
    need(samples[0][1] <= grid["admitted_mono_ns"] and samples[-1][0] >= grid["post_mono_ns"],
         "resource coverage does not include drain")
    windows, bounds = [], []
    for i in range(len(row.order)):
        block = ev / f"block-{i:03d}"
        for phase in ("warmup", "measurement"):
            need(read(block / f"gate-{phase}.json") == dict(key=req["key"], block=i, phase=phase, proceed=True),
                 "phase gate not passed")
        marker = read(block / "sensors-off.json")
        need(marker == dict(epoch=i+1, unchanged=True, expected_total_file_bytes=[0]*3,
                            receipts=[dict(written=0, dropped=0, total_file_bytes=0)]*3),
             "server observation was not off")
        raw = read(block / "measurement.json")
        clock = raw["clock"]
        begin = clock["bridge_after_ns"] + clock["start_lead_ns"]
        end = clock["bridge_before_ns"] + clock["start_lead_ns"] + raw["window_end_ns"]
        bounds.append((begin, end))
        inside = [v for v in samples if begin <= v[0] and v[1] <= end]
        need(len(inside) >= 2 and all(inside[-1][j] > inside[0][j] for j in (2,3)),
             "no active loopback traffic inside measurement")
        windows.append(dict(index=i, samples=len(inside), packets=inside[-1][2]-inside[0][2],
                            octets=inside[-1][3]-inside[0][3]))
    scoped = None
    if private:
        from c4_177a import netns
        record = read(ev / "netns.json")
        inode = record["private_inode"]
        ports = read(ev / "block-000/local.json")["roster"]["ports"][:3]
        pids = [obs["pid"]] + [grid["reactors"][j]["pid"] for j in range(3)]
        need(record["scope"] == "external_local_controller" and record["local_only"] is True
             and record["stand_authorized"] is False and ports == PORTS
             and obs["counter_source"] == "thread-self/net/dev" and obs["counter_inode"] == inode
             and record["parent_inode"] != inode and record["setup"]["private_inode"] == inode
             and record["setup"]["parent_inode"] == record["parent_inode"] and record["processes"] ==
             {side:[[pid,inode] for pid in pids] for side in ("before","after")},
             "missing private namespace binding to S2 processes")
        scoped = netns.verify(record["setup"], record["samples"], bounds, ports)
        need(scoped["passed"], "isolated traffic verification")
    return dict(windows=windows, lo_only=True, isolated=private, tc=scoped,
                counter_samples=len(samples), required_bytes=obs["required"],
                minimum_free=min(min(v[-2:]) for v in samples),
                longest_sample_gap_ns=max(q[1]-p[0] for p,q in zip(samples,samples[1:])))


def derived(source):
    return dict(attempt=source.name, exit_code=0, closed=sha(source / "evidence/closed.json"),
                evidence=sha(source / "SHA256SUMS"), reservation=sha(source / "reserved.json"))


def audit(build, source, req, folder, reply, seen):
    row = native.ROWS[req["attempt_id"]]
    expected = matrix.expected_inputs(row)
    expected.pop("row")
    need(req["key"] == digest(json_bytes({k:v for k,v in req.items() if k != "key"}))
         and req["profile"] == "P" and req["qualification"] is False
         and req["stand_authorized"] is False and req["local_only"] is True
         and req["network_evidence"] in ("private_lo_tc", "local_lo_and_separate_model")
         and req["row"] == native.asdict(row) and req["configuration"] == expected, "mismatched issue policy")
    need(source.name == row.attempt_id and read(source/"reserved.json") == req and req["stop_at"] == "never",
         "source not reserved by request")
    need(sha(build / "export" / (source.name + ".json")) == req["native_sha256"], "plan changed")
    dest = folder / "export"
    count = verify_pack(req, source, dest, reply)
    loopback.validate_export(source, row)
    checked = edges.verify(row, source)
    uid, tables = replay_local.position((source.parent, build, row))
    need(uid not in seen, "S2 startup identity reused")
    if read(build / "c4-177a.json")["adapter_sha256"] != "1a527262262843cb20593e787cd3049650ac2d41c61d966da8072b1662836c86":
        root = source / "evidence"
        block = root / "block-000"
        plan = read(block / "plan.json")
        owners = read(root / "owners-initial.json")["Ok"]["observation"]["owners"]
        ref = dict(map_sha256=matrix.MAP, leader_slot=2, owners=owners)
        seq = [replay_local.ck.check_boundary(read(p), plan, ref) for p in
               (root / "owners-preload.json", root / "owners-settled.json", block / "owners-before.json")]
        need(all(x <= y <= z for x,y,z in zip(*seq, strict=True)), "preload ownership sequence regression")
    grid = placement.verify(row, source)
    traffic = observe(req, source, row, grid)
    model = witness.verify(row, source, read(dest / "model.json"))
    need(model["passed"] and model["model_only"] and checked["passed"] and grid["passed"],
         "incomplete edge or supplemental evidence")
    for arm, totals in checked["measured_arms"].items():
        triple = next(t for t in tables["cpu"] if t["arm"] == arm and t["process"] == "triple")
        need(all(triple[k] == totals[k] for k in ("window_ticks", "drain_ticks")) and
             triple["count"] == totals["completed_all"] == (2048 if row.phase == "cal" else 49152),
             "independent CPU denominator or ticks differ")
    if (source/"confirmed.json").exists():
        need(read(source/"confirmed.json") == derived(source), "secondary receipt changed")
    seen.add(uid)
    return dict(passed=True, files=count, unique_start=uid, position=tables["positions"][0], grid=grid,
                traffic=traffic, edge_phases=checked["strict_cpu_phases"], independent_sha256=digest(json_bytes(checked)),
                model=model, cpu=tables["cpu"], phases=tables["phases"], ranks=tables["ranks"],
                local_only=True, qualified=False, stand_authorized=False)


PORTS = [18525, 26211, 24747]  # Sealed S2 member ports. Cross-checked again against the native roster.


def isolated_network(parent):
    from c4_177a import netns
    inode = os.stat("/proc/self/ns/net").st_ino
    need(parent > 0 and parent != inode, "a fresh local netns is required")
    return dict(private_inode=inode, parent_inode=parent, setup=netns.setup(parent, PORTS))


class Local:
    """The journal calls the local process exactly once per key. A replay has no executable."""
    def __init__(self, build, root, work=None, binary=None, private=False, network=None):
        self.build, self.root, self.work, self.binary = build, root, work, binary
        self.private, self.network = private, network
        self.raw = root / "raw"
        self.seen = set()
        self.sent = []
        self.required = native.SHORT_RESERVE

    def send(self, req, folder):
        need(self.binary is not None, "replay cannot send")
        key = req["attempt_id"]
        need(read(folder / "reservation.json")["key"] == req["key"], "reservation absent before transport")
        self.sent.append(key)
        print("begin", key, time.time_ns(), flush=True)
        source = self.raw / key
        native.execute(self.build, self.binary, self.work / "src", self.work / self.root.name / key,
                       source, req, self.required, self.network)
        model = witness.make_model(native.ROWS[key], source)
        reply = pack(req, source, folder / "export", model)
        print("exported", key, time.time_ns(), flush=True)
        return reply

    def validate(self, req, folder, reply):
        source = self.raw / req["attempt_id"]
        result = audit(self.build, source, req, folder, reply, self.seen)
        need(result["traffic"]["required_bytes"] >= (native.SHORT_RESERVE if req["row"]["phase"] == "cal" else self.required),
             "inadequate space policy")
        return result

    def run(self, through):
        self.sent.clear()
        self.seen.clear()
        reqs, pairs = native.prepare(self.build, self.root.name, controller=controller(), private=self.private)
        seal = dict(requests=reqs, pairs=pairs, scope="local functional coverage only", stand_authorized=False)
        if not self.root.exists() and self.binary is not None:
            self.root.mkdir()
            self.raw.mkdir()
            (self.work / self.root.name).mkdir()
            save(self.root / "plan.json", seal)
        need(read(self.root / "plan.json") == seal, "changed rehearsal controller or registration")
        if through > 4:
            for row in matrix.roster()[:4]:
                need((self.root / "journal" / row.attempt_id / "confirmation.json").is_file(),
                     "complete the short prefix before full local coverage")
            prediction = witness.forecast(self.raw)
            need(read(self.root / "forecast.json") == prediction, "short data changed")
            self.required = prediction["per_position"]["required_bytes"]
            if self.binary is not None:
                need(shutil.disk_usage(self.raw).free >= prediction["retained_series"]["required_bytes"],
                     "insufficient shared volume for retained full series")
        confirmations = journal.advance(self.root / "journal", reqs, through, self.send, self.validate)
        for record in confirmations:
            source = self.raw / record["attempt_id"]
            if self.binary is not None and not (source / "confirmed.json").exists():
                save(source / "confirmed.json", derived(source))
            need(read(source / "confirmed.json") == derived(source), "missing secondary receipt")
        if through == 4 and self.binary is not None:
            prediction = witness.forecast(self.raw)
            if not (self.root / "forecast.json").exists():
                save(self.root / "forecast.json", prediction)
            need(read(self.root / "forecast.json") == prediction, "forecast differs")
        return dict(confirmed=len(confirmations), sent=list(self.sent), passed=True, local_only=True,
                    qualification=False, stand_authorized=False, distinct_s2=len(self.seen),
                    **{name:sum(v["metrics"]["position"][name] for v in confirmations)
                       for name in ("warmup","measured","phases")})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("series", type=Path)
    parser.add_argument("through", type=int, choices=[4,12])
    parser.add_argument("result", type=Path)
    parser.add_argument("--local-work", type=Path)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--private", action="store_true")
    parser.add_argument("--parent-inode", type=int)
    args = parser.parse_args()
    need((args.local_work is None) == (args.binary is None) and not args.result.exists(), "incomplete local input")
    if args.binary:
        need((args.local_work / "owner177a").read_text().strip() == "c4-177a-14835cb5f135" and
             args.binary.resolve().parent == args.local_work / "target/release/deps", "wrong executable tree")
    need(bool(args.parent_inode) == bool(args.private and args.binary), "wrong local network mode")
    network = isolated_network(args.parent_inode) if args.parent_inode else None
    local = Local(args.build.resolve(), args.series.resolve(), args.local_work, args.binary, args.private, network)
    result = local.run(args.through)
    save(args.result, result)
    print(result, flush=True)


if __name__ == "__main__":
    main()
