use std::error::Error;
use std::path::Path;
use std::sync::{Arc, TryLockError};
use std::time::Duration;

use hydracache_client_transport_axum::{
    AxumClientSurface, CLIENT_SURFACE_EXPIRY_SWEEP_INTERVAL_MS,
};
use hydracache_server::{
    check_b74_rollback, serve_hc2_listener, serve_redis_listener, AdminHttpSurface,
    B74RollbackCheck, Hc2ListenerTls, ServerConfig, ServerRuntime,
};
use tokio::net::TcpListener;
use tokio::sync::watch;
use tokio::time::Instant;

mod daemon_shutdown;
#[cfg(all(feature = "od7-r9", target_os = "linux"))]
mod od7_worker189;

#[tokio::main]
async fn main() -> Result<(), Box<dyn Error>> {
    let mut arguments = std::env::args_os().skip(1);
    if let Some(command) = arguments.next() {
        const USAGE: &str = "usage: hydracache-server [check-b74-rollback <stopped-member-volume>]";
        let volume = arguments.next().ok_or(USAGE)?;
        if command != "check-b74-rollback" || arguments.next().is_some() {
            return Err(USAGE.into());
        }
        let check = check_b74_rollback(Path::new(&volume))?;
        let mut report = serde_json::to_value(check)?;
        report["schema_version"] = serde_json::json!(1);
        report["target_release"] = serde_json::json!("0.74.0");
        println!("{report}");
        return match check {
            B74RollbackCheck::Compatible => Ok(()),
            B74RollbackCheck::Blocked { .. } => {
                Err("B74 rollback blocked by durable member state".into())
            }
        };
    }
    let config = ServerConfig::from_env()?;
    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    let r9_worker = od7_worker189::WorkerConfig::from_env(&config)?;
    let admin_enabled = config.admin_api.enabled;
    let admin_addr = config.admin_api.listen_addr;
    let client_enabled = config.client_api.enabled;
    let client_addr = config.listen_addr;
    let redis_enabled = config.redis_api.enabled;
    let redis_addr = config.redis_api.listen_addr;
    let hc2_enabled = config.hc2_client_plane.enabled;
    let hc2_addr = config.hc2_client_plane.listen_addr;
    let drain_timeout = config.drain_timeout();
    let hc2_tls = hc2_enabled
        .then(|| Hc2ListenerTls::from_server_config(&config.tls))
        .transpose()?;

    // Bind every enabled public socket before any surface begins accepting.
    // A conflict therefore fails the process without a partially started daemon.
    let client_listener = if client_enabled {
        Some(TcpListener::bind(client_addr).await?)
    } else {
        None
    };
    let redis_listener = if redis_enabled {
        Some(TcpListener::bind(redis_addr).await?)
    } else {
        None
    };
    let hc2_listener = if hc2_enabled {
        Some(TcpListener::bind(hc2_addr).await?)
    } else {
        None
    };
    let admin_listener = if admin_enabled {
        Some(TcpListener::bind(admin_addr).await?)
    } else {
        None
    };

    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    let cluster_addr = config.cluster_addr;
    let runtime = ServerRuntime::new(config)?.start();
    let mut admin_surface = AdminHttpSurface::new(runtime);
    let shared_runtime = admin_surface.runtime();
    let dispatch_state = shared_runtime
        .lock()
        .expect("server runtime mutex")
        .client_dispatch_state();
    let (shutdown_tx, shutdown_rx) = watch::channel(false);
    let mut tasks = daemon_shutdown::DaemonTasks::default();
    let mut hc2_observer = None;

    let stop = async {
        // Complete fallible preparation before any task begins serving.
        #[cfg(all(feature = "od7-r9", target_os = "linux"))]
        let worker = r9_worker
            .map(|config| od7_worker189::Worker::new(config, cluster_addr))
            .transpose()?;
        let (redis_server, redis_tls, health) = {
            let runtime = shared_runtime.lock().expect("server runtime mutex");
            let redis_server = runtime.redis_resp_server()?;
            let redis_tls = if redis_server.is_some() && redis_listener.is_some() {
                runtime.redis_tls_acceptor()?
            } else {
                None
            };
            #[cfg(target_os = "linux")]
            runtime.publish_w11_effective_config()?;
            (redis_server, redis_tls, runtime.health())
        };

        #[cfg(all(feature = "od7-r9", target_os = "linux"))]
        if let Some(worker) = worker {
            let shutdown = shutdown_rx.clone();
            tasks.spawn("R9 worker", async move {
                worker.run(shutdown).await.map_err(|error| error.to_string())
            });
        }
        if let Some(state) = dispatch_state.as_ref().map(Arc::clone) {
            let shutdown = wait_for_shutdown(shutdown_rx.clone());
            tasks.spawn("client expiry sweep", async move {
                let mut interval = tokio::time::interval(Duration::from_millis(
                    CLIENT_SURFACE_EXPIRY_SWEEP_INTERVAL_MS,
                ));
                interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                tokio::pin!(shutdown);
                loop {
                    tokio::select! {
                        biased;
                        () = &mut shutdown => return Ok(()),
                        _ = interval.tick() => {
                            state.reap_expired_entries_for_maintenance();
                        }
                    }
                }
            });
        }
        if let Some(listener) = client_listener {
            let state = dispatch_state
                .as_ref()
                .map(Arc::clone)
                .expect("client API has shared dispatch state");
            let routes = AxumClientSurface::from_state(state).routes();
            let shutdown = shutdown_rx.clone();
            tasks.spawn("HC/1 client listener", async move {
                axum::serve(listener, routes)
                    .with_graceful_shutdown(wait_for_shutdown(shutdown))
                    .await
                    .map_err(|error| error.to_string())
            });
        }
        if let Some(listener) = hc2_listener {
            let service = shared_runtime
                .lock()
                .expect("server runtime mutex")
                .hc2_client_service()
                .expect("enabled HC/2 has an attached dispatcher");
            hc2_observer = Some(service.clone());
            admin_surface = admin_surface.with_hc2_metrics(service.clone());
            let shutdown = shutdown_rx.clone();
            let tls = hc2_tls.expect("enabled HC/2 has eagerly validated TLS");
            tasks.spawn("HC/2 listener", async move {
                serve_hc2_listener(listener, service, tls, shutdown)
                    .await
                    .map_err(|error| error.to_string())
            });
        }
        if let (Some(redis_server), Some(listener)) = (redis_server, redis_listener) {
            let runtime = Arc::clone(&shared_runtime);
            let shutdown = shutdown_rx.clone();
            tasks.spawn("Redis listener", async move {
                serve_redis_listener(listener, Arc::new(redis_server), runtime, redis_tls, shutdown)
                    .await
                    .map_err(|error| error.to_string())
            });
        }
        println!("{}", serde_json_like_health(health.status));
        if let Some(listener) = admin_listener {
            let routes = admin_surface.routes();
            tasks.spawn("admin listener", async move {
                axum::serve(listener, routes)
                    .with_graceful_shutdown(wait_for_shutdown(shutdown_rx))
                    .await
                    .map_err(|error| error.to_string())
            });
        }

        let drain_requested = async {
            loop {
                match shared_runtime.try_lock() {
                    Ok(runtime) if runtime.shutdown_requested() => return None,
                    Err(TryLockError::Poisoned(_)) => return Some("server runtime mutex poisoned".into()),
                    _ => {}
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        };
        let stop_error = tokio::select! {
            result = tokio::signal::ctrl_c() => result.err().map(|error| format!("signal listener failed: {error}")),
            error = drain_requested => error,
            () = tasks.wait_for_failure() => None,
        };
        Ok::<_, Box<dyn Error>>(stop_error)
    }
    .await;
    let stop_error = stop.unwrap_or_else(|error| Some(format!("daemon startup failed: {error}")));
    tasks
        .finish(
            &shutdown_tx,
            stop_error,
            drain_timeout,
            |tasks_stopped, deadline| {
                if !tasks_stopped {
                    return Err("daemon task termination could not be established".into());
                }
                if hc2_observer.is_some_and(|service| !service.accounting().live_resources_zero()) {
                    return Err("HC/2 listener retained resources after drain".into());
                }
                let mut runtime = shared_runtime.try_lock().map_err(|error| match error {
                    TryLockError::WouldBlock => "server runtime still in use during finalization",
                    TryLockError::Poisoned(_) => "server runtime mutex poisoned",
                })?;
                let remaining = deadline.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    return Err(
                        "daemon shutdown deadline expired before runtime finalization".into(),
                    );
                }
                if runtime.graceful_shutdown_with_budget(remaining).timed_out {
                    return Err(if runtime.config().distributed_hc2.is_some() {
                        "distributed IMap drain could not prove safe departure".into()
                    } else {
                        "runtime drain could not finish within the shutdown budget".into()
                    });
                }
                Ok(())
            },
        )
        .await
        .into_result()?;
    Ok(())
}

async fn wait_for_shutdown(mut shutdown: watch::Receiver<bool>) {
    let _ = shutdown.wait_for(|requested| *requested).await;
}

fn serde_json_like_health(status: &str) -> String {
    format!(r#"{{"status":"{status}"}}"#)
}
