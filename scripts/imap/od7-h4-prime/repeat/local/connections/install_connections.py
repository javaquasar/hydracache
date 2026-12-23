"""Install the §165 connection comparison into a disposable rate01 source copy."""

import argparse
import hashlib
import json
from pathlib import Path
import tempfile

SUPPORT = Path("crates/hydracache-server/tests/support")
FIXTURE = "imap_od7_ax42.rs"
PLANNED = "imap_od7_planned.rs"
ACK = "imap_od7_ack_receipt.rs"
OWNERS = "imap_od7_fixed_owners.rs"
MEASUREMENT = "imap_od7_measurement.rs"
SOCKETS = "imap_od7_connection_evidence.rs"
INPUT_SHA256 = {
    FIXTURE: "e7681b1859dee2e248254efb5c5acf43beffffb79119cdcc1b4b19a409a617b0",
    PLANNED: "cf1f4e5dc876afed098341110ed4d9d6db4fb4ebc345155e07dccbddebaa393a",
    ACK: "8635166748f1d5222952196f5d856bce8674f78152a216c0ac7d77f638436ba7",
    OWNERS: "d17f80f86b997f8e0e7609c8672036490a5d6a8563c9a3e8200b65752c9b5e9e",
    MEASUREMENT: "70acfe4312197f9b82fd836361897ce87fb54a2a84f4a6b1240c6b20d3332100",
}
COUNT_VARIABLE = "HC_OD7_CONNECTIONS_PER_SLOT"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def edit(contents, changes):
    for old, new in changes:
        if contents.count(old) != 1:
            raise ValueError(f"source anchor must appear once: {old!r}")
        contents = contents.replace(old, new)
    return contents


PROFILE = """
    fn diagnostic_connections(rate: f64, local: bool, raw: Option<&std::ffi::OsStr>) -> Result<Option<usize>, String> {
        if raw.is_none() && !local {
            return Ok(None);
        }
        if !local || rate != RATE {
            return Err("connection diagnostic requires the full local unmarked E/Linux control at 100%".into());
        }
        match raw.and_then(std::ffi::OsStr::to_str) {
            Some("1") => Ok(Some(1)),
            Some("2") => Ok(Some(2)),
            _ => Err("HC_OD7_CONNECTIONS_PER_SLOT must be 1 or 2 for local connection diagnostics".into()),
        }
    }

    fn registered_connections(&self, rate: f64) -> Result<Option<usize>, String> {
        let raw = std::env::var_os("HC_OD7_CONNECTIONS_PER_SLOT");
        Self::diagnostic_connections(rate, self.local_diagnostic(), raw.as_deref())
    }

    fn fixed_connection_blocks(&self, rate: f64, connections: Option<usize>) -> Vec<fixed_owners::Block> {
        let mut blocks = self.fixed_blocks(rate);
        if let Some(connections) = connections {
            for block in &mut blocks {
                block.dispatch["connections_per_slot"] = json!(connections);
                block.dispatch["lane_policy"] = json!("per-slot-prefix-round-robin");
            }
        }
        blocks
    }
"""

TEST_PROFILE = """
#[test]
fn local_connection_count_registration_binds_both_windows() {
    use std::ffi::OsStr;
    let parse = |spec: &str| Config::diagnostic_connections(RATE, true, Some(OsStr::new(spec)));
    assert_eq!(parse("1"), Ok(Some(1)));
    assert_eq!(parse("2"), Ok(Some(2)));
    for bad in ["", " 2", "02", "0", "3", "2.0"] {
        assert!(parse(bad).is_err());
    }
    assert!(Config::diagnostic_connections(RATE, true, None).is_err());
    assert!(Config::diagnostic_connections(RATE / 2.0, true, Some(OsStr::new("2"))).is_err());
    assert!(Config::diagnostic_connections(RATE, false, Some(OsStr::new("2"))).is_err());
    let arm = json!({"generator":"linux","marked":false});
    let cfg: Config = serde_json::from_value(json!({
        "schema_version":2,"quickack_variant":Variant::E,"kind":"owner_get","stage":"aa",
        "arm_a":arm,"arm_b":arm,"order":"ABBABAAB","observation_sensors":"off",
        "operations_per_block":FULL_COUNT,"warmup_operations":SHORT_COUNT,
        "evidence_dir":"/evidence","private_root":"/private","network":{"kind":"local_loopback"}
    })).unwrap();
    let baseline = cfg.fixed_blocks(RATE);
    for connections in [1, 2] {
        let registered = cfg.fixed_connection_blocks(RATE, Some(connections));
        assert_eq!(baseline.len(), 16);
        assert_eq!(baseline.len(), registered.len());
        for (old, new) in baseline.iter().zip(&registered) {
            let mut expected = json!(old);
            expected["dispatch"]["connections_per_slot"] = json!(connections);
            expected["dispatch"]["lane_policy"] = json!("per-slot-prefix-round-robin");
            assert_eq!(json!(new), expected);
        }
    }
}
"""

RUN_LANES = """
pub(super) fn connection_lanes(endpoints: impl IntoIterator<Item = usize>, connections: usize) -> Vec<usize> {
    assert!((1..=2).contains(&connections));
    let mut ordinals = [0; 3];
    endpoints.into_iter().map(|slot| {
        let ordinal = &mut ordinals[slot];
        let lane = *ordinal % connections;
        *ordinal += 1;
        lane
    }).collect()
}

#[test]
fn local_connection_lanes_follow_independent_slot_ordinals() {
    let endpoints = [0, 0, 2, 1, 0, 2, 1, 1, 2];
    let expected = [0, 1, 0, 0, 0, 1, 1, 0, 0];
    assert_eq!(connection_lanes(endpoints, 2), expected);
    assert_eq!(connection_lanes(endpoints, 1), [0; 9]);
    assert_eq!(connection_lanes(endpoints[..6].iter().copied(), 2), expected[..6]);
}
"""

REFERENCE_COUNT = """
fn connection_count(blocks: &[Block]) -> Option<usize> {
    blocks.first()?.dispatch["connections_per_slot"]
        .as_u64()
        .map(|count| count as usize)
}
"""
SOCKET_SOURCE = r'''
//! Boundary-only proof of distinct, established client TCP sockets for local GET diagnostics.
use std::collections::BTreeSet;
use std::fs;
use std::io;

use serde::Serialize;

#[derive(Clone, Debug, Eq, PartialEq, Serialize)]
pub(super) struct Lane {
    pub(super) slot: usize,
    pub(super) lane: usize,
    pub(super) connection_generation: u64,
    pub(super) socket_inode: u64,
}

pub(super) const fn generation(slot: usize, lane: usize) -> u64 {
    75001 + (slot + 3 * lane) as u64
}

pub(super) struct Sessions {
    pub(super) ports: [u16; 3],
    pub(super) lanes: Vec<Lane>,
}

type Inodes = [BTreeSet<u64>; 3];

fn held_socket_inodes() -> io::Result<BTreeSet<u64>> {
    let mut held = BTreeSet::new();
    for entry in fs::read_dir("/proc/self/fd")? {
        let target = match fs::read_link(entry?.path()) {
            Ok(target) => target,
            Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
            Err(error) => return Err(error),
        };
        if let Some(inode) = target
            .to_str()
            .and_then(|path| path.strip_prefix("socket:["))
            .and_then(|path| path.strip_suffix(']'))
            .and_then(|inode| inode.parse().ok())
        {
            held.insert(inode);
        }
    }
    Ok(held)
}

fn established(rows: &str, held: &BTreeSet<u64>, ports: &[u16; 3]) -> Inodes {
    let mut result = Inodes::default();
    for line in rows.lines().skip(1) {
        let fields: Vec<_> = line.split_whitespace().take(10).collect();
        if fields.len() != 10 || fields[3] != "01" {
            continue;
        }
        let Some((address, port)) = fields[2].split_once(':') else {
            continue;
        };
        if address != "0100007F" {
            continue;
        }
        let (Ok(port), Ok(inode)) = (u16::from_str_radix(port, 16), fields[9].parse()) else {
            continue;
        };
        if let Some(slot) = ports.iter().position(|&expected| expected == port) {
            if held.contains(&inode) {
                result[slot].insert(inode);
            }
        }
    }
    result
}

pub(super) fn sockets(ports: &[u16; 3]) -> Result<Inodes, String> {
    let read = || -> io::Result<Inodes> {
        let held = held_socket_inodes()?;
        let rows = fs::read_to_string("/proc/self/net/tcp")?;
        Ok(established(&rows, &held, ports))
    };
    read().map_err(|error| format!("cannot read client TCP socket identities: {:?}", error.kind()))
}

impl Sessions {
    pub(super) fn first_lane(ports: [u16; 3]) -> Result<Self, String> {
        let sockets = sockets(&ports)?;
        if sockets.iter().any(|inodes| inodes.len() != 1) {
            return Err("expected exactly one established client socket for each owner before opening extra lanes".into());
        }
        let lanes = sockets.iter().enumerate().map(|(slot, inodes)| Lane {
            slot,
            lane: 0,
            connection_generation: generation(slot, 0),
            socket_inode: *inodes.first().unwrap(),
        }).collect();
        let sessions = Self { ports, lanes };
        sessions.verify()?;
        Ok(sessions)
    }

    fn expected(&self) -> Inodes {
        let mut expected = Inodes::default();
        for row in &self.lanes {
            expected[row.slot].insert(row.socket_inode);
        }
        expected
    }

    pub(super) fn extra_lane(&mut self, slot: usize) -> Result<(), String> {
        let mut expected = self.expected();
        let actual = sockets(&self.ports)?;
        let mut additional = actual[slot].difference(&expected[slot]);
        let inode = *additional.next().ok_or("extra HC/2 lane did not open a new client socket")?;
        if additional.next().is_some() || !expected[slot].insert(inode) || actual != expected {
            return Err("extra HC/2 lane changed the established socket inventory unexpectedly".into());
        }
        self.lanes.push(Lane {
            slot,
            lane: 1,
            connection_generation: generation(slot, 1),
            socket_inode: inode,
        });
        self.verify()
    }

    pub(super) fn verify(&self) -> Result<(), String> {
        let unique: BTreeSet<_> = self.lanes.iter().map(|r| r.socket_inode).collect();
        if unique.len() == self.lanes.len() && sockets(&self.ports)? == self.expected() {
            Ok(())
        } else {
            Err("established client socket inventory differs from the admitted HC/2 lanes".into())
        }
    }

    pub(super) fn sample(&self) -> Result<Vec<Lane>, String> {
        self.verify()?;
        Ok(self.lanes.clone())
    }
}

#[cfg(target_os = "linux")]
#[test]
fn local_connection_proc_tcp_rows_distinguish_inode_and_state() {
    use std::net::{TcpListener, TcpStream};
    let listener = TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, 0)).unwrap();
    let remote = listener.local_addr().unwrap();
    let ports = [remote.port(), 0, 0];
    let a = TcpStream::connect(remote).unwrap();
    let (_server_a, _) = listener.accept().unwrap();
    let first = sockets(&ports).unwrap();
    assert_eq!(first[0].len(), 1);
    let b = TcpStream::connect(remote).unwrap();
    let (_server_b, _) = listener.accept().unwrap();
    let second = sockets(&ports).unwrap();
    assert_eq!(second[0].len(), 2);
    assert!(first[0].is_subset(&second[0]));
    let expected = second[0].clone();
    let mock = format!("HEADER\n 2: 0100007F:FFFF 0100007F:{:04X} 08 0 0 0 0 0 {}",
                       remote.port(), expected.first().unwrap());
    assert!(established(&mock, &expected, &ports)[0].is_empty());
    drop(a);
    assert_eq!(sockets(&ports).unwrap()[0].len(), 1);
    drop(b);
    assert!(sockets(&ports).unwrap()[0].is_empty());
}
'''
ACK_LANES = """
fn add_triggers(a: Trigger, b: Trigger) -> Trigger {
    Trigger {
        attempts: a.attempts + b.attempts,
        successes: a.successes + b.successes,
        failures: a.failures + b.failures,
        unbound: a.unbound + b.unbound,
        skipped: a.skipped + b.skipped,
    }
}

fn add_metrics(a: Metrics, b: Metrics) -> Metrics {
    Metrics {
        value: add_triggers(a.value, b.value),
        window_update: add_triggers(a.window_update, b.window_update),
    }
}

impl Window<'_> {
    pub(super) fn finish_connections(
        self,
        path: &Path,
        window: &str,
        plan: &schedule::CellPlan<'_>,
        phase: &super::measurement::Phase,
    ) -> Result<(), String> {
        let lanes = self.adapters.len() / 3;
        let count = phase.planned;
        if !matches!(self.adapters.len(), 3 | 6)
            || count == 0
            || count > plan.slots.len()
            || self.stamp.quickack_variant != Variant::E
        {
            return Err("invalid connection profile for lane receipts".into());
        }
        let planned = &plan.slots[..count];
        if planned.iter().any(|r| r.endpoint >= 3 || r.endpoint != r.owner || r.operation != schedule::Operation::Get) {
            return Err("invalid owner GET lane plan".into());
        }
        let routing = super::planned::connection_lanes(planned.iter().map(|r| r.endpoint), lanes);
        let mut expected = [0u64; 6];
        let mut observed = [0u64; 6];
        for (r, &lane) in planned.iter().zip(&routing) {
            expected[r.endpoint + 3 * lane] += 1;
        }
        let mut per_lane_ok = expected[..self.adapters.len()].iter().all(|&n| n > 0);
        for r in &phase.attempts {
            let id = r.id as usize;
            let Some(p) = planned.get(id) else {
                per_lane_ok = false;
                continue;
            };
            let lane = routing[id];
            if r.primary.start_ns.is_some() {
                per_lane_ok &= r.endpoint_slot == Some(p.endpoint) && r.connection_lane == Some(lane);
            } else {
                per_lane_ok &= r.connection_lane.is_none();
            }
            if r.sample().is_some() && r.observed_value_sha256.is_some() {
                observed[p.endpoint + 3 * lane] += 1;
            }
        }
        let mut before_slot = [Metrics::default(); 3];
        let mut after_slot = [Metrics::default(); 3];
        let mut planned_slot = [0; 3];
        let mut lane_rows = Vec::new();
        for (index, (before, adapter)) in self.before.into_iter().zip(self.adapters).enumerate() {
            let slot = index % 3;
            let lane = index / 3;
            let after = adapter.quickack_metrics();
            let valid = Variant::from_policy(adapter.quickack_policy()) == Variant::E
                && observed[index] <= expected[index]
                && valid_counts(Variant::E, before, after, observed[index]);
            per_lane_ok &= valid;
            before_slot[slot] = add_metrics(before_slot[slot], before);
            after_slot[slot] = add_metrics(after_slot[slot], after);
            planned_slot[slot] += expected[index];
            lane_rows.push(json!({"slot":slot,"lane":lane,
                "connection_generation":75001 + index as u64,
                "expected_values":expected[index],"observed_values":observed[index],
                "before":snapshot(before),"after":snapshot(after),"passed":valid}));
        }
        let mut passed = per_lane_ok;
        let rows: Vec<_> = (0..3).map(|slot| {
            let (before, after, n) = (before_slot[slot], after_slot[slot], planned_slot[slot]);
            let valid = valid_counts(Variant::E, before, after, n);
            passed &= valid;
            json!({"slot":slot,"variant":Variant::E,"expected_values":n,
                   "before":snapshot(before),"after":snapshot(after),"passed":valid})
        }).collect();
        fixed_owners::save(path, &self.stamp.attach(json!({"window":window,
            "planned":count,"connections_per_slot":lanes,"passed":passed,"lane_census_passed":per_lane_ok,
            "slots":rows,"lanes":lane_rows})))?;
        if !per_lane_ok {
            Err("HC/2 lane routes or QUICKACK deltas differ from the observed successful GETs".into())
        } else if !passed {
            Err("QUICKACK did not reconcile with fixed owner GETs and variant".into())
        } else {
            Ok(())
        }
    }
}
"""

CLIENTS = """
        let mut clients = clients;
        let ports = std::array::from_fn(|slot| cluster.spec.addresses[9 + slot].port());
        let mut sessions = socket_evidence::Sessions::first_lane(ports)?;
        // These clones share each primary adapter's counters. The extra adapters
        // are created independently and have their own transport and counters.
        let mut adapters = cluster.adapters.clone();
        if connections == 2 {
            use hydracache_client_hc2::{Capability, ClientConfig, GrpcMtlsAdapter, GrpcMtlsConfig, Hc2Client};
            for slot in 0..3 {
                let address = cluster.spec.addresses[9 + slot];
                let policy = variant.ok_or("independent lanes require registered QUICKACK E")?.policy();
                let config = GrpcMtlsConfig::new(
                    format!("https://{address}"), "localhost", pki.ca.as_bytes(),
                    pki.client_cert.as_bytes(), pki.client_key.as_bytes(),
                ).map_err(|_| "invalid second-lane TLS config")?;
                let adapter = GrpcMtlsAdapter::new(config).with_quickack_policy(policy);
                let mut config = ClientConfig::new("w10i-sdk", "w10i");
                config.connection_generation = socket_evidence::generation(slot, 1);
                config.capabilities = vec![Capability::Data, Capability::Batch, Capability::Subscriptions];
                let client = Hc2Client::connect(&adapter, config).await
                    .map_err(|_| "independent second HC/2 lane did not connect")?;
                sessions.extra_lane(slot)?;
                adapters.push(adapter);
                clients.push(client);
            }
        }
"""

PHASE_BEFORE = """
        let name = if measured { "measurement" } else { "warmup" };
        let sockets_before = fixed_probe.as_ref().map(|probe| probe.sessions.sample());
        if let (Some(probe), Some(Err(issue))) = (fixed_probe.as_ref(), sockets_before.as_ref()) {
            write_json(
                &probe.path.with_file_name(format!("connections-block-{index:03}-{name}.json")),
                &probe.stamp.attach(json!({"block_index":index,"phase":name,
                    "connections_per_slot":probe.adapters.len()/3,"before":null,"after":null,
                    "passed":false,"issue":issue})),
            )?;
            return Err(format!("HC/2 lane inventory before {name}: {issue}"));
        }
"""

PHASE_AFTER = """
        let session_issue = if let Some((probe, before)) = fixed_probe.as_ref().zip(sockets_before) {
            let after = probe.sessions.sample();
            let issue = after.as_ref().err();
            let path = probe.path.with_file_name(format!("connections-block-{index:03}-{name}.json"));
            write_json(&path, &probe.stamp.attach(json!({"block_index":index,"phase":name,
                "connections_per_slot":probe.adapters.len()/3,"before":before.ok(),
                "after":after.as_ref().ok(),"passed":after.is_ok(),"issue":issue})))
                .err().or_else(|| issue.cloned())
        } else {
            None
        };
"""

BASELINE = """
    if let Some((fixture, stamp)) = fixture.as_ref().zip(stamp.as_ref()) {
        let baseline = fixture.sessions.sample();
        write_json(&output.join("connections.json"), &stamp.attach(json!({
            "connections_per_slot":connections,"lanes":baseline.as_ref().ok(),
            "passed":baseline.is_ok(),"issue":baseline.as_ref().err()
        })))?;
        baseline?;
    }
"""

FINAL = """
    let session_final = if let Some((fixture, stamp)) = fixture.as_ref().zip(stamp.as_ref()) {
        let sample = fixture.sessions.sample();
        write_json(&output.join("connections-final.json"), &stamp.attach(json!({
            "connections_per_slot":connections,"lanes":sample.as_ref().ok(),
            "passed":sample.is_ok(),"issue":sample.as_ref().err()
        }))).and_then(|_| sample.map(|_| ()))
    } else {
        Ok(())
    };
"""


def fixture(contents):
    return edit(contents, [
        ('mod setup;', 'mod setup;\n#[path = "imap_od7_connection_evidence.rs"]\nmod socket_evidence;'),
        ("    fn fixed_blocks(&self, rate: f64)", PROFILE + "\n    fn fixed_blocks(&self, rate: f64)"),
        ("    Ok(cfg.fixed_blocks(rate))",
         "    Ok(cfg.fixed_connection_blocks(rate, cfg.registered_connections(rate)?))"),
        ("\nstruct StopGuard {", TEST_PROFILE + "\nstruct StopGuard {"),
        ("    clients: Vec<hydracache_client_hc2::Hc2Client>,",
         "    clients: Vec<hydracache_client_hc2::Hc2Client>,\n"
         "    adapters: Vec<hydracache_client_hc2::GrpcMtlsAdapter>,\n    sessions: socket_evidence::Sessions,"),
        ("        variant: Option<Variant>,\n    ) -> Result<Self, String> {",
         "        variant: Option<Variant>,\n        connections: usize,\n    ) -> Result<Self, String> {"),
        ("        Ok(Self {\n            cluster,\n            http,\n            cluster_http,\n            clients,",
         CLIENTS + "        Ok(Self {\n            cluster,\n            http,\n            cluster_http,\n"
         "            clients,\n            adapters,\n            sessions,"),
        ("    adapters: &'a [hydracache_client_hc2::GrpcMtlsAdapter],\n    stamp: Stamp,",
         "    adapters: &'a [hydracache_client_hc2::GrpcMtlsAdapter],\n"
         "    sessions: &'a socket_evidence::Sessions,\n    stamp: Stamp,"),
        ("        let ack = fixed_probe", PHASE_BEFORE + "        let ack = fixed_probe"),
        ("        let name = if measured { \"measurement\" } else { \"warmup\" };\n        let prepared",
         "        let prepared"),
        ("        let timer = timer.map(AbsolutePacer::finish);\n        let cpu_issue",
         "        let timer = timer.map(AbsolutePacer::finish);\n" + PHASE_AFTER + "        let cpu_issue"),
        ('                .finish(\n                    &probe.path.with_file_name(format!("quickack-{block}.json")),',
         '                .finish_connections(\n                    &probe.path.with_file_name(format!("quickack-{block}.json")),'),
        ('                    plan.expect("fixed owner GET plan"),\n                    count,\n                )',
         '                    plan.expect("fixed owner GET plan"),\n                    &phase,\n                )'),
        (".or(ack_issue);", ".or(ack_issue)\n        .or(session_issue.clone());"),
        ("&& identities_good && cpu_issue.is_none();",
         "&& identities_good && cpu_issue.is_none() && session_issue.is_none();"),
        ("    cfg: &Config,\n    rate: f64,", "    cfg: &Config,\n    rate: f64,\n    connections: usize,"),
        ("    let blocks = cfg.fixed_blocks(rate);", "    let blocks = cfg.fixed_connection_blocks(rate, Some(connections));"),
        ("                fixed.as_ref().map(fixed_owners::Admission::variant),",
         "                fixed.as_ref().map(fixed_owners::Admission::variant),\n                connections,"),
        ("    let (placement, grid_admission) = if let Some(fixture) = &fixture {",
         BASELINE + "    let (placement, grid_admission) = if let Some(fixture) = &fixture {"),
        ('"local_experiment":164, "rate_percent":rate_percent(rate)',
         '"local_experiment":165, "rate_percent":rate_percent(rate), "connections_per_slot":connections'),
        ("planned::preload(&plan, &fixture.clients)", "planned::preload(&plan, &fixture.clients[..3])"),
        ("planned::Run::new(plan,&fixture.clients)",
         "planned::Run::with_connection_lanes(plan, &fixture.clients, Some(connections))"),
        ('                adapters: fixture.as_ref().expect("fixed owner GET fixture").cluster.adapters.as_slice(),',
         '                adapters: &fixture.as_ref().expect("fixed owner GET fixture").adapters,\n'
         '                sessions: &fixture.as_ref().expect("fixed owner GET fixture").sessions,'),
        ("    let cleanup = netem.map(|netem| netem.finish(output)).unwrap_or(Ok(()));",
         FINAL + "    let cleanup = netem.map(|netem| netem.finish(output)).unwrap_or(Ok(()));"),
        ("stages.and(after_placement).and(fixed_final).and(cleanup).and(buffer_status)",
         "stages.and(after_placement).and(fixed_final).and(session_final).and(cleanup).and(buffer_status)"),
        ('    let rate = cfg.registered_rate().expect("registered local rate profile");',
         '    let rate = cfg.registered_rate().expect("registered local rate profile");\n'
         '    let connections = cfg.registered_connections(rate).expect("registered local connection profile")\n'
         '        .expect("local HC/2 lane count");'),
        ("        &cfg,\n        rate,\n        scratch.path(),", "        &cfg,\n        rate,\n        connections,\n        scratch.path(),"),
        ('        "rate_percent":rate_percent(rate)\n    });',
         '        "rate_percent":rate_percent(rate),"connections_per_slot":connections\n    });'),
    ])


def planned(contents):
    return edit(contents, [
        ("impl Run {\n    pub(super) fn new", RUN_LANES + "\nimpl Run {\n    pub(super) fn new"),
        ("    pub(super) fn new(plan: &CellPlan<'_>, clients: &[Hc2Client]) -> Arc<Self> {\n        Arc::new(Self {",
         "    pub(super) fn new(plan: &CellPlan<'_>, clients: &[Hc2Client]) -> Arc<Self> {\n"
         "        Self::with_connection_lanes(plan, clients, None)\n    }\n\n"
         "    pub(super) fn with_connection_lanes(\n        plan: &CellPlan<'_>, clients: &[Hc2Client], count: Option<usize>,\n"
         "    ) -> Arc<Self> {\n        let lanes = count.map(|count| {\n"
         "            assert_eq!(clients.len(), 3 * count);\n"
         "            connection_lanes(plan.slots.iter().map(|r| r.endpoint), count)\n        });\n"
         "        Arc::new(Self {\n            lanes,"),
        ("pub(super) struct Run {\n    clients:", "pub(super) struct Run {\n    lanes: Option<Vec<usize>>,\n    clients:"),
        ("        let client = &self.clients[slot.endpoint];\n        row.endpoint_slot = Some(slot.endpoint);",
         "        let lane = self.lanes.as_ref().map(|lanes| lanes[slot.id]);\n"
         "        let client = &self.clients[slot.endpoint + 3 * lane.unwrap_or(0)];\n"
         "        row.endpoint_slot = Some(slot.endpoint);\n        row.connection_lane = lane;"),
    ])


def measurement(contents):
    return edit(contents, [
        ("    pub(super) endpoint_slot: Option<usize>,", "    pub(super) endpoint_slot: Option<usize>,\n"
         '    #[serde(skip_serializing_if = "Option::is_none")]\n    pub(super) connection_lane: Option<usize>,'),
        ("            endpoint_slot: None,", "            endpoint_slot: None,\n            connection_lane: None,"),
    ])


def owners(contents):
    return edit(contents, [
        ("struct Reference {\n    schema_version: u32,",
         'struct Reference {\n    schema_version: u32,\n'
         '    #[serde(skip_serializing_if = "Option::is_none")]\n    connections_per_slot: Option<usize>,'),
        ("\nfn require_variant(reference:", REFERENCE_COUNT + "\nfn require_variant(reference:"),
        ("        &Reference {\n            schema_version: 2,", "        &Reference {\n            schema_version: 2,\n"
         "            connections_per_slot: connection_count(&blocks),"),
        ("            || reference.blocks != json!(blocks)", "            || reference.blocks != json!(blocks)\n"
         "            || reference.connections_per_slot != connection_count(blocks)"),
    ])


def ack(contents):
    return edit(contents, [("#[cfg(test)]\nmod tests {", ACK_LANES + "\n#[cfg(test)]\nmod tests {")])


def install(source, receipt=None):
    if source.is_symlink() or source.name != "src" or not source.is_absolute():
        raise ValueError("use an absolute disposable src directory")
    source = source.resolve(strict=True)
    support = source / SUPPORT
    if (source / ".git").exists() or support.resolve(strict=True) != support:
        raise ValueError("expected an ordinary fixture in a disposable source copy")
    if receipt is not None and (receipt.exists() or receipt.is_symlink()):
        raise FileExistsError(receipt)
    inputs = {}
    for name, sha256 in INPUT_SHA256.items():
        path = support / name
        if not path.is_file() or path.is_symlink() or path.resolve(strict=True) != path:
            raise ValueError(f"{name} must be an ordinary fixture file")
        data = path.read_bytes()
        if digest(data) != sha256:
            raise ValueError(f"{name} input differs from verified rate01")
        inputs[name] = data
    new_file = support / SOCKETS
    if new_file.is_symlink() or new_file.exists():
        raise FileExistsError(new_file)

    transforms = {FIXTURE: fixture, PLANNED: planned, ACK: ack, OWNERS: owners, MEASUREMENT: measurement}
    outputs = {key: transforms[key](value.decode("utf8")).encode("utf8") for key, value in inputs.items()}
    outputs[SOCKETS] = SOCKET_SOURCE.lstrip("\n").encode("utf8")
    note = {
        "connections_variable": COUNT_VARIABLE,
        "connections_per_slot": [1, 2],
        "rate_percent": 100,
        "stable_term_before_preload": 1,
        "files": {
            (SUPPORT / name).as_posix(): {
                "input_sha256": INPUT_SHA256.get(name),
                "output_sha256": digest(content),
            }
            for name, content in outputs.items()
        },
    }
    # Prepare and validate the entire overlay before replacing any input.
    with tempfile.TemporaryDirectory(dir=support) as temp:
        prepared = Path(temp)
        for name, content in outputs.items():
            replacement = prepared / name
            replacement.write_bytes(content)
            replacement.chmod((support / name).stat().st_mode & 0o777 if name in inputs else 0o644)
        for name in outputs:
            (prepared / name).replace(support / name)

    if receipt is not None:
        with receipt.open("x", encoding="utf8", newline="\n") as file:
            file.write(json.dumps(note, indent=2, sort_keys=True) + "\n")
    return note


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("--receipt", type=Path)
    args = cli.parse_args()
    print(json.dumps(install(args.source, args.receipt), sort_keys=True))
