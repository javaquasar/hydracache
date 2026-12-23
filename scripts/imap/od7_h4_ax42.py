"""Prepare and run preregistered H4 diagnostics on the dedicated AX42 alias."""

import argparse
import datetime
from decimal import Decimal
import gzip
from hashlib import sha256
import io
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from uuid import uuid4


BASE = "885302834d581280b0369402110bcd20e64b230f"
PROTOCOL_SHA = "baefed0a50f405a193eeecb21cca4c2dd8d1bfe5153e3ee6307afa917049d771"
SERVER = "hydracache-server"
HARNESS = "hc2_daemon_process"
TEST = "od7_h4_ax42_pair"
FLOOR = 64 * 1024**2
SCRATCH_FLOOR = 512 * 1024**2
BACKGROUND = (0, 5, 6, 7)
GRID_CPUS = (1, 2, 3)
PACER_CPU = 4
HARNESS_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
HARNESS_TOOLS = ("ip", "tc", "ss", "findmnt", "sudo", "bash", "getconf", "grep", "head")
TOKEN = re.compile(r"od7-h4-[0-9a-f]{24}\Z")
ID = re.compile(r"[a-z][a-z0-9-]{0,62}\Z")
HEX = re.compile(r"[0-9a-f]{64}\Z")
PART = re.compile(r"[A-Za-z0-9_.-]+\Z")
WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
MAX_SOURCE = 128 * 1024**2
MAX_RESULT = 4 * 1024**3
LOCAL_FLOOR = 512 * 1024**2
EXTRA_CRATES = ("fuzz", "tests/post-publish-consumer", "tools/long-run-supervisor-074", "tools/performance-integrated-074")
CONTRACT_FILES = tuple(f"docs/testing/imap/0.75/{name}.json" for name in
                       ("operation-contract", "resource-bounds", "surface-equivalence", "status"))
SOURCE_ROOTS = ("crates", "vendor", *EXTRA_CRATES, ".cargo", "Cargo.toml", "Cargo.lock", "LICENSE", "README.md",
                "scripts/imap/od7-netem.sh", *CONTRACT_FILES)
SOURCE_SPECIAL = {"Cargo.toml", "Cargo.lock", "LICENSE", "README.md", "scripts/imap/od7-netem.sh", ".cargo/config.toml",
                  "crates/hydracache/tests/support/fault_injector.rs", *CONTRACT_FILES}
SOURCE_EXCLUDED = {"vendor/kube-client/src/client/tls.rs"}
SECRETS = re.compile(r"(?:^|/)(?:\.env(?:\.[^/]+)?|\.git|\.ssh|\.aws|\.codex|id_(?:rsa|ed25519)|credentials|"
                     r"[^/]+\.(?:pem|key|pfx|p12|crt|der))(?:/|$)", re.I)
PEM = re.compile(rb"-----BEGIN (?:CERTIFICATE|[^\r\n]*PRIVATE KEY)-----")
INLINE_SECRET = re.compile(rb"(?i)(?:authorization\s*[:=]\s*['\"]?\s*(?:bearer|basic)\s+[a-z0-9_./+=-]{16,}|(?:ghp_|github_pat_|AKIA)[a-z0-9_]{16,})")
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
       "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "PermitLocalCommand=no",
       "-o", "ControlMaster=no", "-o", "ConnectTimeout=12", "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=9",
       "hydracache-ax42"]
REMOTE_BOOT = ("import sys; s=sys.stdin.buffer; n=int(s.readline()); assert 0<n<1000000; "
               "p=s.read(n); assert len(p)==n; exec(compile(p,'od7_h4_ax42.py','exec'),"
               "{'__name__':'__ax42__','__controller_bytes__':p})")


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def utc():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def digest(raw):
    return sha256(raw).hexdigest()


def file_sha(path):
    with path.open("rb") as stream:
        return hashlib_digest(stream)


def hashlib_digest(stream):
    digestor = sha256()
    for data in iter(lambda: stream.read(1024 * 1024), b""):
        digestor.update(data)
    return digestor.hexdigest()


def json_bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def load(raw):
    def unique(pairs):
        obj = dict(pairs)
        need(len(obj) == len(pairs), "duplicate object key")
        return obj
    return json.loads(raw, object_pairs_hook=unique)


def create_file(path, raw):
    with path.open("xb") as stream:
        stream.write(raw)


def atomic_json(path, value, owner=None):
    scratch = path.with_name(path.name + ".writing")
    create_file(scratch, json_bytes(value))
    if owner is not None:
        os.chown(scratch, *owner)
    scratch.replace(path)


def portable(name):
    path = PurePosixPath(name)
    need(path.parts and not path.is_absolute() and path.as_posix() == name and
         all(PART.fullmatch(part) and part not in {".", ".."} and not part.endswith(".") and
             part.split(".", 1)[0].upper() not in WINDOWS_DEVICES for part in path.parts),
         "invalid relative artifact path")
    return name


def portable_listing(names):
    paths = [portable(name).casefold() for name in names]
    files = set(paths)
    need(len(files) == len(paths) and not any(str(parent) in files for path in files for parent in PurePosixPath(path).parents),
         "archive contains colliding files or file and directory names")


def evidence_digest(stream):
    digestor = sha256()
    previous = b""
    for data in iter(lambda: stream.read(1024 * 1024), b""):
        window = previous + data
        need(not PEM.search(window) and not INLINE_SECRET.search(window), "evidence contains sensitive material")
        digestor.update(data)
        previous = window[-512:]
    return digestor.hexdigest()


def source_name(name):
    portable(name)
    if name in SOURCE_EXCLUDED:
        return False
    parts = PurePosixPath(name).parts
    if name not in SOURCE_SPECIAL and len(parts) >= 4 and parts[0] == "crates" and parts[2] == "tests":
        if parts[1] != "hydracache-server" or parts[3] not in {"hc2_daemon_process.rs", "support", "fixtures"}:
            return False
    roots = ("crates/", "vendor/", *(f"{root}/" for root in EXTRA_CRATES))
    return not SECRETS.search(name) and (name in SOURCE_SPECIAL or name.startswith(roots))


def git(work, *arguments, data=None):
    return subprocess.check_output(["git", "-C", str(work), *arguments], input=data)


def base_objects(work):
    selector = git(work, "ls-tree", "-rz", BASE, "--", *SOURCE_ROOTS)
    objects = {}
    for entry in selector.split(b"\0"):
        if not entry:
            continue
        header, name = entry.split(b"\t", 1)
        mode, kind, oid = header.split()
        name = name.decode("utf-8")
        if not source_name(name):
            continue
        need(kind == b"blob" and mode in {b"100644", b"100755"}, "unsupported source artifact type")
        objects[name] = (oid, int(mode, 8) & 0o777)
    return objects


def source_bundle(work, purpose, overlays, output, snapshot=None):
    work = work.resolve()
    need(git(work, "rev-parse", "HEAD").decode().strip() == BASE, "local HEAD differs from the accepted base")
    objects = base_objects(work)
    need(len(objects) > 100 and {"Cargo.toml", "Cargo.lock", "scripts/imap/od7-netem.sh"} <= objects.keys(),
         "incomplete source selection")
    need(purpose == "warm" or overlays, "a final lock requires the approved overlay")
    need(purpose == "warm" or snapshot is not None, "a final lock requires the frozen Rust snapshot")
    need(len(set(overlays)) == len(overlays), "duplicate overlay inputs")
    files = {}
    blob_stream = io.BytesIO(git(work, "cat-file", "--batch", data=b"".join(oid + b"\n" for oid, _ in objects.values())))
    for name, (oid, mode) in objects.items():
        header = blob_stream.readline().split()
        need(header[:2] == [oid, b"blob"] and len(header) == 3, "unexpected Git blob header")
        size = int(header[2])
        raw = blob_stream.read(size)
        need(len(raw) == size and blob_stream.read(1) == b"\n", "incomplete Git blob")
        files[name] = (raw, mode)
    win_hashes = {}
    for name in overlays:
        need(source_name(name) and (name.endswith((".rs", ".toml", ".proto")) or name == "Cargo.lock"),
             f"overlay is outside the Rust and Cargo allow-list: {name}")
        path = work / name
        need(path.is_file() and path.resolve() == path and not path.is_symlink(), "invalid overlay input")
        raw = path.read_bytes()
        win_hashes[name] = digest(raw)
        files[name] = (raw.replace(b"\r\n", b"\n"), objects[name][1] if name in objects else 0o644)
    frozen = {}
    freeze_sha = None
    if snapshot is not None:
        manifest = (snapshot / "source-sha256.txt").read_bytes()
        freeze_sha = digest(manifest)
        for row in manifest.decode("utf-8").splitlines():
            sha, name = row.split(maxsplit=1)
            need(HEX.fullmatch(sha) and source_name(name) and name not in frozen and name in files and
                 file_sha(snapshot / name) == digest(files[name][0]) == sha, f"source differs from frozen Rust snapshot: {name}")
            frozen[name] = sha
        need(len(frozen) >= 15 and "scripts/imap/od7-netem.sh" in frozen, "incomplete Rust snapshot")
    records = {}
    bundle = output / "source.tar.gz"
    output.mkdir()
    with bundle.open("xb") as stream, gzip.GzipFile(fileobj=stream, mode="wb", mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode="w|") as archive:
        for name, (raw, mode) in sorted(files.items()):
            need(not PEM.search(raw), f"source entry contains key or certificate material: {name}")
            info = tarfile.TarInfo(name)
            info.mode, info.size = mode, len(raw)
            archive.addfile(info, io.BytesIO(raw))
            records[name] = {"mode": mode, "bytes": len(raw), "sha256": digest(raw)}
    need(bundle.stat().st_size <= MAX_SOURCE, "source archive exceeds size limit")
    for name in overlays:
        need(file_sha(work / name) == win_hashes[name], f"overlay changed while sealing: {name}")
    lock = {"schema_version": 1, "base": BASE, "purpose": purpose, "overlays": sorted(overlays),
            "archive_sha256": file_sha(bundle), "files": records}
    if frozen:
        lock["rust_snapshot"] = {"manifest_sha256": freeze_sha, "files": frozen, "windows_raw_overlay_sha256": win_hashes,
                                 "checkout_eol": "LF; convert CRLF only for Windows Rust/Cargo overlays"}
    create_file(output / "source-lock.json", json_bytes(lock))
    return lock


def unpack_source(bundle, lock, destination):
    need(lock["schema_version"] == 1 and lock["base"] == BASE and lock["purpose"] in {"warm", "final"}, "unsupported source lock")
    need(digest(bundle) == lock["archive_sha256"], "incoming archive SHA differs")
    with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as archive:
        members = archive.getmembers()
        names = [entry.name for entry in members]
        portable_listing(names)
        need(set(names) == lock["files"].keys(), "wrong source archive listing")
        need(sum(entry.size for entry in members) <= MAX_SOURCE, "expanded sources exceed size limit")
        for entry in members:
            record = lock["files"][entry.name]
            need(entry.isfile() and source_name(entry.name) and entry.size == record["bytes"] and
                 entry.mode == record["mode"] in {0o644, 0o755}, "invalid source archive entry")
        destination.mkdir()
        for entry in members:
            raw = archive.extractfile(entry).read()
            path = destination / entry.name
            path.parent.mkdir(parents=True, exist_ok=True)
            need(digest(raw) == lock["files"][entry.name]["sha256"] and not PEM.search(raw), "source entry content differs")
            create_file(path, raw)
            path.chmod(entry.mode)
            need(file_sha(path) == lock["files"][entry.name]["sha256"], "written source SHA differs")


def remote_call(output, request, payload=b"", artifact=None):
    if not output.is_dir():
        output.mkdir()
    script = Path(__file__).read_bytes()
    packet = json_bytes(request)
    incoming = f"{len(script)}\n".encode() + script + f"{len(packet)}\n".encode() + packet + payload
    create_file(output / "remote-command.json", json_bytes({"ssh": SSH, "command": REMOTE_BOOT, "request": request,
                                                            "controller_sha256": digest(script), "utc": utc()}))
    command = [*SSH, shlex.join(("python3", "-I", "-B", "-u", "-c", REMOTE_BOOT))]
    if artifact is None:
        result = subprocess.run(command, input=incoming, capture_output=True)
        create_file(output / "ssh.stdout", result.stdout)
        create_file(output / "ssh.stderr", result.stderr)
    else:
        with (output / artifact).open("xb") as stream, (output / "ssh.stderr").open("xb") as stderr:
            result = subprocess.run(command, input=incoming, stdout=stream, stderr=stderr)
    create_file(output / "ssh.exit-code", f"{result.returncode}\n".encode())
    if result.returncode:
        raise ValueError(f"AX42 operation failed, see {output.name}/ssh.stderr")
    return result.stdout


def read_frame(line_limit):
    stream = sys.stdin.buffer
    size = int(stream.readline(32))
    need(0 <= size <= line_limit, "incoming frame exceeds limit")
    data = stream.read(size)
    need(len(data) == size, "truncated incoming frame")
    return data


def checked(*argv, timeout=15):
    return subprocess.check_output(argv, stdin=subprocess.DEVNULL, encoding="utf-8", timeout=timeout).strip()


def filesystem(path):
    return checked("findmnt", "-n", "-o", "FSTYPE", "--target", str(path))


def root_for(token, create=False):
    need(TOKEN.fullmatch(token) and os.getuid() != 0 and platform.machine() == "x86_64", "invalid AX42 workspace context")
    anchor = Path("/dev/shm")
    need(filesystem(anchor) == "tmpfs", "AX42 workspace is not on tmpfs")
    root = anchor / token
    if create:
        root.mkdir(mode=0o700)
        create_file(root / "owner.json", json_bytes({"token": token, "uid": os.getuid(), "utc": utc()}))
    need(root.resolve() == root and root.is_dir() and root.stat().st_uid == os.getuid() and
         root.stat().st_mode & 0o077 == 0, "AX42 workspace is not private and owned")
    owner = load((root / "owner.json").read_bytes())
    need(owner["token"] == token and owner["uid"] == os.getuid(), "AX42 scratch receipt differs")
    return root


def scoped(root, request):
    scope = request.get("scope")
    if scope is None:
        return root
    need(ID.fullmatch(scope), "invalid execution scope")
    path = root / "campaigns" / scope
    need(path.resolve() == path, "execution scope leaves the private root")
    return path


def pressure():
    return {name: (Path("/proc/pressure") / name).read_text().strip() for name in ("cpu", "memory", "io")}


def sample(scratch, persistent):
    return {"utc": utc(), "monotonic_ns": time.monotonic_ns(), "tmpfs_free_bytes": shutil.disk_usage(scratch).free,
            "ext4_free_bytes": shutil.disk_usage(persistent).free, "pressure": pressure()}


def remote_build(request):
    lock = load(read_frame(MAX_SOURCE))
    raw_lock = json_bytes(lock)
    lock_sha = digest(raw_lock)
    need(lock_sha == request["source_lock_sha256"], "remote source lock SHA differs")
    bundle = read_frame(MAX_SOURCE)
    root = root_for(request["session"], create=request["new_session"])
    source = root / f"source-{lock_sha}"
    components = root / "builds"
    components.mkdir(exist_ok=True)
    evidence = components / lock_sha
    evidence.mkdir()
    create_file(evidence / "source-lock.json", raw_lock)
    unpack_source(bundle, lock, source)
    toolset = Path.home() / "hydracache-075-qualification/toolsets/public-20261125"
    cargo = toolset / "cargo/bin/cargo"
    target = root / "target"
    temporary = root / "build-tmp"
    temporary.mkdir(exist_ok=True)
    env = {"HOME": str(Path.home()), "PATH": f"{cargo.parent}:/usr/bin:/bin", "LANG": "C.UTF-8",
           "CARGO_HOME": str(toolset / "cargo"), "RUSTUP_HOME": str(toolset / "rustup"), "CARGO_TARGET_DIR": str(target),
           "TMPDIR": str(temporary), "CARGO_INCREMENTAL": "0", "CARGO_PROFILE_DEV_DEBUG": "0", "CARGO_NET_OFFLINE": "true",
           "PKG_CONFIG_PATH": str(toolset / "dbus-sdk/usr/lib/x86_64-linux-gnu/pkgconfig")}
    rust = subprocess.check_output([str(cargo.parent / "rustc"), "+1.94.0", "-Vv"], env=env, encoding="utf-8")
    need("rustc 1.94.0 " in rust and "host: x86_64-unknown-linux-gnu" in rust, "wrong AX42 offline Rust input")
    args = [str(cargo), "+1.94.0", "test", "--offline", "--locked", "--release", "-j", "4", "-p", SERVER,
            "--features", "od7-read-trace", "--test", HARNESS, "--no-run", "--message-format=json-render-diagnostics"]
    create_file(evidence / "build-command.json", json_bytes({"argv": args, "cwd": str(source), "environment": env, "rust": rust,
                                                             "started_utc": utc(), "kind": lock["purpose"]}))
    with (evidence / "cargo.jsonl").open("xb") as stdout, (evidence / "cargo.stderr.log").open("xb") as stderr, \
            (evidence / "build-resources.jsonl").open("x", encoding="utf-8") as resources:
        build = subprocess.Popen(args, cwd=source, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, start_new_session=True)
        try:
            while build.poll() is None:
                state = sample(root, Path.home())
                resources.write(json.dumps(state) + "\n")
                resources.flush()
                if state["tmpfs_free_bytes"] < SCRATCH_FLOOR:
                    os.killpg(build.pid, signal.SIGTERM)
                    break
                time.sleep(2)
            code = build.wait(timeout=45)
        finally:
            if build.poll() is None:
                os.killpg(build.pid, signal.SIGKILL)
                build.wait()
    for name, record in lock["files"].items():
        need(file_sha(source / name) == record["sha256"], f"build changed locked source: {name}")
    binaries = {}
    if code == 0:
        for line in (evidence / "cargo.jsonl").read_text(encoding="utf-8").splitlines():
            row = load(line)
            name = row.get("target", {}).get("name")
            if row.get("reason") == "compiler-artifact" and name in {SERVER, HARNESS} and row.get("executable"):
                path = Path(row["executable"]).resolve()
                need(path.is_relative_to(target / "release") and path.is_file(), "Cargo executable escaped target/release")
                binaries[name] = {"path": path.relative_to(root).as_posix(), "sha256": file_sha(path)}
        need(binaries.keys() == {SERVER, HARNESS}, "offline build did not expose both exact executables")
    receipt = {"schema_version": 1, "session": request["session"], "purpose": lock["purpose"], "source_lock_sha256": lock_sha,
               "archive_sha256": lock["archive_sha256"], "exit_code": code, "binaries": binaries, "finished_utc": utc(),
               "source_files_checked": len(lock["files"]), "build_command_sha256": file_sha(evidence / "build-command.json")}
    create_file(evidence / "build-receipt.json", json_bytes(receipt))
    return receipt


def local_build(args):
    lock_raw = (args.source / "source-lock.json").read_bytes()
    bundle = (args.source / "source.tar.gz").read_bytes()
    need(len(bundle) <= MAX_SOURCE and digest(bundle) == load(lock_raw)["archive_sha256"], "local source archive SHA differs")
    request = {"action": "build", "session": args.session, "new_session": args.new_session, "source_lock_sha256": digest(lock_raw)}
    payload = f"{len(lock_raw)}\n".encode() + lock_raw + f"{len(bundle)}\n".encode() + bundle
    raw_receipt = remote_call(args.output, request, payload)
    receipt = load(raw_receipt)
    need(receipt["source_lock_sha256"] == digest(lock_raw) and receipt["archive_sha256"] == digest(bundle), "AX42 build receipt differs")
    create_file(args.output / "build-receipt.json", raw_receipt)
    print(json.dumps(receipt, sort_keys=True))
    return receipt["exit_code"]


def registration(raw, noop_smoke=False):
    need(digest(raw) == PROTOCOL_SHA, "unexpected signed-off H4 protocol")
    protocol = load(raw)
    experiment = protocol["experiment"]
    small = experiment["calibration"]
    attempts = []

    def add(kind, stage, group, replicate, generators, order, ops=None, warmup=None, marked=(False, False), gates=()):
        attempts.append({"slot": len(attempts), "attempt_id": f"{group}-{replicate}", "kind": kind, "stage": stage,
                         "group": group, "replicate": replicate, "order": order,
                         "arm_a": {"generator": generators[0], "marked": marked[0]},
                         "arm_b": {"generator": generators[1], "marked": marked[1]},
                         "operations_per_block": ops or experiment["ops_per_measured_block"],
                         "warmup_operations": warmup or experiment["warmup_operations"], "requires_gates": list(gates)})

    def calibration(kind, group, pairing, marked=(False, False)):
        add(kind, "calibration", group, 1, pairing, small["order"], small["operations_per_block"],
            small["warmup_operations"], marked)

    if noop_smoke:
        calibration("noop", "cal-noop", ("tokio", "linux"))
    calibration("owner_get", "cal-get-paced", ("tokio", "linux"), (True, True))
    calibration("owner_get", "cal-get-c1", ("c1", "c1"))
    orders = experiment["paired_order"]
    add("noop", "aa", "noop-c1-control", 1, ("c1", "c1"), "ABBA")
    for design in ("tokio", "linux"):
        for repeat, order in enumerate(orders, 1):
            add("noop", "aa", f"noop-{design}-aa", repeat, (design, design), order[:4])
    for repeat, order in enumerate(orders, 1):
        add("noop", "comparison", "noop-paced-ab", repeat, ("tokio", "linux"), order[:4],
            gates=("noop-tokio-aa", "noop-linux-aa"))
    for design in ("c1", "tokio", "linux"):
        add("owner_get", "observation", f"get-{design}-observation", 1, (design, design), orders[0], marked=(False, True))
        for repeat, order in enumerate(orders, 1):
            add("owner_get", "aa", f"get-{design}-aa", repeat, (design, design), order)
    for repeat, order in enumerate(orders, 1):
        add("owner_get", "comparison", "get-paced-ab", repeat, ("tokio", "linux"), order,
            gates=("get-tokio-aa", "get-linux-aa"))
    return {"schema_version": 1, "plan_id": "h4-ax42-protocol-01", "protocol_sha256": digest(raw),
            "limits": {"diagnostic_threshold_ns": protocol["checks"]["diagnostic_threshold_ns"]}, "attempts": attempts}


def binary_paths(root, build):
    need(build["purpose"] == "final" and build["exit_code"] == 0 and build["binaries"].keys() == {SERVER, HARNESS},
         "a successful final build receipt is required")
    binaries = {}
    for name, row in build["binaries"].items():
        path = root / portable(row["path"])
        need(path.resolve() == path and path.is_relative_to(root / "target/release") and path.is_file() and
             file_sha(path) == row["sha256"], "exact release executable differs")
        binaries[name] = path
    return binaries


def current_inodes():
    return {name: Path(f"/proc/self/ns/{name}").stat().st_ino for name in ("net", "user")}


def namespace_guard(host_inode):
    here = current_inodes()["net"]
    need(os.geteuid() == 0 and here != host_inode and host_inode != 0, "refusing host network namespace")
    links = load(checked("ip", "-j", "link", "show"))
    need([row["ifname"] for row in links] == ["lo"] and not load(checked("ip", "-j", "route", "show")) and
         not load(checked("ip", "-j", "-6", "route", "show", "default")), "private namespace is not empty except loopback")
    return here


def identity(pid, tid, expected_uid, inode, executable, parent=None):
    need(type(pid) is int and type(tid) is int and pid > 1 and tid > 1, "invalid process identity")
    process = Path("/proc") / str(pid)
    thread = process / "task" / str(tid)
    status = dict(line.split(":", 1) for line in (thread / "status").read_text().splitlines() if ":" in line)
    need({int(uid) for uid in status["Uid"].split()} == {expected_uid} and
         (thread / "ns/net").stat().st_ino == inode and (process / "exe").resolve(strict=True) == executable,
         "TID does not belong to the authorized executable, uid and namespace")
    if parent is not None:
        need(int(status["PPid"]) == parent and (thread / "comm").read_text().strip() == "hydracache-grid",
             "placement target is not a grid worker of this harness")
    note = (thread / "stat").read_text().rsplit(")", 1)[1].split()
    return {"pid": pid, "tid": tid, "uid": expected_uid, "netns_inode": inode, "start_ticks": int(note[19]),
            "processor": int(note[36]), "mask": sorted(os.sched_getaffinity(tid))}


def placement(command, request_file, ready_file, uid, gid, inode, harness_pid, binaries, earlier=None):
    raw = request_file.read_bytes()
    roster = load(raw)
    need(roster["schema_version"] == 1 and roster["harness_pid"] == harness_pid, "wrong placement request")
    identity(harness_pid, harness_pid, uid, inode, binaries[HARNESS])
    members = roster["members"]
    need([member["slot"] for member in members] == [0, 1, 2] and len({member["pid"] for member in members}) == 3
         and len({member["grid_tid"] for member in members}) == 3, "wrong grid worker roster")
    before = [identity(row["pid"], row["grid_tid"], uid, inode, binaries[SERVER], harness_pid) for row in members]
    request_read_ns = time.monotonic_ns()
    need(all(type(member["grid_attested_mono_ns"]) is int and 0 < member["grid_attested_mono_ns"] <= request_read_ns and
             type(member["grid_start_ticks"]) is int and member["grid_start_ticks"] == actual["start_ticks"]
             for member, actual in zip(members, before, strict=True)), "grid drive attestation does not match the live task")
    if command == "apply":
        need(all(row["mask"] == list(BACKGROUND) for row in before), "unexpected inherited grid CPU mask")
        for row, cpu in zip(before, GRID_CPUS, strict=True):
            os.sched_setaffinity(row["tid"], {cpu})
    else:
        need(earlier is not None and [(row["pid"], row["tid"], row["start_ticks"]) for row in before] ==
             [(row["pid"], row["tid"], row["start_ticks"]) for row in earlier], "grid worker identity changed before post-readback")
    after = [identity(row["pid"], row["tid"], uid, inode, binaries[SERVER], harness_pid) for row in before]
    need(all(row["mask"] == [cpu] and row["start_ticks"] == first["start_ticks"]
             for row, first, cpu in zip(after, before, GRID_CPUS, strict=True)), "grid worker readback differs")
    atomic_json(ready_file, {"schema_version": 1, "ok": True, "request_sha256": digest(raw), "utc": utc(),
                             "request_read_monotonic_ns": request_read_ns, "monotonic_ns": time.monotonic_ns(),
                             "before": before, "after": after}, (uid, gid))
    return after


def disk_stop(state, baseline, budget):
    used = max(0, baseline - state["ext4_free_bytes"])
    predicted = budget["ext4_peak_bytes"]
    drain = budget["drain_reserve_bytes"]
    remaining = max(0, predicted - used) + drain
    state.update(ext4_start_free_bytes=baseline, ext4_used_since_start=used, ext4_remaining_forecast=remaining,
                 ext4_minimum_free=FLOOR + remaining)
    if state["tmpfs_free_bytes"] < SCRATCH_FLOOR:
        return "tmpfs safety margin reached"
    if state["ext4_free_bytes"] < FLOOR + remaining:
        return "ext4 reserve plus remaining forecast reached"
    if used > predicted:
        return "ext4 peak forecast exceeded"
    return None


def net_snapshot():
    before = time.monotonic_ns()
    qdiscs = load(checked("tc", "-s", "-j", "qdisc", "show", "dev", "lo", timeout=.5))
    filters = {"root": load(checked("tc", "-s", "-j", "filter", "show", "dev", "lo", timeout=.5))}
    if any(row.get("kind") == "prio" and row.get("handle") == "1:" for row in qdiscs):
        filters["1:"] = load(checked("tc", "-s", "-j", "filter", "show", "dev", "lo", "parent", "1:", timeout=.5))
    result = {"monotonic_before_ns": before, "qdisc": qdiscs, "filters": filters}
    result["monotonic_after_ns"] = time.monotonic_ns()
    return result


def unprivileged(uid, gid, *command):
    return ["setpriv", "--reuid", str(uid), "--regid", str(gid), "--init-groups", "--", *map(str, command)]


def harness_env(home, temporary, config):
    return {"PATH": HARNESS_PATH, "LANG": "C.UTF-8", "HOME": str(home), "TMPDIR": str(temporary),
            "HYDRACACHE_RUN_DAEMON_PROCESS_E2E": "1", "HYDRACACHE_OD7_H4_AX42_CONFIG": str(config)}


def run_as_harness(request, environment, *argv):
    env = ["env", "-i", *(f"{name}={value}" for name, value in environment.items())]
    command = unprivileged(request["uid"], request["gid"], "taskset", "--cpu-list", ",".join(map(str, BACKGROUND)), *env, *argv)
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=10)
    return {"argv": list(argv), "exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr}


def private_preflight(request):
    inode = namespace_guard(request["host_inode"])
    subprocess.run(["ip", "link", "set", "dev", "lo", "up"], check=True, timeout=5, stdin=subprocess.DEVNULL)
    namespace_guard(request["host_inode"])
    output = Path(request["probe"])
    hook = Path(request["hook"])
    need(hook.resolve() == hook and file_sha(hook) == request["hook_sha256"], "unexpected probe hook")
    environment = harness_env(request["home"], output, output / "unused-config.json")

    def run(*argv):
        state = run_as_harness(request, environment, *argv)
        need(state["exit_code"] == 0, f"preflight command failed: {argv!r}: {state['stderr']}")
        return state

    tools = {}
    for name in HARNESS_TOOLS:
        executable = shutil.which(name, path=HARNESS_PATH)
        need(executable is not None, f"preflight cannot resolve {name}")
        option = ("CLK_TCK",) if name == "getconf" else ("-V",) if name in {"ip", "tc", "ss", "sudo"} else ("--version",)
        tools[name] = run(name, *option) | {"executable": executable}
    uid = int(run("id", "-u")["stdout"])
    psched = run("cat", "/proc/net/psched")
    links = load(run("ip", "-j", "link", "show")["stdout"])
    interfaces = [row["ifname"] for row in links]
    routes = load(run("ip", "-j", "route", "show", "default")["stdout"])
    need(uid == request["uid"] and uid > 0, "preflight ordinary identity differs")
    need(interfaces == ["lo"] and not routes, "preflight interface or default route differs")
    sockets = {protocol: len(run("ss", selector)["stdout"].splitlines())
               for protocol, selector in (("tcp", "-ltnH"), ("udp", "-lunH"))}
    need(all(count == 0 for count in sockets.values()), "preflight private namespace has listening TCP or UDP sockets")
    need(run("findmnt", "-n", "-o", "FSTYPE", "--target", request["home"])["stdout"].strip() == "ext4",
         "preflight persistent filesystem differs")

    def snapshot(active):
        state = {"qdisc": load(run("tc", "-s", "-j", "qdisc", "show", "dev", "lo")["stdout"]),
                 "qdisc_text": run("tc", "-s", "qdisc", "show", "dev", "lo")["stdout"], "filters": [], "filter_text": "",
                 "netem_packets": None}
        parent = ("parent", "1:") if active else ()
        state["filters"] = load(run("tc", "-s", "-j", "filter", "show", "dev", "lo", *parent)["stdout"])
        state["filter_text"] = run("tc", "filter", "show", "dev", "lo", *parent)["stdout"]
        if active:
            lines = state["qdisc_text"].splitlines()
            for heading, counters in zip(lines, lines[1:]):
                columns = counters.split()
                if heading.startswith("qdisc netem 40:") and len(columns) > 3 and columns[3].isdigit():
                    state["netem_packets"] = int(columns[3])
        return state

    ports = (48101, 48102, 48103)
    expected = {value for port in ports for value in (f"match {port:04x}0000/ffff0000 at 20", f"match 0000{port:04x}/0000ffff at 20")}
    expected_rules = {pair for port in ports for pair in ((port, 0xffff), (port << 16, 0xffff0000))}
    psched_fields = psched["stdout"].split()
    tick_ns = 64 if psched_fields[:3] == ["000003e8", "00000040", "000f4240"] else None
    expected_delay_ns = 100_000 // tick_ns * tick_ns if tick_ns else None
    repetitions = []
    for _ in range(2):
        before = snapshot(False)
        need([row["kind"] for row in before["qdisc"]] == ["noqueue"] and not before["filters"], "preflight found an occupied qdisc")
        try:
            apply = run(str(hook), "apply", "100", ",".join(map(str, ports)))
            active = snapshot(True)
        finally:
            clear = run(str(hook), "clear")
        cleared = snapshot(False)
        need([row["kind"] for row in cleared["qdisc"]] == ["noqueue"] and not cleared["filters"], "preflight private qdisc was not cleared")
        matches = [line.strip() for line in active["filter_text"].splitlines() if line.strip().startswith("match ")]
        leaves = [row for row in active["filters"] if "match" in row.get("options", {})]
        rules = {(int(row["options"]["match"]["value"], 16), int(row["options"]["match"]["mask"], 16)) for row in leaves}
        filters_ok = (len(matches) == len(leaves) == 6 and rules == expected_rules and
                      all(item in active["filter_text"] for item in expected) and
                      all(row["protocol"] == "ip" and row["options"]["flowid"] == "1:4" and row["options"]["match"]["off"] == 20
                          for row in leaves))
        netem = [row for row in active["qdisc"] if row["kind"] == "netem" and row["handle"] == "40:" and row["parent"] == "1:4"]
        delay = netem[0]["options"]["delay"] if len(netem) == 1 else {}
        delay_ns = Decimal(str(delay["delay"])) * 10**9 if "delay" in delay else None
        display = {field for line in active["qdisc_text"].splitlines() if line.startswith("qdisc netem 40:") for field in line.split()}
        delay_ok = (expected_delay_ns is not None and delay_ns == expected_delay_ns and "99us" in display and
                    delay["jitter"] == delay["correlation"] == 0 and active["netem_packets"] == 0)
        repetitions.append({"before": before, "active": active, "cleared": cleared, "apply": apply, "clear": clear,
                            "filters_ok": filters_ok, "delay_ok": delay_ok,
                            "kernel_delay_ns": int(delay_ns) if delay_ns is not None and delay_ns == delay_ns.to_integral_value() else None})
    first, second = repetitions
    verified = first["kernel_delay_ns"] == second["kernel_delay_ns"] and all(row["filters_ok"] and row["delay_ok"] for row in repetitions)
    return {"environment": environment, "tools": tools, **first, "repetitions": repetitions, "psched_read": psched, "tick_ns": tick_ns,
            "ports": ports, "delay_us_each_way": 100, "hook_sha256": request["hook_sha256"],
            "private_netns_inode": inode, "host_netns_inode": request["host_inode"], "uid": uid,
            "interfaces": interfaces, "default_routes": routes, "sockets_opened": 0, "listening_ip_sockets": sockets,
            "verified": verified}


def remote_preflight(request):
    root = root_for(request["session"])
    build = request["build"]
    lock_key = build["source_lock_sha256"]
    raw_build = (root / "builds" / lock_key / "build-receipt.json").read_bytes()
    need(load(raw_build) == build and build["session"] == request["session"], "preflight build binding differs")
    binary_paths(root, build)
    source = root / "builds" / lock_key / "source-lock.json"
    lock = load(source.read_bytes())
    need(file_sha(source) == lock_key, "preflight source binding differs")
    home = Path.home().resolve()
    probe = scoped(root, request) / "preflight"
    probe.mkdir(parents=True, mode=0o700)
    hook = root / f"source-{lock_key}/scripts/imap/od7-netem.sh"
    before = checked("tc", "qdisc", "show", "dev", "lo")
    host = current_inodes()["net"]
    inner = {"action": "private-preflight", "uid": os.getuid(), "gid": os.getgid(), "host_inode": host, "home": str(home),
             "probe": str(probe), "hook": str(hook), "hook_sha256": lock["files"]["scripts/imap/od7-netem.sh"]["sha256"]}
    bootstrap = __controller_bytes__
    packet = json_bytes(inner)
    message = f"{len(bootstrap)}\n".encode() + bootstrap + f"{len(packet)}\n".encode() + packet
    command = ["sudo", "-n", "unshare", "--net", "--", "/usr/bin/python3", "-I", "-B", "-u", "-c", REMOTE_BOOT]
    result = subprocess.run(command, input=message, capture_output=True, timeout=60)
    after = checked("tc", "qdisc", "show", "dev", "lo")
    need(before == after, "preflight observed a change in the host qdisc")
    if result.returncode:
        sys.stderr.buffer.write(result.stderr)
        sys.stderr.buffer.write(result.stdout)
        raise ValueError(f"empty private probe returned {result.returncode}")
    return {"schema_version": 1, "utc": utc(), "scope": request["scope"], "session": request["session"],
            "build_receipt_sha256": digest(raw_build), "host_netns_inode": host, "host_loopback_qdisc_unchanged": before == after,
            "host_qdisc_before": before, "host_qdisc_after": after, "host_allowed_cpus": sorted(os.sched_getaffinity(0)),
            "fs": {"scratch": {"type": filesystem(root), "free": shutil.disk_usage(root).free},
                   "persistent": {"type": filesystem(home), "free": shutil.disk_usage(home).free}},
            "namespace_command": command, "launcher_probe": load(result.stdout)}


def monitor_network(stop, stage):
    with (stage / "namespace-traffic.jsonl").open("x", encoding="utf-8") as samples:
        while not stop.is_set():
            try:
                snapshot = net_snapshot()
            except (OSError, ValueError, subprocess.SubprocessError) as fault:
                snapshot = {"monotonic_ns": time.monotonic_ns(), "read_error": str(fault)}
            samples.write(json.dumps(snapshot) + "\n")
            samples.flush()
            stop.wait(1)


def monitor(child, request, config, stage, binaries, inode, uid, gid, baseline):
    disk = Path(config["private_root"])
    stop_file = Path(config["control"]["stop_file"])
    budget = request["budget"]
    previous = None
    reason = None
    cycle = started = time.monotonic()
    stop_deadline = None
    post = False
    with (stage / "resources.jsonl").open("x", encoding="utf-8") as samples:
        while child.poll() is None:
            try:
                for token in ("placement", "placement_post"):
                    observed = Path(config["control"][f"{token}_request"])
                    acknowledged = Path(config["control"][f"{token}_ready"])
                    if observed.exists() and not acknowledged.exists():
                        need(config["kind"] == "owner_get", "unexpected daemon placement in a no-op")
                        if token == "placement":
                            previous = placement("apply", observed, acknowledged, uid, gid, inode, child.pid, binaries)
                        else:
                            placement("post", observed, acknowledged, uid, gid, inode, child.pid, binaries, previous)
                            post = True
                now = time.monotonic()
                if now >= cycle:
                    snapshot = sample(stage, disk)
                    current_stop = disk_stop(snapshot, baseline, budget)
                    samples.write(json.dumps(snapshot) + "\n")
                    samples.flush()
                    reason = reason or current_stop
                    cycle = now + .10
                if now - started > budget["max_seconds"]:
                    reason = reason or "registered outer timeout"
                if reason and not stop_file.exists():
                    atomic_json(stop_file, {"utc": utc(), "monotonic_ns": time.monotonic_ns(), "reason": reason}, (uid, gid))
                if reason and stop_deadline is None:
                    stop_deadline = now + budget["drain_seconds"]
                if stop_deadline is not None and now > stop_deadline:
                    os.killpg(child.pid, signal.SIGTERM)
                    break
            except (OSError, ValueError, subprocess.SubprocessError) as fault:
                reason = reason or f"monitor reported {type(fault).__name__}: {fault}"
                if stop_deadline is None:
                    stop_deadline = time.monotonic() + budget["drain_seconds"]
                if not stop_file.exists():
                    atomic_json(stop_file, {"utc": utc(), "monotonic_ns": time.monotonic_ns(), "reason": reason}, (uid, gid))
                for token in ("placement", "placement_post"):
                    observed = Path(config["control"][f"{token}_request"])
                    acknowledged = Path(config["control"][f"{token}_ready"])
                    if observed.exists() and not acknowledged.exists():
                        atomic_json(acknowledged, {"schema_version": 1, "ok": False, "failure": reason}, (uid, gid))
            time.sleep(.025)
    return child.wait(timeout=2), reason, previous is not None, post


def private_attempt(request):
    host = request["host_inode"]
    inode = namespace_guard(host)
    os.sched_setaffinity(0, BACKGROUND)
    need(tuple(sorted(os.sched_getaffinity(0))) == BACKGROUND, "controller affinity is not the housekeeping set")
    uid, gid = request["uid"], request["gid"]
    need(type(uid) is int and uid > 0 and type(gid) is int and gid > 0, "invalid workload uid")
    root = Path("/dev/shm") / request["session"]
    need(TOKEN.fullmatch(root.name) and root.resolve() == root and root.stat().st_uid == uid, "wrong private workspace")
    binaries = binary_paths(root, request["build"])
    attempt = request["attempt"]
    need(ID.fullmatch(attempt["attempt_id"]), "invalid attempt ID")
    stage = scoped(root, request) / "attempts" / attempt["attempt_id"]
    need(stage.resolve() == stage and stage.stat().st_uid == uid, "invalid runtime evidence directory")
    subprocess.run(["ip", "link", "set", "dev", "lo", "up"], check=True, timeout=10, stdin=subprocess.DEVNULL)
    namespace_guard(host)
    before = net_snapshot()
    control = {"pacer_cpu": PACER_CPU}
    for name in ("stop_file", "placement_request", "placement_ready", "placement_post_request", "placement_post_ready"):
        control[name] = str(stage / "control" / f"{name}.json")
    source = root / f"source-{request['build']['source_lock_sha256']}"
    hook = source / "scripts/imap/od7-netem.sh"
    config = {"schema_version": 1, **{key: attempt[key] for key in ("kind", "stage", "arm_a", "arm_b", "order",
                                                                    "operations_per_block", "warmup_operations")},
              "evidence_dir": str(stage / "evidence"), "private_root": request["persistent"], "control": control,
              "network": {"kind": "private_netns", "namespace_inode": inode, "host_namespace_inode": host, "netem_hook": str(hook)}}
    cfg = stage / "config.json"
    create_file(cfg, json_bytes(config))
    os.chown(cfg, uid, gid)
    create_file(stage / "namespace.json", json_bytes({"utc": utc(), "host_inode": host, "private_inode": inode, "uid": uid,
                                                       "controller_cpus": sorted(os.sched_getaffinity(0)),
                                                       "interfaces": ["lo"], "initial": before, "netem_hook_sha256": file_sha(hook)}))
    env = ["env", "-i", *(f"{name}={value}" for name, value in harness_env(request["home"], stage / "tmp", cfg).items())]
    need(all(shutil.which(name, path=HARNESS_PATH) for name in HARNESS_TOOLS), "standalone harness environment is missing a required tool")
    command = unprivileged(uid, gid, "taskset", "--cpu-list", ",".join(map(str, BACKGROUND)), *env,
                           binaries[HARNESS], "--ignored", "--exact", TEST, "--nocapture", "--test-threads=1")
    create_file(stage / "harness-command.json", json_bytes({"argv": command, "cwd": str(source), "utc": utc()}))
    baseline = shutil.disk_usage(config["private_root"]).free
    budget = request["budget"]
    need(baseline >= FLOOR + budget["ext4_peak_bytes"] + budget["drain_reserve_bytes"], "storage margin changed before fixture start")
    with (stage / "harness.stdout.log").open("xb") as stdout, (stage / "harness.stderr.log").open("xb") as stderr:
        child = subprocess.Popen(command, cwd=source, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, start_new_session=True)
        stop_sampling = threading.Event()
        network = threading.Thread(target=monitor_network, args=(stop_sampling, stage), daemon=True, name="h4-qdisc-observer")
        network.start()
        try:
            code, reason, installed, post = monitor(child, request, config, stage, binaries, inode, uid, gid, baseline)
        finally:
            stop_sampling.set()
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
            network.join(timeout=3)
    final = net_snapshot()
    create_file(stage / "namespace-final.json", json_bytes(final))
    storage = sample(stage, Path(config["private_root"]))
    last_stop = disk_stop(storage, baseline, budget)
    if last_stop is not None:
        reason = reason or last_stop
    with (stage / "resources.jsonl").open("a", encoding="utf-8") as samples:
        samples.write(json.dumps(storage) + "\n")
    storage["retained_ext4_allocated_bytes"] = int(checked("du", "-sx", "--block-size=1", "--",
                                                            config["private_root"]).split()[0])
    storage["retained_tmpfs_allocated_bytes"] = int(checked("du", "-sx", "--block-size=1", "--", str(stage)).split()[0])
    create_file(stage / "storage-final.json", json_bytes(storage))
    if config["kind"] == "owner_get" and (not installed or not post):
        reason = reason or "missing grid placement handshake before or after fixture work"
    if config["kind"] == "owner_get" and final["qdisc"] != before["qdisc"]:
        left = [row for row in final["qdisc"] if row.get("kind") != "noqueue"]
        if left:
            reason = reason or "unexpected qdisc remained after test cleanup"
    return {"status": "completed" if code == 0 and reason is None else "failed", "exit_code": code, "stop_reason": reason,
            "netns_inode": inode, "uid": uid, "placement_before": installed, "placement_after": post}


def remote_attempt(request):
    root = root_for(request["session"])
    uid, gid = os.getuid(), os.getgid()
    home = Path.home().resolve()
    need(filesystem(home) == "ext4", "persistent daemon root is not ext4")
    build = request["build"]
    saved = root / "builds" / build["source_lock_sha256"] / "build-receipt.json"
    need(load(saved.read_bytes()) == build and build["session"] == request["session"], "unregistered binary build")
    binary_paths(root, build)
    name = request["attempt"]["attempt_id"]
    need(ID.fullmatch(name), "invalid attempt name")
    stage = scoped(root, request) / "attempts" / name
    persistent_root = home / request["session"]
    persistent = scoped(persistent_root, request) / name
    need(not stage.exists() and not persistent.exists(), "attempt already used")
    needed = FLOOR + request["budget"]["ext4_peak_bytes"] + request["budget"]["drain_reserve_bytes"]
    need(shutil.disk_usage(home).free >= needed and shutil.disk_usage(root).free >= SCRATCH_FLOOR, "insufficient protected storage to start")
    stage.mkdir(parents=True, mode=0o700)
    persistent_root.mkdir(mode=0o700, exist_ok=True)
    need(persistent_root.resolve() == persistent_root and persistent_root.stat().st_uid == uid and
         persistent_root.stat().st_mode & 0o077 == 0, "ext4 workspace is not private and owned")
    persistent.mkdir(parents=True, mode=0o700)
    for child in ("evidence", "control", "tmp"):
        (stage / child).mkdir(mode=0o700)
    host = current_inodes()["net"]
    before = checked("tc", "qdisc", "show", "dev", "lo")
    inner = request | {"action": "private", "uid": uid, "gid": gid, "persistent": str(persistent), "home": str(home), "host_inode": host}
    started = utc()
    bootstrap = __controller_bytes__
    packet = json_bytes(inner)
    message = f"{len(bootstrap)}\n".encode() + bootstrap + f"{len(packet)}\n".encode() + packet
    call = ["sudo", "-n", "unshare", "--net", "--", "/usr/bin/python3", "-I", "-B", "-u", "-c", REMOTE_BOOT]
    create_file(stage / "namespace-command.json", json_bytes({"argv": call, "host_inode": host, "protocol_sha256": request["protocol_sha256"],
                                                               "source_lock_sha256": build["source_lock_sha256"], "started_utc": started}))
    result = subprocess.run(call, input=message, capture_output=True)
    create_file(stage / "namespace.stdout", result.stdout)
    create_file(stage / "namespace.stderr", result.stderr)
    state = load(result.stdout) if result.returncode == 0 else {"status": "failed", "exit_code": result.returncode,
                                                                 "stop_reason": "private controller failed"}
    after = checked("tc", "qdisc", "show", "dev", "lo")
    if before != after:
        state.update(status="failed", stop_reason="host loopback qdisc differed during attempt")
    receipt = state | {"attempt": request["attempt"], "started_utc": started, "finished_utc": utc(),
                       "host_qdisc_before": before, "host_qdisc_after": after, "host_qdisc_unchanged": before == after,
                        "registration_sha256": request["registration_sha256"], "build_receipt_sha256": digest(json_bytes(build)),
                        "scope": request.get("scope")}
    create_file(stage / "attempt-receipt.json", json_bytes(receipt))
    return receipt


def give_private_artifacts_to_owner(request):
    token = request["session"]
    name = request["attempt"]["attempt_id"]
    need(TOKEN.fullmatch(token) and ID.fullmatch(name), "invalid private output identity")
    stage = scoped(Path("/dev/shm") / token, request) / "attempts" / name
    need(stage.resolve() == stage and stage.stat().st_uid == request["uid"], "invalid private output directory")
    for name in ("config.json", "namespace.json", "namespace-final.json", "namespace-traffic.jsonl", "storage-final.json", "harness-command.json",
                 "harness.stdout.log", "harness.stderr.log", "resources.jsonl"):
        path = stage / name
        if path.is_file() and not path.is_symlink():
            os.chown(path, request["uid"], request["gid"], follow_symlinks=False)


BUILD_OUTPUTS = {"build-command.json", "build-receipt.json", "build-resources.jsonl", "cargo.jsonl", "cargo.stderr.log", "source-lock.json"}
ATTEMPT_OUTPUTS = {"attempt-receipt.json", "config.json", "namespace.json", "namespace-final.json", "namespace-traffic.jsonl",
                   "namespace-command.json", "namespace.stdout", "namespace.stderr", "harness-command.json", "harness.stdout.log",
                   "harness.stderr.log", "resources.jsonl", "storage-final.json"}
RUST_OUTPUTS = {"manifest.json", "run.json", "verdict.json", "plan.json", "preload.json", "placement-admission.json",
                "placement-after.json", "placement-threads-admission.json", "placement-threads-after.json",
                "rtt-probe.json", "tcp-rtt.json", "network-before.json", "network-active.json",
                "network-after.json", "network-cleanup.json", "retained-server-marks.json"}
CONTROL_OUTPUTS = {f"{name}.json" for name in
                   ("stop_file", "placement_request", "placement_ready", "placement_post_request", "placement_post_ready")}


def export_allowed(area, name):
    portable(name)
    if SECRETS.search(name):
        return False
    if area == "builds":
        return name in BUILD_OUTPUTS
    head, _, tail = name.partition("/")
    return (name in ATTEMPT_OUTPUTS or head == "evidence" and (tail in RUST_OUTPUTS or re.fullmatch(r"block-\d{3}\.json", tail))
            or head == "control" and tail in CONTROL_OUTPUTS)


def export_identity(request):
    root = root_for(request["session"])
    area, key = request["area"], request["key"]
    need((area == "builds" and HEX.fullmatch(key)) or (area == "attempts" and ID.fullmatch(key)), "unknown export root")
    stage = (scoped(root, request) if area == "attempts" else root) / area / key
    need(stage.is_dir() and stage.resolve() == stage and stage.stat().st_uid == os.getuid(), "unsafe export root")
    return root, stage


def export(request):
    _, stage = export_identity(request)
    allowed = {}
    for path in sorted(stage.rglob("*")):
        name = path.relative_to(stage).as_posix()
        if not export_allowed(request["area"], name):
            continue
        need(path.is_file() and not path.is_symlink() and path.resolve() == path, "nonlocal evidence source")
        with path.open("rb") as stream:
            allowed[name] = {"bytes": path.stat().st_size, "sha256": evidence_digest(stream)}
    portable_listing([*allowed, "export-receipt.json"])
    limit = request.get("byte_limit", MAX_RESULT)
    need(type(limit) is int and 0 < limit <= MAX_RESULT and allowed and
         sum(row["bytes"] for row in allowed.values()) <= limit, "invalid export size")
    seal = json_bytes({"schema_version": 1, "session": request["session"], "area": request["area"], "key": request["key"],
                       "files": allowed} | ({"scope": request["scope"]} if "scope" in request else {}))
    marker = stage / "export-receipt.json"
    if marker.is_file():
        need(marker.read_bytes() == seal, "evidence changed after export")
    else:
        create_file(marker, seal)
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz", compresslevel=3) as archive:
        info = tarfile.TarInfo("export-receipt.json")
        info.size = len(seal)
        archive.addfile(info, io.BytesIO(seal))
        for name, row in allowed.items():
            path = stage / name
            with path.open("rb") as stream:
                need(path.stat().st_size == row["bytes"], "evidence size changed after export seal")
                info = tarfile.TarInfo(name)
                info.size = row["bytes"]
                archive.addfile(info, stream)


def verify_export(path, output, request):
    with tarfile.open(path, mode="r:gz") as archive:
        entries = archive.getmembers()
        portable_listing(entry.name for entry in entries)
        need(all(entry.isfile() and entry.size >= 0 for entry in entries) and
             sum(entry.size for entry in entries) <= MAX_RESULT, "unsafe result archive listing")
        receipt_entry = archive.getmember("export-receipt.json")
        need(receipt_entry.size <= 32 * 1024**2, "oversized export receipt")
        seal = archive.extractfile(receipt_entry).read()
        details = load(seal)
        need(details["schema_version"] == 1 and all(details[key] == request[key] for key in ("session", "area", "key")),
             "wrong export receipt identity")
        need(details.get("scope") == request.get("scope"), "wrong export execution scope")
        files = details["files"]
        need({entry.name for entry in entries} == files.keys() | {"export-receipt.json"}, "export receipt listing mismatch")
        for entry in entries:
            if entry.name != "export-receipt.json":
                record = files[entry.name]
                need(export_allowed(request["area"], entry.name) and entry.size == record["bytes"] and
                     HEX.fullmatch(record["sha256"]), "invalid export claim")
                stream = archive.extractfile(entry)
                need(evidence_digest(stream) == record["sha256"], f"AX42 export SHA differs at {entry.name}")
        disk_local(output.parent, sum(entry.size for entry in entries))
        output.mkdir()
        for entry in entries:
            name = entry.name
            file = output / name
            file.parent.mkdir(parents=True, exist_ok=True)
            with file.open("xb") as out:
                shutil.copyfileobj(archive.extractfile(entry), out)
            expected = digest(seal) if name == "export-receipt.json" else files[name]["sha256"]
            need(file_sha(file) == expected, "extracted evidence changed")
    return {"archive_sha256": file_sha(path), "manifest_sha256": digest(seal), "files_checked": len(files)}


def local_fetch(output, request):
    name = "evidence.tar.gz"
    remote_call(output, request | {"action": "export"}, artifact=name)
    checked_export = verify_export(output / name, output / "data", request)
    create_file(output / "verified-transfer.json", json_bytes({**request, **checked_export, "utc": utc()}))
    return checked_export


def dispose_journal(request):
    _, stage = export_identity(request)
    need(request["area"] == "attempts" and file_sha(stage / "export-receipt.json") == request["manifest_sha256"],
         "journal disposal requires the exact transferred evidence manifest")
    receipt = load((stage / "attempt-receipt.json").read_bytes())
    inode = receipt.get("netns_inode")
    if inode:
        for path in Path("/proc").glob("[0-9]*/ns/net"):
            try:
                alive = path.stat().st_ino == inode
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                continue
            need(not alive, "an owned fixture namespace process is still alive")
    home = Path.home().resolve()
    root = home / request["session"]
    journal = scoped(root, request) / request["key"]
    need(root.resolve() == root and root.stat().st_uid == os.getuid() and journal.resolve() == journal
         and journal.is_dir() and journal.stat().st_uid == os.getuid() and filesystem(journal) == "ext4",
         "journal directory failed ownership and filesystem checks")
    shutil.rmtree(journal)
    private_tmp = []
    for path in stage.iterdir():
        if path.name != "tmp" and not re.fullmatch(r"od7-h4-private-marks-[A-Za-z0-9]+", path.name):
            continue
        need(path.resolve() == path and path.is_dir() and path.stat().st_uid == os.getuid(), "scratch candidate is not an owned directory")
        shutil.rmtree(path)
        private_tmp.append(path.name)
    result = {"session": request["session"], "attempt_id": request["key"], "utc": utc(), "journal_removed": not journal.exists(),
              "private_tmpfs_removed": sorted(private_tmp), "transfer_manifest_sha256": request["manifest_sha256"],
              "scope": request.get("scope")}
    create_file(stage / "journal-disposal.json", json_bytes(result))
    return result


def update_attempts(output, binding, roster, skipped):
    summary = []
    for item in roster:
        stage = output / "attempts" / item["attempt_id"]
        receipt = stage / "attempt-receipt.json"
        error = stage / "local-error.json"
        archive = stage / "archive/verified-transfer.json"
        row = {"attempt": item, "status": "unissued", "started_utc": None, "finished_utc": None, "exit_code": None,
               "unissued_reason": skipped.get(item["attempt_id"]), "evidence": None}
        if receipt.is_file():
            row.update(load(receipt.read_bytes()))
        if error.is_file():
            row.update(status="failed", local_error=load(error.read_bytes()))
        if archive.is_file():
            row["evidence"] = archive.parent.relative_to(output).as_posix() + "/data/evidence"
        report = stage / "analysis.json"
        if report.is_file():
            row["analysis"] = {"path": report.relative_to(output).as_posix(), "sha256": file_sha(report),
                               "status": load(report.read_bytes())["status"]}
        summary.append(row)
    atomic_json(output / "controller.json", {"schema_version": 1, **binding, "attempts": summary, "updated_utc": utc()})


CHECKER_FILES = ("od7_verify_h4_ax42.py", "od7_verify_h4.py", "od7_verify_fixture.py", "od7_verify_h32.py", "od7_verify_h33.py")


def frozen_passport(args):
    registration_raw = args.registration.read_bytes()
    registered = load(registration_raw)
    protocol = args.protocol.read_bytes()
    need(registered in (registration(protocol), registration(protocol, True)), "registration differs from fixed plan")
    raw_source = (args.build / "source-lock.json").read_bytes()
    raw_build = (args.build / "build-receipt.json").read_bytes()
    raw_command = (args.build / "build-command.json").read_bytes()
    source, command, build = load(raw_source), load(raw_command), load(raw_build)
    need(build["purpose"] == source["purpose"] == command["kind"] == "final" and build["exit_code"] == 0 and
         source["base"] == BASE and source["overlays"] and
         build["archive_sha256"] == source["archive_sha256"] and build["source_files_checked"] == len(source["files"]) and
         build["source_lock_sha256"] == digest(raw_source) and build["build_command_sha256"] == digest(raw_command) and
         TOKEN.fullmatch(build["session"]) and build["binaries"].keys() == {SERVER, HARNESS}, "a sealed final build is required")
    for row in build["binaries"].values():
        need(portable(row["path"]).startswith("target/release/") and HEX.fullmatch(row["sha256"]), "invalid executable receipt")
    preflight = args.preflight.read_bytes()
    setup = load(preflight)
    need(ID.fullmatch(args.scope), "invalid execution scope")
    probe = setup["launcher_probe"]
    need(setup["scope"] == args.scope and setup["session"] == build["session"] and setup["host_loopback_qdisc_unchanged"] is True and
         setup["build_receipt_sha256"] == digest(raw_build) and setup["host_allowed_cpus"] == list(BACKGROUND) and
         probe["private_netns_inode"] != setup["host_netns_inode"] and probe["uid"] > 0 and probe["interfaces"] == ["lo"] and
         probe["default_routes"] == [] and probe["environment"]["PATH"] == HARNESS_PATH and probe["verified"] is True and
         probe["tools"].keys() == set(HARNESS_TOOLS) and all(row["exit_code"] == 0 for row in probe["tools"].values()) and
         setup["fs"]["scratch"]["type"] == "tmpfs" and setup["fs"]["persistent"]["type"] == "ext4",
         "namespace, launcher tools or filesystem preflight differs")
    home = command["environment"]["HOME"]
    scratch = f"/dev/shm/{build['session']}"
    harness = f"{scratch}/{build['binaries'][HARNESS]['path']}"
    passport = {"schema_version": 1, "protocol_sha256": PROTOCOL_SHA, "registration_sha256": digest(registration_raw),
                "build_receipt_sha256": digest(raw_build), "controller_sha256": file_sha(Path(__file__)), "scope": args.scope,
                "preflight_sha256": digest(preflight), "checker_files": {name: file_sha(args.checker / name) for name in CHECKER_FILES},
                "build": build, "build_command": command, "overlays": source["overlays"], "ssh_argv": SSH,
                "namespace_argv": ["sudo", "-n", "unshare", "--net", "--", "/usr/bin/python3", "-I", "-B", "-u", "-c", REMOTE_BOOT],
                "harness_argv_tail": [harness, "--ignored", "--exact", TEST, "--nocapture", "--test-threads=1"],
                "harness_environment": harness_env(home, "<private-attempt>/tmp", "<private-attempt>/config.json"),
                "network": {"namespace": "new private lo only", "ports": "three runtime member cluster ports",
                            "delay_per_direction_us": 100, "socket_settings": "stock",
                            "netem_hook_sha256": source["files"]["scripts/imap/od7-netem.sh"]["sha256"]},
                "storage": {"ext4_root": f"{home}/{build['session']}/campaigns/{args.scope}",
                            "tmpfs_root": f"{scratch}/campaigns/{args.scope}", "ext4_floor": FLOOR,
                            "minimum_local_free": LOCAL_FLOOR, "minimum_scratch_free": SCRATCH_FLOOR,
                            "external_stop_poll_ms": 100},
                "placement": {"background_cpus": BACKGROUND, "grid_cpus": GRID_CPUS, "pacer_cpu": PACER_CPU}}
    return passport, registered["attempts"]


def validate_budget(budget):
    for key in ("ext4_peak_bytes", "drain_reserve_bytes", "local_peak_bytes", "max_seconds", "drain_seconds"):
        need(type(budget[key]) is int and budget[key] > 0, "invalid registered disk or runtime budget")
    need(budget["max_seconds"] <= 3600 and budget["drain_seconds"] <= 300 and budget["local_peak_bytes"] <= MAX_RESULT,
         "invalid runtime or evidence bound")


def gate_state(roster, base, group):
    reports = []
    for item in roster:
        if item["group"] != group:
            continue
        path = base / item["attempt_id"] / "analysis.json"
        raw = path.read_bytes()
        report = load(raw)
        need(report["attempt_id"] == item["attempt_id"] and report["status"] in {"verified", "not_admitted"},
             "comparison gate has no valid independent result")
        reports.append({"attempt_id": item["attempt_id"], "status": report["status"], "report_sha256": digest(raw)})
    need(len(reports) == 4, "comparison gate does not have four registered A/A controls")
    return {"group": group, "admitted": all(report["status"] == "verified" for report in reports), "reports": reports}


def run_analysis(args, stage, attempt, checker_sha):
    data = stage / "archive/data/evidence"
    if not (data / "manifest.json").is_file():
        return "technical_stop"
    need({name: file_sha(args.checker / name) for name in CHECKER_FILES} == checker_sha, "checker changed after approval")
    command = [sys.executable, "-I", "-B", str(args.checker / CHECKER_FILES[0]), "--pair", str(data),
               "--registration", str(args.registration), "--protocol", str(args.protocol), "--attempt-id", attempt["attempt_id"],
               "--manifest-sha256", file_sha(data / "manifest.json"), "--attempt-directory", str(stage),
               "--build-directory", str(args.build), "--passport", str(args.passport), "--launcher-preflight", str(args.preflight),
               "--out", str(stage / "analysis.json")]
    create_file(stage / "analysis-command.json", json_bytes({"argv": command, "checker_files": checker_sha, "started_utc": utc()}))
    result = subprocess.run(command, capture_output=True, timeout=600)
    create_file(stage / "analysis.stdout", result.stdout)
    create_file(stage / "analysis.stderr", result.stderr)
    create_file(stage / "analysis.exit-code", f"{result.returncode}\n".encode())
    report = load((stage / "analysis.json").read_bytes())
    if result.returncode:
        need(report["status"] == "evidence_invalid", "independent replay failed without a classification")
        return "evidence_invalid"
    need(report["attempt_id"] == attempt["attempt_id"], "independent report belongs to another pair")
    need(report["status"] in {"verified", "not_admitted", "incomparable", "technical_stop"}, "unknown independent result")
    return report["status"]


def disk_local(path, required):
    available = shutil.disk_usage(path).free
    need(available >= LOCAL_FLOOR + required, "insufficient local storage to preserve and extract the trial")
    return available


def conduct_attempt(args, passport, attempt, budget, stage, permit_sha, gates):
    build = passport["build"]
    stage.mkdir()
    try:
        create_file(stage / "passport.json", json_bytes({"attempt": attempt, "attempt_id": attempt["attempt_id"], "budget": budget,
                    "permit_sha256": permit_sha, "protocol_sha256": passport["protocol_sha256"], "scope": passport["scope"],
                    "registration_sha256": passport["registration_sha256"], "build_receipt_sha256": passport["build_receipt_sha256"],
                    "gates": gates, "utc": utc(),
                    "local_free_bytes": disk_local(stage, budget["local_peak_bytes"])}))
        raw = remote_call(stage / "launch", {"action": "attempt", "session": build["session"], "scope": passport["scope"],
                                            "build": build, "attempt": attempt,
                                            "budget": budget, "protocol_sha256": PROTOCOL_SHA,
                                            "registration_sha256": passport["registration_sha256"]})
        receipt = load(raw)
        need(receipt["attempt"] == attempt and receipt["build_receipt_sha256"] == passport["build_receipt_sha256"],
             "wrong attempt receipt")
        create_file(stage / "attempt-receipt.json", raw)
        disk_local(stage, budget["local_peak_bytes"])
        request = {"session": build["session"], "scope": passport["scope"], "area": "attempts", "key": attempt["attempt_id"]}
        transfer = local_fetch(stage / "archive", request | {"byte_limit": budget["local_peak_bytes"] // 3})
        status = run_analysis(args, stage, attempt, passport["checker_files"])
        if receipt["status"] != "completed" or receipt["exit_code"] != 0:
            return "technical_stop" if status != "evidence_invalid" else status
        if status in {"verified", "not_admitted"}:
            raw = remote_call(stage / "journal", request | {"action": "cleanup-journal", "manifest_sha256": transfer["manifest_sha256"]})
            create_file(stage / "journal/journal-disposal.json", raw)
        return status
    except Exception as fault:
        create_file(stage / "local-error.json", json_bytes({"failure": str(fault), "utc": utc()}))
        raise


def local_campaign(args):
    passport, roster = frozen_passport(args)
    passport_raw = args.passport.read_bytes()
    need(json_bytes(passport) == passport_raw, "build, checkers, controller or registration changed after passport")
    permit_raw = args.permit.read_bytes()
    permit = load(permit_raw)
    need(permit["schema_version"] == 1 and permit["approved"] is True and permit["passport_sha256"] == digest(passport_raw),
         "the exact measurement inputs were not approved")
    start, stop = permit["first_slot"], permit["last_slot"]
    need(type(start) is int and type(stop) is int and 0 <= start <= stop < len(roster), "invalid authorized slot interval")
    chosen = roster[start:stop + 1]
    need(permit["phase"] in {"calibration", "campaign"} and
         all((item["stage"] == "calibration") == (permit["phase"] == "calibration") for item in chosen),
         "calibration and campaign require separate permits")
    budgets = permit["budgets"]
    need(budgets.keys() == {item["kind"] for item in chosen}, "missing or extraneous authorized budgets")
    for value in budgets.values():
        validate_budget(value)
    output = args.output.resolve()
    base = output / "attempts"
    base.mkdir(exist_ok=True)
    binding = {key: passport[key] for key in ("protocol_sha256", "registration_sha256", "build_receipt_sha256", "controller_sha256", "scope")}
    binding["passport_sha256"] = digest(passport_raw)
    previous_path = output / "controller.json"
    skipped = {}
    if previous_path.is_file():
        previous = load(previous_path.read_bytes())
        need(all(previous[key] == value for key, value in binding.items()), "changed inputs for an existing campaign")
        skipped = {row["attempt"]["attempt_id"]: row["unissued_reason"] for row in previous["attempts"]
                   if row["status"] == "unissued" and row.get("unissued_reason")}
    for earlier in roster[:start]:
        name = earlier["attempt_id"]
        if name not in skipped:
            stage = base / name
            report = load((stage / "analysis.json").read_bytes())
            need(report["status"] in {"verified", "not_admitted"} and not (stage / "local-error.json").exists() and
                 load((stage / "attempt-receipt.json").read_bytes())["status"] == "completed" and
                 (stage / "journal/journal-disposal.json").is_file(), "an earlier slot has no accepted independent replay")
    need(not any((base / item["attempt_id"]).exists() or item["attempt_id"] in skipped for item in chosen),
         "already resolved authorization interval")
    permit_sha = digest(permit_raw)
    lock = output / "active-attempt.lock"
    create_file(lock, json_bytes({"permit_sha256": permit_sha, "first_slot": start, "last_slot": stop, "utc": utc()}))
    ended = []
    try:
        create_file(output / f"permit-{start:03d}-{stop:03d}.json", permit_raw)
        update_attempts(output, binding, roster, skipped)
        for item in chosen:
            attempt_id = item["attempt_id"]
            gates = [gate_state(roster, base, gate) for gate in item["requires_gates"]]
            if any(not gate["admitted"] for gate in gates):
                skipped[attempt_id] = "one or more registered A/A gates were not admitted"
                ended.append({"attempt_id": attempt_id, "status": "unissued", "gates": gates})
                update_attempts(output, binding, roster, skipped)
                continue
            try:
                status = conduct_attempt(args, passport, item, budgets[item["kind"]], base / attempt_id, permit_sha, gates)
            except Exception as fault:
                status = "technical_stop"
                ended.append({"attempt_id": attempt_id, "status": status, "failure": str(fault)})
            else:
                ended.append({"attempt_id": attempt_id, "status": status})
            if status not in {"verified", "not_admitted"}:
                skipped.update({later["attempt_id"]: f"stopped after {attempt_id}" for later in roster[item["slot"] + 1:]})
                break
            update_attempts(output, binding, roster, skipped)
        return int(any(row["status"] not in {"verified", "not_admitted", "unissued"} for row in ended))
    finally:
        update_attempts(output, binding, roster, skipped)
        create_file(output / f"campaign-{start:03d}-{stop:03d}.json", json_bytes({"permit_sha256": permit_sha, "results": ended, "utc": utc()}))
        lock.unlink()


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_subparsers(dest="mode", required=True)
    source = mode.add_parser("source")
    source.add_argument("--workspace", type=Path, default=Path.cwd())
    source.add_argument("--purpose", choices=("warm", "final"), required=True)
    source.add_argument("--overlay", action="append", default=[])
    source.add_argument("--overlay-snapshot", type=Path)
    source.add_argument("--output", type=Path, required=True)
    build = mode.add_parser("build")
    build.add_argument("--session", default=None)
    build.add_argument("--new-session", action="store_true")
    build.add_argument("--source", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    fetch = mode.add_parser("fetch")
    fetch.add_argument("--session", required=True)
    fetch.add_argument("--area", choices=("builds", "attempts"), required=True)
    fetch.add_argument("--key", required=True)
    fetch.add_argument("--scope")
    fetch.add_argument("--output", type=Path, required=True)
    cleanup = mode.add_parser("cleanup-journal")
    cleanup.add_argument("--transfer", type=Path, required=True)
    cleanup.add_argument("--output", type=Path, required=True)
    register = mode.add_parser("register")
    register.add_argument("--protocol", type=Path, required=True)
    register.add_argument("--include-noop-smoke", action="store_true")
    register.add_argument("--output", type=Path, required=True)
    preflight = mode.add_parser("preflight")
    preflight.add_argument("--build", type=Path, required=True)
    preflight.add_argument("--scope", required=True)
    preflight.add_argument("--output", type=Path, required=True)
    passport = mode.add_parser("passport")
    campaign = mode.add_parser("campaign")
    for operation in (passport, campaign):
        operation.add_argument("--protocol", type=Path, required=True)
        operation.add_argument("--registration", type=Path, required=True)
        operation.add_argument("--build", type=Path, required=True, help="directory with the verified AX42 final build files")
        operation.add_argument("--preflight", type=Path, required=True)
        operation.add_argument("--checker", type=Path, required=True)
        operation.add_argument("--scope", required=True)
        operation.add_argument("--output", type=Path, required=True)
    campaign.add_argument("--passport", type=Path, required=True)
    campaign.add_argument("--permit", type=Path, required=True)
    args = parser.parse_args()
    if args.mode == "source":
        lock = source_bundle(args.workspace, args.purpose, args.overlay, args.output, args.overlay_snapshot)
        print(json.dumps({"files": len(lock["files"]), "archive_sha256": lock["archive_sha256"],
                          "source_lock_sha256": digest(json_bytes(lock))}, sort_keys=True))
        return 0
    if args.mode == "register":
        create_file(args.output, json_bytes(registration(args.protocol.read_bytes(), args.include_noop_smoke)))
        return 0
    if args.mode == "passport":
        value, _ = frozen_passport(args)
        raw = json_bytes(value)
        create_file(args.output, raw)
        print(digest(raw))
        return 0
    if args.mode == "campaign":
        return local_campaign(args)
    if args.mode == "preflight":
        build = load((args.build / "build-receipt.json").read_bytes())
        need(ID.fullmatch(args.scope) and build["purpose"] == "final" and build["exit_code"] == 0, "preflight requires a scoped final build")
        request = {"action": "preflight", "session": build["session"], "build": build, "scope": args.scope}
        raw = remote_call(args.output, request)
        receipt = load(raw)
        create_file(args.output / "preflight.json", raw)
        need(receipt["scope"] == args.scope and receipt["session"] == build["session"], "preflight receipt differs")
        print(digest(raw))
        return int(not receipt["launcher_probe"]["verified"])
    if args.mode == "fetch":
        request = {"session": args.session, "area": args.area, "key": args.key}
        if args.scope is not None:
            request["scope"] = args.scope
        print(json.dumps(local_fetch(args.output, request), sort_keys=True))
        return 0
    if args.mode == "cleanup-journal":
        transfer = load(args.transfer.read_bytes())
        need(transfer["area"] == "attempts" and file_sha(args.transfer.parent / "evidence.tar.gz") == transfer["archive_sha256"] and
             file_sha(args.transfer.parent / "data/export-receipt.json") == transfer["manifest_sha256"], "local transfer contents differ")
        request = {key: transfer[key] for key in ("area", "key", "session", "manifest_sha256")}
        if "scope" in transfer:
            request["scope"] = transfer["scope"]
        raw = remote_call(args.output, request | {"action": "cleanup-journal"})
        create_file(args.output / "journal-disposal.json", raw)
        return 0
    if args.session is None:
        args.session = "od7-h4-" + uuid4().hex[:24]
        args.new_session = True
    need(TOKEN.fullmatch(args.session), "invalid AX42 session token")
    return local_build(args)


if __name__ == "__ax42__":
    os.umask(0o077)
    request = load(read_frame(128 * 1024))
    action = request["action"]
    if action == "export":
        export(request)
    else:
        if action == "private":
            try:
                result = private_attempt(request)
            finally:
                give_private_artifacts_to_owner(request)
        else:
            handler = {"build": remote_build, "attempt": remote_attempt, "cleanup-journal": dispose_journal,
                       "preflight": remote_preflight, "private-preflight": private_preflight}[action]
            result = handler(request)
        sys.stdout.buffer.write(json_bytes(result))
elif __name__ == "__main__":
    sys.exit(cli())
