"""Functions inserted into the private S2 controller. No transport or launcher here."""


def e_digest(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def e_reference(spec, ref):
    name = spec["attempt_id"]
    row = E_REFERENCES[name]
    need(set(ref) == {"schema_version", "quickack_variant", "map_sha256", "leader_slot", "roster",
                      "owners", "build", "cpu", "blocks", "plans", "order176b"}, "reference shape")
    need(ref["schema_version"] == 2 and ref["quickack_variant"] == "E" and ref["map_sha256"] == PRIME_MAP
         and ref["leader_slot"] == 2 and ref["build"] == E_REG["build"]
         and ref["cpu"] == {"harness": "0,5-7", "members": ["0,5-7"] * 3, "grid": ["1","2","3"]},
         "reference build, placement or map")
    for key, pin in row.items():
        need(e_digest(ref[key]) == pin, "reference differs: " + key)


def e_authority(request):
    need(E_AUTHORITY_SHA is not None, "no separate owner authorization for this registration")
    supplied = request["order176e_authority"]
    bound = {k: v for k, v in E_REG.items() if k != "positions"}
    need(digest(json_bytes(supplied)) == E_AUTHORITY_SHA and
         json_bytes(supplied) == json_bytes(bound | {"registration_sha256": E_REG_SHA,
                                                     "externally_authorized": True}),
         "wrong diagnostic authority")
    return supplied


def e_dispatch(request):
    authority = e_authority(request)
    ref = request["attempt"]["reference_sha256"]
    need(re.fullmatch("[0-9a-f]{64}", ref) and
         request["order176e_dispatch"] == {
             "position": request["attempt"]["attempt_id"], "scope": REPEAT_SCOPE,
             "authority_sha256": E_AUTHORITY_SHA, "reference_sha256": ref,
             "stage_registration_sha256": request["registration_sha256"],
             "registration_sha256": E_REG_SHA, "protocol_sha256": PRIME_SHA},
         "position dispatch differs")
    return authority


def e_issue_document(spec, config_sha, reference_sha):
    # Pure construction. Hash the bytes after namespace allocation, not the registrar's config.
    need(E_AUTHORITY_SHA is not None and reference_sha == spec["reference_sha256"], "no bound authority")
    common = {k: v for k, v in E_REG.items() if k != "positions"}
    return common | dict(issued=True, position=spec["attempt_id"], authority_sha256=E_AUTHORITY_SHA,
                         registration_sha256=E_REG_SHA, config_sha256=config_sha, reference_sha256=reference_sha)


def e_environment(request, stage, reference, cfg, uid, gid):
    authority = e_dispatch(request)
    spec = request["attempt"]
    prime_inputs(spec, request["scope"], request["build"])
    e_reference(spec, load(reference.read_bytes()))
    issue = e_issue_document(spec, file_sha(cfg), file_sha(reference))
    env = {"HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG": str(cfg)}
    for label, obj in (("REGISTRATION", E_REG), ("AUTHORITY", authority), ("ISSUE", issue)):
        path = stage / "tmp" / ("order176e-" + label.lower() + ".json")
        raw = json_bytes(obj)
        create_file(path, raw)
        os.chown(path, uid, gid)
        key = "HC_OD7_ORDER176E_" + label
        env[key], env[key + "_SHA256"] = str(path), digest(raw)
    return env
