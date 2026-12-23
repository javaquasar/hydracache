"""Local crossover dispatch journal. A reservation alone never proves a completed launch."""
from pathlib import Path
import shlex
import subprocess
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176d.matrix import need, same, read, sha
from order176e import s2_adapter as ap, stops
from order176g.verify_dispatch import verify_space
from order176h import transition as tr


def auxiliary(packet, action, name, session, limit, manifest=None):
    need(name in tr.NAMES and action in ("export", "cleanup-journal"), "unauthorized follow-up")
    want = dict(session=session, scope=tr.STAGE, area="attempts", key=name, action=action)
    if action == "export":
        want["byte_limit"] = limit
    else:
        need(isinstance(manifest, str) and len(manifest) == 64, "missing transfer manifest")
        want["manifest_sha256"] = manifest
    same(packet, want, "unexpected follow-up packet")


def check_space(section, name, stamp, row, env):
    folder = section / "spaces" / name
    need((folder / "exit").read_text().strip() == "0", "preflight failed")
    return verify_space(name, row, stamp, (folder / "checked.json").read_bytes(),
                        (folder / "stdout.jsonl").read_bytes(), env)


def record(folder, reserve, issued, stamp, log, transmit, save=stops.durable):
    """Prepare all local inputs before the exclusive reservation. Refuse an uncertain result."""
    request = log["request"]
    spec = request["attempt"]
    key = request["order176e_dispatch"]
    name = stamp["position"]
    need(name in tr.NAMES and reserve.name == issued.name == name + ".json" and folder.name == name
         and not reserve.exists() and not issued.exists() and not folder.exists()
         and request["action"] == "attempt" and spec["attempt_id"] == name == key["position"]
         and request["scope"] == tr.STAGE and stamp["packet_sha256"] == ap.digest(request)
         and stamp["marker"] == ap.digest(key), "duplicate or invalid attempt")
    folder.mkdir()
    launch = folder / "launch"
    launch.mkdir()
    save(folder / "passport.json", stamp)
    save(launch / "remote-command.json", log)
    same(read(folder / "passport.json"), stamp, "passport write")
    same(read(launch / "remote-command.json"), log, "command write")
    save(reserve, key)
    need(sha(reserve) == stamp["marker"], "reservation digest")
    result = transmit()
    for path, data in [("ssh.stdout", result.stdout), ("ssh.stderr", result.stderr),
                       ("ssh.exit-code", f"{result.returncode}\n".encode())]:
        with (launch / path).open("xb") as file:
            file.write(data)
    need(result.returncode == 0, "transport failed, key reserved")
    raw = result.stdout
    with (folder / "attempt-receipt.json").open("xb") as file:
        file.write(raw)
    answer = read(folder / "attempt-receipt.json")
    same(answer["attempt"], spec, "unrelated reply")
    need(answer["scope"] == tr.STAGE and answer["registration_sha256"] == request["registration_sha256"]
         and answer["build_receipt_sha256"] == spec["build_receipt_sha256"], "reply identity")
    save(issued, key)
    need(sha(issued) == sha(reserve), "issued record differs")
    return raw


def launch(controller, folder, reserve, issued, stamp, packet):
    # Same framing as the sealed controller's remote_call, with the log written before reservation.
    closure = Path(controller.__file__).read_bytes()
    need(closure == controller.__controller_bytes__ and controller.REPEAT_SCOPE == tr.STAGE,
         "unexpected controller")
    controller.e_dispatch(packet)
    body = controller.json_bytes(packet)
    wire = f"{len(closure)}\n".encode() + closure + f"{len(body)}\n".encode() + body
    log = dict(ssh=controller.SSH, command=controller.REMOTE_BOOT, request=packet,
               controller_sha256=controller.digest(closure), utc=controller.utc())
    command = [*controller.SSH, shlex.join(("python3", "-I", "-B", "-u", "-c", controller.REMOTE_BOOT))]
    def send():
        return subprocess.run(command, input=wire, capture_output=True, timeout=780)
    return record(folder, reserve, issued, stamp, log, send)


def verify(section, name, adapter, env, closed, seal):
    attempt = section / tr.STAGE / "attempts" / name
    stamp = read(attempt / "passport.json")
    marker = section / "issued" / (name + ".json")
    reservation = section / "reserved" / marker.name
    request = read(attempt / "launch/remote-command.json")["request"]
    response = read(attempt / "attempt-receipt.json")
    need(sha(reservation) == sha(marker) == stamp["marker"] == closed["marker"]
         and read(marker) == request["order176e_dispatch"] and request["action"] == "attempt"
         and stamp["position"] == name and stamp["packet_sha256"] == ap.digest(request)
         and stamp["stage_seal"] == seal and stamp["owner"] == tr.OWNER and stamp["previous"] == closed["previous"]
         and request["attempt"] == stamp["attempt"] == response["attempt"]
         and (attempt / "launch/ssh.stdout").read_bytes() == (attempt / "attempt-receipt.json").read_bytes()
         and (attempt / "launch/ssh.exit-code").read_text().strip() == "0", "incomplete dispatch")
    info = check_space(section, name, stamp, adapter.rows[name], env)
    limit = env["budget"]["local_peak_bytes"] // 3
    manifest = sha(attempt / "archive/data/export-receipt.json")
    for action, folder in (("export", "archive"), ("cleanup-journal", "journal")):
        auxiliary(read(attempt / folder / "remote-command.json")["request"], action, name, adapter.build["session"],
                  limit, manifest)
    return info
