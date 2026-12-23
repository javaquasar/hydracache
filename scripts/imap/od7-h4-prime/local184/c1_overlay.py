"""Apply the native receipt hooks to the isolated §182 C1 diagnostic tree."""
from pathlib import Path
import shutil

HERE = Path(__file__).resolve().parent
TEST_ENTRY = Path("crates/hydracache-server/tests/hc2_daemon_process.rs")
SUPPORT = TEST_ENTRY.parent / "support"


def apply(tree, archive):
    archive.mkdir()
    written = {}

    def write(path, source):
        data = source.encode("utf-8")
        (tree / path).write_bytes(data)
        (archive / path.name).write_bytes(data)
        written[path] = tree / path

    def edits(path, pairs):
        value = (tree / path).read_text("utf-8")
        (archive / (path.name + ".before")).write_bytes(value.encode("utf-8"))
        for old, new in pairs:
            if value.count(old) != 1:
                raise ValueError(f"{path.name}: expected one anchor {old!r}, saw {value.count(old)}")
            value = value.replace(old, new)
        write(path, value)

    edits(TEST_ENTRY, [
        ('fn daemon_command(', '#[path = "support/c1_native.rs"]\nmod local_c1_184;\n\nfn daemon_command('),
        ("    clients: Vec<Hc2Client>,", "    clients: Vec<Hc2Client>,\n"
         "    connections: Vec<local_c1_184::Connection>,"),
        ("""        for (slot, adapter) in adapters.iter().enumerate() {
            if has_fixed_owners {
                clients.push(connect_w10i_generation(adapter, "w10i", 75001 + slot as u64).await);
            } else {
                clients.push(connect_w10i(adapter, "w10i").await);
            }
        }""", """        let mut connections = Vec::new();
        for (slot, adapter) in adapters.iter().enumerate() {
            if has_fixed_owners {
                let bound_endpoint = format!("https://{}", addresses[9 + slot]);
                let (client, observed) = connect_w10i_attested(
                    adapter, "w10i", 75001 + slot as u64, Some((slot, &bound_endpoint)),
                ).await;
                clients.push(client);
                connections.push(observed.expect("fixed owner connection receipt"));
            } else {
                clients.push(connect_w10i(adapter, "w10i").await);
            }
        }"""),
        ("            clients,\n            _unused_fixed_ports:", "            clients,\n"
         "            connections,\n            _unused_fixed_ports:"),
        ("""async fn connect_w10i_generation(
    adapter: &GrpcMtlsAdapter,
    tenant: &str,
    generation: u64,
) -> Hc2Client {
    let deadline""", """async fn connect_w10i_generation(
    adapter: &GrpcMtlsAdapter,
    tenant: &str,
    generation: u64,
) -> Hc2Client {
    connect_w10i_attested(adapter, tenant, generation, None).await.0
}

async fn connect_w10i_attested(
    adapter: &GrpcMtlsAdapter,
    tenant: &str,
    generation: u64,
    binding: Option<(usize, &str)>,
) -> (Hc2Client, Option<local_c1_184::Connection>) {
    let deadline"""),
        ("""        match Hc2Client::connect(adapter, config).await {
            Ok(client) => return client,""", """        let submitted_generation = config.connection_generation;
        match Hc2Client::connect(adapter, config).await {
            Ok(client) => {
                let observed = binding.map(|(slot, endpoint)| local_c1_184::Connection {
                    slot,
                    endpoint_sha256: sha256_hex(endpoint.as_bytes()),
                    connection_generation: submitted_generation,
                    protocol_generation: client.protocol_generation(),
                    cluster_sha256: sha256_hex(client.cluster_id().as_bytes()),
                });
                return (client, observed);
            }"""),
    ])

    edits(SUPPORT / "imap_od7_measurement.rs", [
        ("    pub stop_reason: &'a mut Option<&'static str>,",
         "    pub stop_reason: &'a mut Option<&'static str>,\n"
         "    pub first_id_stop: Option<&'a std::path::Path>,"),
        ("        let released = ns(start.elapsed());", """        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        if next == 0 && pair.as_mut().is_some_and(|pair| {
            if pair.first_id_stop.is_some_and(|path| crate::local_c1_184::first_id_stopped(path, pair.stop)) {
                *pair.stop_reason = Some("clean_c1_first_id_stop");
                return true;
            }
            false
        }) {
            break;
        }
        let released = ns(start.elapsed());"""),
    ])
    measurement_test = HERE / "test_c1_first_id.rs"
    path = SUPPORT / measurement_test.name
    shutil.copyfile(measurement_test, tree / path)
    shutil.copyfile(measurement_test, archive / path.name)
    written[path] = tree / path
    measurement = SUPPORT / "imap_od7_measurement.rs"
    write(measurement, (tree / measurement).read_text("utf-8") +
          '\n#[cfg(all(test, target_os = "linux", feature = "od7-read-trace"))]\n'
          '#[path = "test_c1_first_id.rs"]\nmod local_c1_first_id;\n')

    edits(SUPPORT / "imap_od7_planned.rs", [
        ("""    pub(super) async fn operation(&self, mut row: Attempt, start: Instant) -> Attempt {
        let slot""", """    pub(super) async fn operation(&self, row: Attempt, start: Instant) -> Attempt {
        self.operation_observed(row, start, None).await
    }

    pub(super) async fn operation_observed(
        &self, mut row: Attempt, start: Instant,
        observed: Option<&crate::local_c1_184::Observation>,
    ) -> Attempt {
        let slot"""),
        ("let result = self.invoke(slot, &mut row, start).await;",
         "let result = self.invoke(slot, &mut row, start, observed).await;"),
        ("    async fn invoke(&self, slot: &Slot, row: &mut Attempt, start: Instant) -> Result<(), Issue> {",
         """    async fn invoke(
        &self, slot: &Slot, row: &mut Attempt, start: Instant,
        observed: Option<&crate::local_c1_184::Observation>,
    ) -> Result<(), Issue> {"""),
        ("                let result = client.get(key, None).await;", """                if let Some(obs) = observed {
                    obs.before_call(slot.id, slot.partitions[0], slot.use_index, slot.endpoint,
                                    row.primary.start_ns.expect("SDK start timestamp"));
                }
                let result = client.get(key, None).await;"""),
        ("""                row.observed_value_sha256 = Some(crate::sha256_hex(&got.value));
                if got.value != value(0) {""", """                let digest = crate::sha256_hex(&got.value);
                let bytes_equal = got.value == value(0);
                if let Some(obs) = observed {
                    obs.after_value(slot.id, &digest, bytes_equal);
                }
                row.observed_value_sha256 = Some(digest);
                if !bytes_equal {"""),
    ])

    edits(SUPPORT / "imap_od7_ax42.rs", [
        ("    expected_value_sha256: String,",
         """    expected_value_sha256: String,
    native_c1: Option<(&'a Path, &'a Path, &'a [crate::local_c1_184::Connection])>,"""),
        ("        let before = resources(&self.processes, true);",
         """        let native = self.native_c1.map(|(scratch, evidence, connections)| {
            if sensors != Sensors::Off || get.is_none() || arm.generator != Generator::C1 {
                return Err("clean C1 native receipt needs an unmarked owner GET".into());
            }
            let obs = crate::local_c1_184::Observation::new(
                count, connections, &planned::payload(SEED, 4096, 0),
            )?;
            let resource = crate::local_c1_184::Resources::read(scratch, evidence);
            Ok::<_, String>((obs,resource,scratch,evidence))
        }).transpose()?;
        if let Some((obs, sample, scratch, evidence)) = &native {
            if !sample.reserve() {
                let error = "clean C1 native resource observation unavailable before phase";
                let end = crate::local_c1_184::Resources::read(scratch, evidence);
                let primary = obs.export(sample,&end,"native_sdk",count,0,false,Some(error));
                return Ok((json!({"passed":false,"c1_primary":primary,"transport":null}),
                           false,Some(error.into())));
            }
        }
        let before = resources(&self.processes, true);"""),
        ("                stop_reason: &mut stop_reason,",
         "                stop_reason: &mut stop_reason,\n                first_id_stop: self.clean_boundary_stop,"),
        ("                let get = get.clone();",
         "                let get = get.clone();\n"
         "                let observed = native.as_ref().map(|(obs,_,_,_)| obs.clone());"),
        ("                    if marked || sensors == Sensors::Server {",
         """                    if let Some(observed) = observed {
                        get.operation_observed(row, start, Some(&observed)).await
                    } else if marked || sensors == Sensors::Server {"""),
        ("        Ok((result, passed, diagnostic_issue))",
         """        let phase_primary = native.as_ref().map(|(obs, sample, scratch, evidence)| {
            let end = crate::local_c1_184::Resources::read(scratch, evidence);
            let good = passed && end.reserve() && end.follows(sample);
            let unavailable = if !end.reserve() || !end.follows(sample) {
                Some("clean C1 native resource observation unavailable after phase")
            } else { None };
            obs.export(sample,&end,"native_sdk",count,phase.attempts.len(),good,
                       stop_reason.or(unavailable).or((!passed).then_some("incomplete SDK phase")))
        });
        let passed = passed && phase_primary.as_ref().is_none_or(|value| value["complete"] == true);
        if let Some(primary) = phase_primary {
            result["passed"] = json!(passed);
            result["c1_primary"] = primary;
        }
        Ok((result, passed, diagnostic_issue))"""),
        ("""                admission.check(&format!("block-{index:03}-before-issue"), &fixture.cluster,
                    &[(&blocks[index * 2 + 1], plan)]).await?;""",
         """                let checked = admission.check(&format!("block-{index:03}-before-issue"),
                    &fixture.cluster,&[(&blocks[index * 2 + 1], plan)]).await;
                if let Err(error) = checked {
                    if cfg.payload_bytes.is_some() {
                        return crate::local_c1_184::save_gate_refusal(
                            output,index,label,plan_sha256.as_deref(),warmup.as_ref(),&error,
                        );
                    }
                    return Err(error);
                }"""),
        ("        expected_value_sha256,\n        diagnostic,",
         """        expected_value_sha256,
        native_c1: if cfg.payload_bytes.is_some() {
            Some((scratch,output,&fixture.as_ref().ok_or("missing C1 fixture")?.cluster.connections))
        } else { None },
        diagnostic,"""),
    ])
    native = SUPPORT / "c1_native.rs"
    write(native, (HERE / native.name).read_text("utf-8"))
    return written

