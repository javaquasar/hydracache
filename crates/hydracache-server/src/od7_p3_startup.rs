//! Startup gate for the disposable, loopback V3 daemon cohort.
use crate::config::ServerConfigError;

const MODE: &str = "HC_OD7_P3_MODE";

pub(crate) fn reject_unavailable_feature() -> Result<(), ServerConfigError> {
    require_feature(std::env::var_os(MODE).is_some())
}

fn require_feature(requested: bool) -> Result<(), ServerConfigError> {
    if requested && !cfg!(all(feature = "od7-p3", target_os = "linux")) {
        return Err(refuse("requires the od7-p3 server feature on Linux"));
    }
    Ok(())
}

#[cfg(all(test, not(all(feature = "od7-p3", target_os = "linux"))))]
#[test]
fn explicit_p3_startup_fails_without_supported_feature() {
    assert!(require_feature(false).is_ok());
    assert!(require_feature(true)
        .unwrap_err()
        .to_string()
        .contains("od7-p3 server feature on Linux"));
}

fn refuse(detail: &str) -> ServerConfigError {
    ServerConfigError::GridHostStart(format!("OD7 P3 startup refused: {detail}"))
}

#[cfg(all(feature = "od7-p3", target_os = "linux"))]
mod linux {
    use super::{refuse, ServerConfigError, MODE};
    use crate::{Hc2ClientPlaneService, ServerConfig, ServerRole};
    use std::env;
    use std::ffi::OsString;
    use std::fs::{self, File};
    use std::io::{ErrorKind, Read};
    use std::os::unix::fs::MetadataExt;
    use std::path::{Path, PathBuf};
    use std::sync::Arc;

    pub(crate) struct Scope {
        paired: bool,
        slot: u8,
        id: String,
        registration_sha256: String,
    }

    #[derive(serde::Deserialize)]
    struct Comparison {
        schema_version: u32,
        run_id: String,
        mode: String,
        position: u8,
        samples: usize,
        registration_sha256: String,
        release_eligible: bool,
    }

    impl Scope {
        pub(crate) fn from_env(config: &ServerConfig) -> Result<Option<Self>, ServerConfigError> {
            Self::select(config, |key| env::var_os(key))
        }

        fn select(
            config: &ServerConfig,
            get: impl Fn(&str) -> Option<OsString>,
        ) -> Result<Option<Self>, ServerConfigError> {
            let Some(mode) = get(MODE) else {
                return Ok(None);
            };
            let paired = match mode.to_str() {
                Some("sequential") => false,
                Some("p3") => true,
                _ => return Err(refuse("HC_OD7_P3_MODE must be sequential or p3")),
            };
            if config.role != ServerRole::Member
                || config.distributed_hc2.is_none()
                || !config.hc2_client_plane.enabled
                || !config.hc2_client_plane.listen_addr.ip().is_loopback()
                || !config.admin_api.enabled
                || !config.admin_api.listen_addr.ip().is_loopback()
                || !config.cluster_addr.ip().is_loopback()
                || config.client_api.enabled
                || config.redis_api.enabled
            {
                return Err(refuse(
                    "requires a loopback distributed HC/2 member with metrics",
                ));
            }
            let token = |key| get(key).and_then(|value| value.into_string().ok());
            let slot = match token("OD7_R9_SLOT").as_deref() {
                Some("0") => 0,
                Some("1") => 1,
                Some("2") => 2,
                _ => return Err(refuse("requires a standalone R9 slot")),
            };
            let id = token("HC_OD7_S2_ID")
                .filter(|id| lower_hex(id, 32))
                .ok_or_else(|| refuse("requires an S2 run ID"))?;
            if token("HC_OD7_S2_SLOT") != Some(slot.to_string()) {
                return Err(refuse("S2 and R9 slots must match"));
            }
            if token("HC_OD7_S2_PARENT")
                .and_then(|parent| parent.parse::<u32>().ok())
                .is_none_or(|pid| pid == 0)
            {
                return Err(refuse("requires the S2 parent"));
            }
            let env_path = |key: &str| {
                get(key)
                    .map(PathBuf::from)
                    .ok_or_else(|| refuse(&format!("requires {key}")))
            };
            let root = env_path("OD7_R9_DIR")?;
            let private = root.join("private");
            let cluster = private.join("cluster");
            let uid = fs::metadata("/proc/self")
                .map_err(|_| refuse("cannot identify daemon UID"))?
                .uid();
            private_directory(&root, uid, 0o077)?;
            private_directory(&private, uid, 0o077)?;
            // This child can inherit the controller's umask. Its parent is private.
            private_directory(&cluster, uid, 0o022)?;
            if env_path("HC_OD7_S2_DIR")? != private.join("s2")
                || env_path("HYDRACACHE_OD7_RTT_REGISTRATION")?
                    != private.join("r9-registration.json")
            {
                return Err(refuse(
                    "requires matching S2 and R9 paths in the V3 run directory",
                ));
            }
            let storage = config
                .storage_dir
                .as_deref()
                .ok_or_else(|| refuse("requires a member volume"))?;
            if storage.parent() != Some(cluster.as_path())
                || storage.file_name().and_then(|name| name.to_str()) != config.node_id.as_deref()
                || !matches!(fs::symlink_metadata(storage), Err(e) if e.kind() == ErrorKind::NotFound)
            {
                return Err(refuse(
                    "requires a fresh V3 member volume named for the node",
                ));
            }
            let comparison = read_comparison(&root.join("comparison.json"), uid)?;
            let expected_mode = match (
                comparison.schema_version,
                comparison.samples,
                comparison.position,
            ) {
                (2, 50_000, 1) => "sequential",
                (2, 50_000, 2) => "p3",
                (1, 10_000, 1 | 2 | 5 | 6 | 9 | 10 | 13 | 14 | 17 | 20) => "sequential",
                (1, 10_000, 3 | 4 | 7 | 8 | 11 | 12 | 15 | 16 | 18 | 19) => "p3",
                _ => {
                    return Err(refuse(
                        "comparison.json has an unexpected V3 scout or series profile",
                    ))
                }
            };
            if comparison.run_id != id
                || mode.to_str() != Some(comparison.mode.as_str())
                || comparison.mode != expected_mode
                || comparison.release_eligible
                || !lower_hex(&comparison.registration_sha256, 64)
            {
                return Err(refuse(
                    "comparison.json differs from the V3 startup mode or cohort",
                ));
            }
            Ok(Some(Self {
                paired,
                slot,
                id,
                registration_sha256: comparison.registration_sha256,
            }))
        }

        pub(crate) fn attach(
            self,
            config: &ServerConfig,
            service: Option<Hc2ClientPlaneService>,
        ) -> Result<Hc2ClientPlaneService, ServerConfigError> {
            // The grid has already completed the S2 startup barrier and validated the
            // R9 registration, including the executable and the registered TLS identity.
            let endpoint = crate::od7_rtt::grid_endpoint(config.cluster_addr)
                .ok_or_else(|| refuse("requires the validated R9 endpoint"))?;
            if endpoint.slot() != self.slot
                || endpoint.registration().id != self.id
                || endpoint.registration_sha256() != self.registration_sha256
                || endpoint
                    .registration()
                    .members
                    .iter()
                    .any(|member| !member.address.ip().is_loopback())
            {
                return Err(refuse("S2 and registered R9 cohorts must match"));
            }
            let mut service =
                service.ok_or_else(|| refuse("requires the networked member service"))?;
            service.p3 = Some(Arc::new(crate::hc2::p3::Window::new(self.paired)));
            Ok(service)
        }
    }

    fn lower_hex(value: &str, len: usize) -> bool {
        value.len() == len
            && value
                .bytes()
                .all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f'))
    }

    fn read_comparison(path: &Path, uid: u32) -> Result<Comparison, ServerConfigError> {
        const LIMIT: u64 = 4096;
        let invalid = |_| refuse("cannot read V3 comparison.json");
        let metadata = fs::symlink_metadata(path).map_err(invalid)?;
        if !metadata.is_file() || metadata.uid() != uid || metadata.mode() & 0o022 != 0 {
            return Err(refuse("requires an owned regular comparison.json"));
        }
        let file = File::open(path).map_err(invalid)?;
        let opened = file.metadata().map_err(invalid)?;
        if (opened.dev(), opened.ino()) != (metadata.dev(), metadata.ino()) {
            return Err(refuse("comparison.json was replaced"));
        }
        let mut bytes = Vec::new();
        file.take(LIMIT + 1)
            .read_to_end(&mut bytes)
            .map_err(invalid)?;
        if bytes.len() as u64 > LIMIT {
            return Err(refuse("comparison.json exceeds its byte limit"));
        }
        serde_json::from_slice(&bytes).map_err(|_| refuse("invalid V3 comparison.json"))
    }

    fn private_directory(
        path: &Path,
        uid: u32,
        forbidden_mode: u32,
    ) -> Result<(), ServerConfigError> {
        let metadata =
            fs::symlink_metadata(path).map_err(|_| refuse("missing V3 run directory"))?;
        if !metadata.is_dir()
            || metadata.uid() != uid
            || metadata.mode() & forbidden_mode != 0
            || !fs::canonicalize(path).is_ok_and(|resolved| resolved == path)
        {
            return Err(refuse("requires canonical, private V3 run directories"));
        }
        Ok(())
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        use crate::config::DistributedHc2Config;
        use serde_json::json;
        use std::collections::BTreeMap;
        use std::os::unix::fs::{DirBuilderExt, PermissionsExt};

        #[test]
        fn p3_startup_modes_require_a_matching_disposable_comparison() {
            let directory = tempfile::tempdir().unwrap();
            let root = directory.path().canonicalize().unwrap();
            fs::set_permissions(&root, fs::Permissions::from_mode(0o700)).unwrap();
            let private = root.join("private");
            let cluster = private.join("cluster");
            fs::DirBuilder::new().mode(0o700).create(&private).unwrap();
            fs::DirBuilder::new().mode(0o755).create(&cluster).unwrap();
            let volume = cluster.join("node-test");
            let mut config = ServerConfig {
                role: ServerRole::Member,
                node_id: Some("node-test".into()),
                storage_dir: Some(volume.clone()),
                distributed_hc2: Some(DistributedHc2Config {
                    tenant: "fixture".into(),
                    client_cert_sha256: "00".repeat(32),
                    value_plane: Default::default(),
                    chrony: None,
                }),
                ..Default::default()
            };
            config.client_api.enabled = false;
            config.hc2_client_plane.enabled = true;
            let id = "ab".repeat(16);
            let mut options = BTreeMap::from([
                ("OD7_R9_DIR", root.clone().into_os_string()),
                ("OD7_R9_SLOT", "1".into()),
                ("HC_OD7_S2_ID", id.clone().into()),
                ("HC_OD7_S2_SLOT", "1".into()),
                ("HC_OD7_S2_PARENT", "123".into()),
                ("HC_OD7_S2_DIR", private.join("s2").into_os_string()),
                (
                    "HYDRACACHE_OD7_RTT_REGISTRATION",
                    private.join("r9-registration.json").into_os_string(),
                ),
            ]);
            let select =
                |opts: &BTreeMap<_, _>| Scope::select(&config, |key| opts.get(key).cloned());
            assert!(select(&options).unwrap().is_none());
            options.insert(MODE, "p3".into());
            assert!(select(&options).is_err());
            let path = root.join("comparison.json");
            let mut comparison = json!({
                "schema_version": 1,
                "run_id": id,
                "mode": "p3",
                "registration_sha256": "cd".repeat(32),
                "release_eligible": false,
                "position": 3,
                "samples": 10_000,
            });
            fs::write(&path, comparison.to_string()).unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
            assert!(select(&options).unwrap().unwrap().paired);
            fs::set_permissions(&root, fs::Permissions::from_mode(0o755)).unwrap();
            assert!(select(&options).is_err());
            fs::set_permissions(&root, fs::Permissions::from_mode(0o700)).unwrap();
            let mut other = config.clone();
            other
                .cluster_addr
                .set_ip(std::net::Ipv4Addr::UNSPECIFIED.into());
            assert!(Scope::select(&other, |key| options.get(key).cloned()).is_err());
            options.insert("HC_OD7_S2_DIR", private.join("other").into_os_string());
            assert!(select(&options).is_err());
            options.insert("HC_OD7_S2_DIR", private.join("s2").into_os_string());
            options.insert(MODE, "sequential".into());
            assert!(select(&options).is_err());
            comparison["mode"] = json!("sequential");
            comparison["position"] = json!(1);
            fs::write(&path, comparison.to_string()).unwrap();
            let serial = select(&options).unwrap().unwrap();
            assert!(!serial.paired);
            assert_eq!(serial.slot, 1);
            comparison["run_id"] = json!("01".repeat(16));
            fs::write(&path, comparison.to_string()).unwrap();
            assert!(select(&options).is_err());
            comparison["run_id"] = json!(serial.id);
            comparison["release_eligible"] = json!(true);
            fs::write(&path, comparison.to_string()).unwrap();
            assert!(select(&options).is_err());
            comparison["release_eligible"] = json!(false);
            fs::write(&path, comparison.to_string()).unwrap();
            options.insert("HC_OD7_S2_SLOT", "2".into());
            assert!(select(&options).is_err());
            options.insert("HC_OD7_S2_SLOT", "1".into());
            assert!(select(&options).is_ok());

            comparison["schema_version"] = json!(2);
            comparison["samples"] = json!(50_000);
            for (position, mode, paired) in [(1, "sequential", false), (2, "p3", true)] {
                comparison["position"] = json!(position);
                comparison["mode"] = json!(mode);
                options.insert(MODE, mode.into());
                fs::write(&path, comparison.to_string()).unwrap();
                assert_eq!(select(&options).unwrap().unwrap().paired, paired);

                for (field, value) in [
                    ("schema_version", json!(1)),
                    ("schema_version", json!(3)),
                    ("samples", json!(10_000)),
                    ("samples", json!(49_999)),
                    ("position", json!(3 - position)),
                    ("position", json!(3)),
                    ("mode", json!(if paired { "sequential" } else { "p3" })),
                    ("run_id", json!("01".repeat(16))),
                    ("registration_sha256", json!("CD".repeat(32))),
                    ("release_eligible", json!(true)),
                ] {
                    let mut invalid = comparison.clone();
                    invalid[field] = value;
                    fs::write(&path, invalid.to_string()).unwrap();
                    assert!(select(&options).is_err(), "accepted {mode} with {invalid}");
                }
            }
            fs::write(&path, comparison.to_string()).unwrap();
            assert!(select(&options).is_ok());
            fs::create_dir(volume).unwrap();
            assert!(select(&options).is_err());
        }
    }
}

#[cfg(all(feature = "od7-p3", target_os = "linux"))]
pub(crate) use linux::Scope;
