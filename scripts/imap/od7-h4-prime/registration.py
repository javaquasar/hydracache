"""Functions injected into the sealed, single-file diagnostic controller by compose.py."""

PRIME_PORTS = [18525, 26211, 24747, *range(24611, 24620)]
PRIME_MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
PRIME_EVIDENCE = re.compile(
    r"(?:owners-(?:initial|reference|stable|final|before-preload|reference-rejected|block-\d{3}-(?:before|before-issue|after|measurement-poll-successors))"
    r"|(?:quickack|cpu)-block-\d{3}-(?:warmup|measurement)|cpu-admission)\.json"
)


def prime_env(attempt, reference):
    return {"HYDRACACHE_OD7_FIXED_OWNERS": "1",
            "HYDRACACHE_OD7_FIXED_OWNERS_PORTS": ",".join(map(str, PRIME_PORTS)),
            "HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE": str(reference),
            "HYDRACACHE_OD7_QUICKACK_VARIANT": attempt["quickack_variant"]}


def prime_reference(root, request, attempt):
    path = scoped(root, request) / "references" / attempt["attempt_id"] / "reference.json"
    need(path.resolve() == path and path.is_file() and file_sha(path) == attempt["reference_sha256"],
         "reference path or digest changed")
    return path


def prime_inputs(spec, scope, build):
    need(ID.fullmatch(spec["attempt_id"]) and spec["scope"] == scope and spec["protocol_sha256"] == PRIME_SHA
         and spec["build_receipt_sha256"] == digest(json_bytes(build)) and spec["profile"] == "plain"
         and spec["network"] == {"kind": "private_netns"}
         and spec["stage"] in ("calibration", "observation", "aa"), "unregistered attempt inputs")
    short = spec["stage"] == "calibration"
    need((spec["warmup_operations"], spec["operations_per_block"]) == ((271, 1024) if short else (1024, 12288))
         and spec["order"] in (("ABBA",) if short else ("ABBABAAB", "BAABABBA")), "invalid pair dimensions")
    generator = spec["arm_a"]["generator"]
    need(generator in ("linux", "c1") and spec["arm_a"] == {"generator": generator, "marked": False}
         and spec["arm_b"] == {"generator": generator, "marked": spec["kind"] == "owner_get" and spec["stage"] != "aa"},
         "generator or measurement marks changed")
    if spec["kind"] == "noop":
        need(short and generator == "linux" and spec["schema_version"] == 1, "wrong timer control")
    else:
        need(spec["kind"] == "owner_get" and spec["schema_version"] == 2 and
             spec["quickack_variant"] in set("ABCDE") and spec["map_sha256"] == PRIME_MAP, "wrong policy or map")


def prime_register(request):
    root = root_for(request["session"])
    area = scoped(root, request)
    build = request["build"]
    raw = (root / "builds" / build["source_lock_sha256"] / "build-receipt.json").read_bytes()
    need(raw == json_bytes(build) and build["session"] == request["session"] and request["protocol_sha256"] == PRIME_SHA,
         "unrecognized build or plan")
    binaries = binary_paths(root, build)
    ids = set()
    rows = request["attempts"]
    need(0 < len(rows) <= 64, "invalid registration size")
    for spec in rows:
        prime_inputs(spec, request["scope"], build)
        need(spec["attempt_id"] not in ids, "repeated row")
        ids.add(spec["attempt_id"])
    refs = area / "references"
    refs.mkdir(mode=0o700)
    need(sorted(os.sched_getaffinity(0)) == list(BACKGROUND), "registration cpus changed")
    registrations = []
    output = {}
    for spec in rows:
        attempt = dict(spec)
        name = spec["attempt_id"]
        if spec["kind"] == "owner_get":
            at = refs / name
            at.mkdir(mode=0o700)
            config = {k: spec[k] for k in ("kind","stage","order","arm_a","arm_b","schema_version","quickack_variant",
                                           "warmup_operations","operations_per_block")}
            # Registration only derives the ordered plan. The real namespace is checked at run time.
            config.update(network={"kind":"private_netns","namespace_inode":2,"host_namespace_inode":1,
                                   "netem_hook":str(root / ("source-" + build["source_lock_sha256"]) / "scripts/imap/od7-netem.sh")},
                          control={"pacer_cpu": PACER_CPU,
                                   **{field: str(at / (field + ".json")) for field in
                                      ("stop_file", "placement_request", "placement_ready",
                                       "placement_post_request", "placement_post_ready")}},
                          evidence_dir=str(at / "evidence"), private_root=str(at / "unused"))
            cfg = at / "config.json"
            create_file(cfg, json_bytes(config))
            ref = at / "reference.json"
            env = {"LANG":"C.UTF-8", "HOME":str(Path.home()), "PATH":HARNESS_PATH, "TMPDIR":str(at),
                   "HYDRACACHE_RUN_DAEMON_PROCESS_E2E":"1", "HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG":str(cfg),
                   **prime_env(spec, ref)}
            # /proc preserves offline CPU bits in inherited masks. Pin exactly as at issue.
            cmd = ["taskset", "--cpu-list", ",".join(map(str, BACKGROUND)),
                   str(binaries[HARNESS]), "--ignored", "--exact", "od7_fixed_owners_register",
                   "--nocapture", "--test-threads=1"]
            res = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
            create_file(at / "register.stdout", res.stdout)
            create_file(at / "register.stderr", res.stderr)
            need(res.returncode == 0 and b"test result: ok. 1 passed; 0 failed; 0 ignored" in res.stdout and
                 b"SKIP" not in res.stdout + res.stderr, "registration failed " + name + " " + res.stderr.decode()[-350:])
            raw = ref.read_bytes()
            obj = load(raw)
            need(obj["quickack_variant"] == spec["quickack_variant"] and obj["roster"]["ports"] == PRIME_PORTS
                 and obj["leader_slot"] == 2 and obj["map_sha256"] == PRIME_MAP and obj["schema_version"] == 2
                 and obj["build"] == {k:build["binaries"][n]["sha256"] for k,n in
                                      (("harness_sha256",HARNESS),("daemon_sha256",SERVER))}
                 and obj["cpu"] == {"harness":"0,5-7", "members":["0,5-7"]*3, "grid":["1","2","3"]}
                 and len(obj["plans"]) == 2 * len(spec["order"]), "runtime registration differs")
            attempt["reference_sha256"] = digest(raw)
            output[name] = {"reference":raw.decode(), "stdout":res.stdout.decode(), "stderr":res.stderr.decode(),
                            "config":config}
        registrations.append(attempt)
    saved = {"protocol_sha256": PRIME_SHA, "scope": request["scope"], "attempts": registrations,
             "controller_sha256":digest(__controller_bytes__), "budget":request["budget"],
             "preflight_sha256":request["preflight_sha256"], "qualified":False}
    create_file(area / "registration.json", json_bytes(saved))
    return {"registration":saved,"references":output,"utc":utc()}


def validate_prime(root, request):
    spec = request["attempt"]
    raw = (scoped(root, request) / "registration.json").read_bytes()
    reg = load(raw)
    need(request["protocol_sha256"] == PRIME_SHA == reg["protocol_sha256"] and
         digest(raw) == request["registration_sha256"] and reg["controller_sha256"] == digest(__controller_bytes__) and
         request["budget"] == reg["budget"] and reg["qualified"] is False and
         spec in reg["attempts"] and reg["scope"] == request["scope"], "unregistered measurement")
    prime_inputs(spec, request["scope"], request["build"])
    if spec["kind"] == "owner_get":
        prime_reference(root, request, spec)
