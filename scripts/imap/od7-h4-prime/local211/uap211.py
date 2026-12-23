"""Local-only §211 startup controller. No data-plane requests, warmup or measurement."""
import argparse
import contextlib
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import time

from evidence211 import (MODES, ORDER, PORTS, NODES, RESERVE, authority, canonical, check_receipt,
                         check_s2, check_live, digest, exact, file_hash, fingerprint, need, owners, read)
from read_grid import unique

HOST = "127.0.0.1"
BASE_CPUS = {0, 5, 6, 7}


def publish(path, obj):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as tmp:
            tmp.write(canonical(obj))
        if os.name == "nt":
            # Windows rename already refuses to replace an existing destination.
            os.rename(name, path)
        else:
            os.link(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def pki(root):
    def openssl(*args):
        return subprocess.check_output(["openssl", *args], cwd=root, stderr=subprocess.PIPE)

    key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    openssl("req", "-new", "-x509", *key, "-keyout", "ca.key", "-out", "ca.pem",
            "-days", "1", "-subj", "/CN=temporary-r9-ca", "-addext", "basicConstraints=critical,CA:TRUE")
    (root / "ext").write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\n"
                              "extendedKeyUsage=clientAuth,serverAuth\nbasicConstraints=CA:FALSE\n")
    leaves = []
    for stem in ("0", "1", "2", "client"):
        openssl("req", "-new", *key, "-keyout", stem + ".key", "-out", "req", "-subj", "/CN=" + stem)
        openssl("x509", "-req", "-in", "req", "-CA", "ca.pem", "-CAkey", "ca.key",
                "-CAcreateserial", "-out", stem + ".pem", "-days", "1", "-extfile", "ext")
        leaves.append(digest(ssl.PEM_cert_to_DER_cert((root / (stem + ".pem")).read_text())))
    (root / "token").write_text(secrets.token_hex(32))
    (root / "imap.toml").write_text(f'tenant = "w10i"\nclient_cert_sha256 = "{leaves[3]}"\n')
    return leaves


def registration(group, pin, leaves):
    now = time.time_ns() // 1_000_000
    return dict(id=group, not_before_unix_ms=now, expires_unix_ms=now + 120_000,
                build_sha256=fingerprint(pin, "binary"),
                members=[dict(node_id=NODES[i], generation=1, address=f"{HOST}:{PORTS[i]}",
                              tls_name="localhost", leaf_sha256=list(bytes.fromhex(leaves[i])))
                         for i in range(3)])


def environment(mode, root, group, slot):
    addr = lambda index: f"{HOST}:{PORTS[index]}"
    options = dict(ROLE="member", CLUSTER_START="bootstrap", NODE_ID=NODES[slot],
                   CLUSTER_ADDR=addr(slot), CLUSTER_ADVERTISE_ADDR=addr(slot),
                   SEEDS=",".join(map(addr, range(3))), STORAGE_DIR=root / f"data-{slot}",
                   CLIENT_API_ENABLED="false", ADMIN_API_ENABLED="true", ADMIN_ADDR=addr(6+slot),
                   HC2_ENABLED="true", HC2_ADDR=addr(9+slot), HC2_CLUSTER_ID="daemon-proof",
                   DISTRIBUTED_HC2_CONFIG=root / "imap.toml", CLIENT_BATCH_PROFILE="w11-256",
                   TLS_ENABLED="true", TLS_CA_PATH=root / "ca.pem", TLS_CERT_PATH=root / f"{slot}.pem",
                   TLS_KEY_PATH=root / f"{slot}.key", DRAIN_TIMEOUT_MS=5000,
                   CLUSTER_AUTH_KEY_ID="local-r9", CLUSTER_AUTH_TOKEN_FILE=root / "token")
    if mode != "U":
        options["OD7_RTT_REGISTRATION"] = root / "registration.json"
    env = {"HYDRACACHE_" + k: str(v) for k, v in options.items()}
    env.update(TOKIO_WORKER_THREADS="2", HC_OD7_S2_ID=group, HC_OD7_S2_PARENT=str(os.getpid()),
               HC_OD7_S2_SLOT=str(slot), HC_OD7_S2_DIR=str(root / "s2"))
    if mode == "P":
        env.update(OD7_R9_DIR=str(root / "probe"), OD7_R9_SLOT=str(slot))
    return env


def member(slot, child):
    need(child.poll() is None, f"child {slot} exited")
    stat = Path(f"/proc/{child.pid}/stat").read_text().rsplit(")", 1)[1].split()
    need(int(stat[1]) == os.getpid(), "changed parent")
    return dict(slot=slot, pid=child.pid, start=int(stat[19]))


def members(children):
    return [member(i, children[i]) for i in range(3)]


def wait(paths, children, root, seconds=12):
    until = time.monotonic() + seconds
    while True:
        members(children)
        need(not (root / "probe/stop").exists() and not (root / "s2/stop").exists(), "early stop")
        if all(p.is_file() for p in paths):
            return [read(p) for p in paths]
        need(time.monotonic() < until, "missing receipt " + next(p.name for p in paths if not p.exists()))
        time.sleep(.02)


def admin(slot, path):
    with contextlib.closing(http.client.HTTPConnection(HOST, PORTS[6 + slot], timeout=2)) as conn:
        conn.request("GET", path, headers={"x-hydracache-client-id": "w10h-probe",
                     "x-hydracache-tenant": "system", "x-hydracache-admin": "true"})
        response = conn.getresponse()
        need(response.status == 200, f"admin status {response.status}")
        return json.loads(response.read(), object_pairs_hook=unique)


def views():
    return [admin(i, "/cluster/overview") for i in range(3)]


def page_set(slot):
    pages = []
    for pos in range(0, 271, 64):
        path = "/management/v1/imap?limit=64"
        if pos:
            path += f"&after={pos - 1}&sequence={pages[0]['observation_sequence']}"
        pages.append(admin(slot, path))
    return pages


def snapshot(children, s2, root, pin):
    started = time.monotonic_ns()
    rows = members(children)
    hashes, masks = [], []
    for slot, row in enumerate(rows):
        hashes.append(file_hash(Path(f"/proc/{row['pid']}/exe")))
        tid = s2[f"grid-{slot}"]["tid"]
        need(Path(f"/proc/{row['pid']}/task/{tid}").is_dir(), "grid thread changed")
        masks.append(sorted(os.sched_getaffinity(tid)))
    exact(hashes, [pin] * 3, "different live executable")
    before = views()
    epoch = authority(before)
    pages = [page_set(i) for i in range(3)]
    owners(pages, epoch)
    after = views()
    need(authority(after) == epoch, "unstable placement")
    return dict(start_ns=started, members=rows, binary_sha256=hashes, grid_cpu=masks,
                begin=before, pages=pages, end=after, end_ns=time.monotonic_ns())


def ready(children, root):
    until = time.monotonic() + 25
    while True:
        wait([], children, root)
        try:
            view = views()
            if all(v.get("leader") for v in view):
                for v in view:
                    need(v["leader"]["term"] == 1 and v["leader"]["node_id"] == NODES[2],
                         "wrong election")
                if all(len(v["members"]) == 3 and all(m["reachable"] for m in v["members"])
                       for v in view):
                    pages = [admin(i, "/management/v1/imap?limit=64") for i in range(3)]
                    if all(p.get("readiness", {}).get("ready") is True for p in pages):
                        return
        except (OSError, http.client.HTTPException):
            pass
        need(time.monotonic() < until, "readiness deadline")
        time.sleep(.1)


def preflight(root, children, sha, *, prepare_command=None):
    probe = root / "probe"
    results = probe / "results"
    workers = wait([results / f"ready-{i}.json" for i in range(3)], children, root)
    for i, worker in enumerate(workers):
        exact(worker, dict(slot=i, pid=children[i].pid, registration_sha256=sha), "foreign worker")
    command = dict(stage="preflight", run=1, loaded=False, start_ns=time.monotonic_ns()+750_000_000,
                   registration_sha256=sha)
    before = time.monotonic_ns()
    if prepare_command is not None:
        prepare_command(command, before)
        wait([], children, root)
        need(time.monotonic_ns() < command["start_ns"], "passport missed command start")
    publish(probe / "commands/0.json", command)
    receipts = wait([results / f"0-{i}.json" for i in range(3)], children, root)
    need(len(list(results.iterdir())) == 6 and len(list((probe / "commands").iterdir())) == 1,
         "unexpected command or response")
    return dict(ready=workers, command=command, published_before_ns=before, receipts=receipts)


def stopped_prefix(probe, children, seconds=3):
    """A marker may precede the last admitted response. Keep even a partial set."""
    deadline = time.monotonic() + seconds
    expected = [probe / "results" / f"0-{i}.json" for i in range(3)]
    while True:
        missing = [i for i, p in enumerate(expected) if not p.is_file()]
        if not missing or time.monotonic() >= deadline or all(p.poll() is not None for p in children.values()):
            return missing
        time.sleep(.02)

def reserve(state, stage, directory, root):
    free = {name: shutil.disk_usage(path).free
            for name, path in (("results", directory), ("private", root))}
    state["reserve"].append(dict(stage=stage, **free))
    need(min(free.values()) >= RESERVE, "below 64 MiB free reserve")


def stop_and_reap(state, children, probe, gate):
    failures = []
    try:
        for path in (probe / "stop", gate / "stop"):
            try:
                path.touch(exist_ok=True)
            except OSError as err:
                failures.append(dict(at=path.parent.name, errno=err.errno))
        if "teardown" not in state and (probe / "commands/0.json").exists():
            state["missing_after_stop"] = stopped_prefix(probe, children)
    finally:
        for child in children.values():
            if child.poll() is None:
                child.kill()
        state["exit_codes"] = [children[slot].wait() for slot in sorted(children)]
        state["stop_errors"] = failures


def run_mode(mode, directory, binary, pin, *, prepare_command=None, finish=None,
             connection_only=False, close_connection=None):
    need(mode in MODES and (not connection_only or
         (mode == "P" and callable(prepare_command) and callable(close_connection)))
         and (connection_only or close_connection is None), "invalid connection-only mode")
    directory.mkdir(mode=0o700)
    group = secrets.token_hex(16)
    state = dict(version=2, mode=mode, order=[], executable_sha256=pin, issued_gets=0, reserve=[],
                 release_eligible=False, preflight=None, snapshots=[])
    if connection_only:
        state.update(connection_only=True, connection_open=None, connection_close=None,
                     connection_errors=[], issued_r9=0, r9_worker_enabled=False)
    children = {}
    with tempfile.TemporaryDirectory(prefix="od7-211-") as private, contextlib.ExitStack() as stack:
        root = Path(private)
        gate = root / "s2"
        probe = root / "probe"
        gate.mkdir(mode=0o700)
        probe.mkdir(mode=0o700)
        try:
            reserve(state, "start", directory, root)
            leaves = pki(root)
            reg = registration(group, pin, leaves) if mode != "U" else None
            expected = digest(canonical(reg)) if reg else None
            if reg:
                publish(root / "registration.json", reg)
            state.update(registration=reg, start_ms=time.time_ns() // 1_000_000)
            reservations = []
            for port in PORTS:
                listener = stack.enter_context(socket.socket())
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((HOST, port))
                reservations.append(listener)
            for slot in ORDER:
                for index in (slot, 6+slot, 9+slot):
                    reservations[index].close()
                with binary.open("rb") as image, (directory / f"daemon-{slot}.log").open("xb") as log:
                    fd = image.fileno()
                    path = f"/proc/self/fd/{fd}"
                    need(file_hash(Path(path)) == pin, "unexpected server image before exec")
                    daemon_env = environment("A" if connection_only else mode, root, group, slot)
                    children[slot] = subprocess.Popen([str(binary)], executable=path, pass_fds=(fd,),
                        env=daemon_env, stdout=log, stderr=subprocess.STDOUT)
                    state["order"].append(slot)
            roster = dict(id=group, parent=os.getpid(), members=members(children))
            state["roster"] = roster
            publish(gate / "roster.json", roster)
            names = ["roster", "release-campaign-2"] + [
                f"{kind}-{i}" for i in range(3) for kind in ("ready", "release-tick", "grid")]
            marks = wait([gate / (n+".json") for n in names], children, root)
            s2 = state["s2"] = dict(zip(names, marks))
            check_s2(s2, roster, expected)
            for slot in range(3):
                tid = s2[f"grid-{slot}"]["tid"]
                need(Path(f"/proc/{children[slot].pid}/task/{tid}").is_dir(), "foreign grid TID")
                os.sched_setaffinity(tid, {slot+1})
            ready(children, root)
            state["snapshots"].append(snapshot(children, s2, root, pin))
            reserve(state, "before_control", directory, root)
            prepare = None
            if prepare_command is not None:
                def prepare(command, before):
                    receipt = prepare_command(directory, state, root, command, before)
                    exact(members(children), state["roster"]["members"], "child changed after passport")
                    return receipt

            if connection_only:
                connect_only(state, root, children, pin, prepare, close_connection)
            elif mode == "P":
                state["preflight"] = preflight(root, children, expected, prepare_command=prepare)
            elif prepare is not None:
                prepare(None, None)
            if not connection_only:
                state["snapshots"].append(snapshot(children, s2, root, pin))
            wait([], children, root)
            if mode != "P" or connection_only:
                need(not any(probe.iterdir()), "unexpected inactive worker")
            else:
                exact([p.name for p in (probe / "commands").iterdir()], ["0.json"], "extra command")
                exact(read(probe / "commands/0.json"), state["preflight"]["command"], "command changed")
                need(len(list((probe / "results").iterdir())) == 6, "late worker output")
            exact({p.stem: read(p) for p in gate.glob("*.json")}, s2, "S2 evidence drift")
            if reg:
                need(file_hash(root / "registration.json") == expected, "registration changed")
            state["end_ms"] = time.time_ns() // 1_000_000
            reserve(state, "end", directory, root)
            check_live(state, mode, pin)
            exact(members(children), roster["members"], "child changed before teardown")
            state.update(teardown="disposable_empty_after_drain", graceful_departure_proved=False,
                         teardown_ns=time.monotonic_ns())
        except Exception as exc:
            if connection_only:
                # The public prefix uses stable stage names even for OS errors.
                state["connection_failure_type"] = type(exc).__name__
            raise
        finally:
            # Only disposable empty fixtures. Never claim a graceful cluster departure.
            try:
                stop_and_reap(state, children, probe, gate)
            finally:
                publish(directory / "prefix.json", state)
                for folder in (gate, probe / "commands", probe / "results"):
                    for p in folder.glob("*.json"):
                        with (directory / (folder.name+"-"+p.name)).open("xb") as out:
                            out.write(p.read_bytes())
                if finish is not None:
                    finish(directory, state, root)
    return check_receipt(state, mode, pin)


def connect_only(state, root, children, pin, prepare, close_connection):
    """Always release the helper, then attempt the R11 recheck before daemon teardown."""
    failed = state["connection_errors"]
    try:
        try:
            receipt = prepare(None, None)
            state["connection_open"] = receipt["connection_receipt"]
            state["connection_clock"] = receipt["clock"]
            need(state["connection_open"] is not None, "clean SDK opening unproven")
        except Exception:
            failed.append("opening_unproven")
    finally:
        try:
            state["connection_close"] = close_connection(state, root)
            need(state["connection_close"]["status"] == "closed", "clean SDK closing unproven")
        except Exception:
            failed.append("closing_unproven")
        finally:
            try:
                state["snapshots"].append(snapshot(children, state["s2"], root, pin))
            except Exception:
                failed.append("r11_recheck_unavailable")
    need(not failed, "connection-only proof incomplete")


def replay(directory, pin):
    plan = read(directory / "plan.json")
    need(not (directory / "failure.json").exists(), "failed prefix")
    exact(plan, dict(version=2, modes=list(MODES), pin=pin, scope="local_preflight",
                     teardown="disposable_empty_after_drain"), "wrong plan")
    groups, seen = [], set()
    for mode in MODES:
        folder = directory / mode
        data = read(folder / "prefix.json")
        key = data["roster"]["id"]
        need(key not in seen, "registration reuse")
        seen.add(key)
        expected = {"s2-" + name: row for name, row in data["s2"].items()}
        if mode == "P":
            trial = data["preflight"]
            expected["commands-0"] = trial["command"]
            for i in range(3):
                expected[f"results-ready-{i}"] = trial["ready"][i]
                expected[f"results-0-{i}"] = trial["receipts"][i]
        exact({p.stem: read(p) for p in folder.glob("*.json") if p.name != "prefix.json"},
              expected, "sidecar mismatch")
        groups.append(check_receipt(data, mode, pin))
    return dict(plan=plan, groups=groups, active_load=False, cost_accepted=False, release_eligible=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--binary", type=Path, help="execute a fresh local preflight, omit to replay")
    args = parser.parse_args()
    directory = args.directory.resolve()
    pin = args.sha256
    fingerprint(pin, "missing build pin")
    if args.binary:
        directory.mkdir(mode=0o700)
        publish(directory / "plan.json", dict(version=2, modes=list(MODES), pin=pin, scope="local_preflight",
                                               teardown="disposable_empty_after_drain"))
        try:
            binary = args.binary.resolve(strict=True)
            need(file_hash(binary) == pin, "foreign executable")
            need((BASE_CPUS | {1, 2, 3}) <= os.sched_getaffinity(0), "insufficient affinity")
            os.sched_setaffinity(0, BASE_CPUS)
            for mode in MODES:
                run_mode(mode, directory / mode, binary, pin)
        except Exception as error:
            publish(directory / "failure.json", dict(reason=str(error), release_eligible=False))
            raise
    need(not (directory / "failure.json").exists(), "failed prefix")
    print(json.dumps(replay(directory, pin), indent=2))


if __name__ == "__main__":
    main()
