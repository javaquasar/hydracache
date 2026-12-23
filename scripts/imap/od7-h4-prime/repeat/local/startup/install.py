"""Apply startup instrumentation to a freshly extracted §161 diagnostic copy."""
import argparse
import hashlib
import json
from pathlib import Path


HERE = Path(__file__).resolve().parent
# The installer is also copied as a small standalone kit into WSL. In
# that layout it has no repository ancestor.
REPO = next((p for p in HERE.parents
             if p / "scripts/imap/od7-h4-prime/repeat/local/startup" == HERE
             and (p / "Cargo.toml").is_file()), None)
PREFIX = "crates/hydracache-server/"
GRID = PREFIX + "src/grid_host.rs"
DAEMONS = PREFIX + "tests/hc2_daemon_process.rs"
FIXTURE = PREFIX + "tests/support/imap_od7_ax42.rs"
CFG = '#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]'
CFG_TEST = '#[cfg(target_os = "linux")]'
STAMP = "od7-local-startup-overlay.json"
INPUTS = {
    GRID: "a193da8bb3a7d2f0ad75ac56111fabbe461881f1fd133531d289e0765c677238",
    DAEMONS: "96a61f29aaa5d075950cfc7ed0beaff24e122bd52a818f7370fa5b0149b60917",
    FIXTURE: "35a8238963a37fe8c7d60a7a77b0a5b972675009359d6dfef06320ca55734786",
}
BUFFER_STAMP = "od7-local-buffer-overlay.json"
BUFFER_03 = "b2afe71a1296cd0840146dda851b67122537b8dcc2635d092f6191b15014e6ec"
BUFFER_03_CRLF = "f80ce3c9df7d9706eb5fe141b52f118326e474470d84c69aab1f70db9e68158b"
BUFFER_03_FIXTURE = "53a19e00075099a0c6c79edec6143718da2ad06b3240548d4ada6492190c5a18"


def sha(body):
    return hashlib.sha256(body).hexdigest()


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"expected exactly one startup anchor: {old[:95]!r}")
    return text.replace(old, new)


def grid(text):
    def edit(old, new):
        nonlocal text
        text = replace_once(text, old, new)

    edit("const DEFAULT_CLUSTER_NAME", f'{CFG}\n#[path = "od7_local_startup.rs"]\nmod od7_local_startup;\n\nconst DEFAULT_CLUSTER_NAME')
    edit("            if raft_node_id == topology.bootstrap_raft_node_id {\n",
         f"""            if raft_node_id == topology.bootstrap_raft_node_id {{
                {CFG}
                {{
                    od7_local_startup::election_gate("campaign").await?;
                    od7_local_startup::event("campaign_begin", serde_json::Value::Null);
                }}
""")
    edit("            wait_for_raft_leader(&raft).await?;\n",
         f"""            wait_for_raft_leader(&raft).await?;
            {CFG}
            {{
                od7_local_startup::state(&raft, "leader_wait_return");
                od7_local_startup::event("leader_observed", serde_json::Value::Null);
            }}
""")
    edit("    let listener = StdTcpListener::bind(config.cluster_addr).map_err(|error| {",
         f"""    {CFG}
    od7_local_startup::before_bind().await;
    let listener = StdTcpListener::bind(config.cluster_addr).map_err(|error| {{""")
    edit("    listener.set_nonblocking(true).map_err(|error| {\n",
         f"""    {CFG}
    od7_local_startup::event("bind_ok", serde_json::Value::Null);
    listener.set_nonblocking(true).map_err(|error| {{
""")
    serving = """            let _ = server
                .handle(handle)
                .serve(routes.into_make_service())
                .await;"""
    if text.count(serving) != 2:
        raise ValueError("startup transport TLS/cleartext anchors differ")
    text = text.replace(serving, f"""            {CFG}
            if od7_local_startup::enabled() {{
                let mut serving = std::pin::pin!(server.handle(handle).serve(routes.into_make_service()));
                let mut first_poll = true;
                let _ = std::future::poll_fn(|cx| {{
                    let result = serving.as_mut().poll(cx);
                    if first_poll {{
                        first_poll = false;
                        if result.is_pending() {{
                            od7_local_startup::serving();
                        }}
                    }}
                    result
                }}).await;
                return;
            }}
{serving}""")
    edit("        let mut ax42_thread_witness = ax42_grid_thread::pending();\n",
         f"""        let mut ax42_thread_witness = ax42_grid_thread::pending();
        {CFG}
        let mut startup_first_tick = true;
""")
    edit("                    let candidates = discovery.candidates();\n",
         f"""                    {CFG}
                    {{
                        if startup_first_tick {{
                            if od7_local_startup::election_gate("tick").await.is_err() {{
                                break;
                            }}
                            startup_first_tick = false;
                        }}
                        od7_local_startup::state(&handles.raft, "before_tick");
                        od7_local_startup::close_if_requested();
                    }}
                    let candidates = discovery.candidates();
""")
    edit("    handles.diagnostics.record_tick();\n",
         f"""    handles.diagnostics.record_tick();
    {CFG}
    od7_local_startup::before_tick();
""")
    edit("    async fn send_http(&self, message: RaftWireMessage, is_snapshot: bool) -> CacheResult<()> {\n",
         f"""    async fn send_http(&self, message: RaftWireMessage, is_snapshot: bool) -> CacheResult<()> {{
        {CFG}
        let startup_vote = od7_local_startup::vote(&message);
""")
    edit("        let response = self\n            .client\n            .post(format!(\n                \"{}://{}{}\",\n                self.scheme, peer.endpoint, DEFAULT_RAFT_APPEND_PATH",
         f"""        {CFG}
        if let Some(vote) = &startup_vote {{
            od7_local_startup::event("vote_send_submit", vote.clone());
        }}
        let response = self
            .client
            .post(format!(
                "{{}}://{{}}{{}}",
                self.scheme, peer.endpoint, DEFAULT_RAFT_APPEND_PATH""")
    edit("        let response = response.map_err(|error| {\n                CacheError::Backend(format!(\n                    \"failed to send raft",
         f"""        {CFG}
        if let Some(vote) = startup_vote {{
            od7_local_startup::event("vote_send_return",
                serde_json::json!({{"vote":vote,
                    "http_status":response.as_ref().ok().map(|http| http.status().as_u16()),
                    "connect_error":response.as_ref().err().is_some_and(reqwest::Error::is_connect),
                    "timeout":response.as_ref().err().is_some_and(reqwest::Error::is_timeout)}}));
        }}
        let response = response.map_err(|error| {{
                CacheError::Backend(format!(
                    "failed to send raft""")
    edit("        let outbound = self.raft.step_with_read_transport_delivery(\n",
         f"""        {CFG}
        let startup_vote = od7_local_startup::vote(&wire_message);
        {CFG}
        if let Some(vote) = &startup_vote {{
            od7_local_startup::event("vote_step_begin", vote.clone());
        }}
        let outbound = self.raft.step_with_read_transport_delivery(
""")
    edit("        let progress = self.raft.snapshot();\n        let voters = self.raft.voter_ids()?;\n",
         f"""        {CFG}
        {{
            if let Some(vote) = startup_vote {{
                od7_local_startup::event("vote_step_return", vote);
            }}
            od7_local_startup::state(&self.raft, "step_return");
        }}
        let progress = self.raft.snapshot();
        let voters = self.raft.voter_ids()?;
""")
    return text


def daemons(text):
    def edit(old, new):
        nonlocal text
        text = replace_once(text, old, new)

    edit("struct MemberClusterSpec {\n", f"""{CFG_TEST}
#[path = "support/od7_local_startup_harness.rs"]
mod od7_local_startup_harness;

struct MemberClusterSpec {{
    {CFG_TEST}
    startup: Option<od7_local_startup_harness::Startup>,
""")
    edit("        ChildGuard(\n            command\n                .env(\"HYDRACACHE_CLIENT_API_ENABLED\", \"false\")",
         f"""        {CFG_TEST}
        if let Some(startup) = &self.startup {{
            command.env("HC_OD7_LOCAL_STARTUP_CHILD_DIR", &startup.directory)
                .env("HC_OD7_LOCAL_STARTUP_CHILD_SLOT", index.to_string())
                .env("HC_OD7_LOCAL_STARTUP_CHILD_DELAY_MS", startup.delays[index].to_string())
                .env("HC_OD7_LOCAL_STARTUP_CHILD_OMIT_TICK",
                    if startup.omit_tick == Some(index) {{ "1" }} else {{ "0" }});
        }}
        ChildGuard(
            command
                .env("HYDRACACHE_CLIENT_API_ENABLED", "false")""")
    edit("        let spec = MemberClusterSpec {\n", f"""        {CFG_TEST}
        let startup = od7_local_startup_harness::enabled().then(|| {{
            assert_eq!(label, "od7-h4-ax42");
            assert!(has_fixed_owners && cfg!(feature = "od7-read-trace"));
            assert!(std::env::var_os("HC_OD7_REPEAT_OBSERVATION").is_some());
            od7_local_startup_harness::configure()
        }});
        let spec = MemberClusterSpec {{
            {CFG_TEST}
            startup,
""")
    edit("            repeat_start_daemons(|slot| spec.spawn(slot))\n", f"""            {CFG_TEST}
            if let Some(startup) = &spec.startup {{
                if let Some(absent) = startup.omit_member {{
                    let guard = [2,0,1].into_iter().filter(|slot| *slot != absent)
                        .map(|slot| {{
                            od7_local_startup_harness::spawn_record(startup, slot, "spawn_begin", None);
                            let child = spec.spawn(slot);
                            od7_local_startup_harness::spawn_record(startup, slot, "spawn_return", Some(child.0.id()));
                            child
                        }}).collect::<Vec<_>>();
                    tokio::time::sleep(Duration::from_secs(5)).await;
                    drop(guard);
                    panic!("local startup experiment omits a required member");
                }}
            }}
            repeat_start_daemons(|slot| {{
                {CFG_TEST}
                if let Some(startup) = &spec.startup {{
                    od7_local_startup_harness::spawn_record(startup, slot, "spawn_begin", None);
                }}
                let child = spec.spawn(slot);
                {CFG_TEST}
                if let Some(startup) = &spec.startup {{
                    od7_local_startup_harness::spawn_record(startup, slot, "spawn_return", Some(child.0.id()));
                }}
                child
            }})
""")
    return text


def fixture(text):
    old = "            admission.check(\"stable\", &fixture.cluster, &[]).await?\n"
    text = replace_once(text, old, """            let placement = admission.check("stable", &fixture.cluster, &[]).await?;
            if crate::od7_local_startup_harness::enabled() {
                if placement.leader.term != 1 {
                    return Err("local startup expected the first election term".into());
                }
                crate::od7_local_startup_harness::finish(
                    std::array::from_fn(|slot| fixture.cluster.daemons[slot].0.id()),
                    placement.leader.term,
                ).await?;
            }
            placement
""")
    old = "    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0));"
    text = replace_once(text, old, """    if crate::od7_local_startup_harness::only() {
        if fixed.is_none() || placement.is_none() || cfg.network.isolated() {
            return Err("startup-only requires local loopback and a fixed roster".into());
        }
        write_json(&output.join("startup-only.json"),
            &json!({"admitted":true,"planned_gets":0,"warmup_gets":0,
                    "preload_operations":0,"election_term":1}))?;
        return Ok(());
    }
""" + old)
    old = "    cfg.validate().expect(\"H4 AX42 preflight\");"
    return replace_once(text, old, old + """
    if crate::od7_local_startup_harness::enabled() {
        assert_eq!(cfg.kind, Kind::OwnerGet);
        assert!(!cfg.network.isolated(), "startup control is local loopback only");
    }
    assert!(!crate::od7_local_startup_harness::only() || crate::od7_local_startup_harness::enabled());""")


def install(source, *, after_buffer03=False):
    source = source.resolve(strict=True)
    if (source / ".git").exists() or (REPO is not None
            and source.is_relative_to(REPO) and not source.is_relative_to(REPO / "target")):
        raise ValueError("startup overlay requires an isolated extracted source copy")
    if (source / STAMP).exists():
        raise ValueError("startup overlay expects a fresh §161 diagnostic source copy")
    expected = dict(INPUTS)
    if after_buffer03:
        buffer_stamp = source / BUFFER_STAMP
        if buffer_stamp.resolve(strict=True) != buffer_stamp:
            raise ValueError("redirected buffer03 receipt")
        installed_buffer = buffer_stamp.read_bytes()
        buffer_digest = sha(installed_buffer)
        if buffer_digest not in (BUFFER_03, BUFFER_03_CRLF):
            raise ValueError("unrecognized buffer03 receipt")
        pinned = json.loads(installed_buffer)["overlay"]
        if len(pinned) != 8 or pinned[FIXTURE] != BUFFER_03_FIXTURE:
            raise ValueError("wrong buffer03 file set")
        for path, digest in pinned.items():
            target = source / path
            if target.resolve(strict=True) != target or sha(target.read_bytes()) != digest:
                raise ValueError(f"unrecognized buffer03 output: {path}")
        expected[FIXTURE] = BUFFER_03_FIXTURE
    elif (source / BUFFER_STAMP).exists():
        raise ValueError("plain startup mode forbids a buffer receipt")
    inputs, outputs = {}, {}
    for path, transform in ((GRID, grid), (DAEMONS, daemons), (FIXTURE, fixture)):
        target = source / path
        if target.resolve(strict=True) != target:
            raise ValueError(f"redirected startup source: {path}")
        original = target.read_bytes()
        inputs[path] = sha(original)
        if inputs[path] != expected[path]:
            raise ValueError(f"unrecognized §161 input hash: {path}")
        outputs[path] = transform(original.decode().replace("\r\n", "\n")).encode()
    for path, template in ((PREFIX+"src/od7_local_startup.rs", "server.rs"),
                           (PREFIX+"tests/support/od7_local_startup_harness.rs", "harness.rs")):
        target = source / path
        if target.exists() or target.parent.resolve(strict=True) != target.parent:
            raise ValueError(f"unexpected startup template destination: {path}")
        outputs[path] = (HERE / template).read_bytes()
    receipt = {"version":1,"qualification":False,"inputs":inputs,
               "outputs":{name:sha(content) for name,content in outputs.items()},
               "installer_sha256":sha(Path(__file__).read_bytes())}
    if after_buffer03:
        receipt["after_buffer_sha256"] = buffer_digest
    for path, content in outputs.items():
        with (source/path).open("wb" if path in inputs else "xb") as file:
            file.write(content)
    with (source / STAMP).open("x", encoding="utf-8") as file:
        json.dump(receipt, file, indent=2, sort_keys=True)
        file.write("\n")
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--after-buffer03", action="store_true",
                        help="verify the frozen buffer03 receipt and every installed output")
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    print(json.dumps(install(args.source, after_buffer03=args.after_buffer03), sort_keys=True))
