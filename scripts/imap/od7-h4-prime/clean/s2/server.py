"""Install the §175b server barrier in the isolated §175 source copy."""

import hashlib
from pathlib import Path


SERVER = Path("crates/hydracache-server/src")
GRID = SERVER / "grid_host.rs"
GATE = SERVER / "od7_s2_gate.rs"
GRID_SHA256 = "a193da8bb3a7d2f0ad75ac56111fabbe461881f1fd133531d289e0765c677238"
HERE = Path(__file__).resolve().parent


def _replace(source: str, original: str, replacement: str, count: int = 1) -> str:
    if source.count(original) != count:
        raise ValueError(f"unexpected §175 grid anchor {original.splitlines()[0]!r}")
    return source.replace(original, replacement)


def _grid(source: str) -> str:
    source = _replace(source, "use tokio::sync::{mpsc, watch};", """use tokio::sync::{mpsc, oneshot, watch};

#[path = "od7_s2_gate.rs"]
mod od7_s2_gate;""")
    source = _replace(source, """async fn networked_member_stack(config: &ServerConfig) -> CacheResult<NetworkedMemberStack> {
    let test_snapshot_handler_delay""", """async fn networked_member_stack(config: &ServerConfig) -> CacheResult<NetworkedMemberStack> {
    let startup_gate = od7_s2_gate::Gate::from_env()?;
    let test_snapshot_handler_delay""")
    source = _replace(source, """    let start_mode = resolved_start_mode(config);

    let raft_config""", """    let start_mode = resolved_start_mode(config);
    if matches!(start_mode, ResolvedClusterStartMode::Bootstrap) && !topology.multi_voter {
        return Err(od7_s2_gate::refuse("single-voter automatic campaign is unavailable"));
    }
    startup_gate.check_campaign_slot(
        matches!(start_mode, ResolvedClusterStartMode::Bootstrap)
            && raft_node_id == topology.bootstrap_raft_node_id,
    )?;

    let raft_config""")
    source = _replace(source, """    spawn_grid_drive(
        GridDriveHandles""", """    let startup_deadline = od7_s2_gate::deadline();
    let (release_tick, wait_tick) = oneshot::channel();
    let (first_pending, wait_pending) = oneshot::channel();
    spawn_grid_drive(
        wait_tick,
        GridDriveHandles""")
    source = _replace(source, """        test_snapshot_handler_delay,
        shutdown.subscribe(),
    )
    .await?;
    match start_mode""", """        test_snapshot_handler_delay,
        shutdown.subscribe(),
        first_pending,
    )
    .await?;
    let startup_roster = startup_gate.before_tick(wait_pending, startup_deadline).await?;
    release_tick.send(()).map_err(|_| od7_s2_gate::refuse("grid drive ended before tick release"))?;
    match start_mode""")
    source = _replace(source, """            if raft_node_id == topology.bootstrap_raft_node_id {
                let _ = send_raft_messages_with_diagnostics(""", """            if raft_node_id == topology.bootstrap_raft_node_id {
                startup_gate.before_campaign(&startup_roster, startup_deadline).await?;
                let _ = send_raft_messages_with_diagnostics(""")
    source = _replace(source, """    test_snapshot_handler_delay: Option<Duration>,
    mut shutdown: watch::Receiver<bool>,
) -> CacheResult<()> {
    TlsStartupPolicy""", """    test_snapshot_handler_delay: Option<Duration>,
    mut shutdown: watch::Receiver<bool>,
    first_pending: oneshot::Sender<()>,
) -> CacheResult<()> {
    TlsStartupPolicy""")
    source = _replace(source, """            let _ = server
                .handle(handle)
                .serve(routes.into_make_service())
                .await;""", """            od7_s2_gate::serve(server.handle(handle).serve(routes.into_make_service()), first_pending)
                .await;""", count=2)
    source = _replace(source, """fn spawn_grid_drive(
    handles: GridDriveHandles,""", """fn spawn_grid_drive(
    wait_tick: oneshot::Receiver<()>,
    handles: GridDriveHandles,""")
    return _replace(source, """        let mut ax42_thread_witness = ax42_grid_thread::pending();
        let mut interval = tokio::time::interval(GRID_DRIVE_INTERVAL);""", """        let mut ax42_thread_witness = ax42_grid_thread::pending();
        if wait_tick.await.is_err() {
            return;
        }
        let mut interval = tokio::time::interval(GRID_DRIVE_INTERVAL);""")


def install(src: Path) -> None:
    src = src.resolve(strict=True)
    if src.name != "src" or (src / ".git").exists():
        raise ValueError("use a fresh isolated §175 source copy named src")
    grid = src / GRID
    gate = src / GATE
    if grid.resolve(strict=True) != grid or gate.resolve() != gate:
        raise ValueError("overlay paths cannot be symlinks")
    original = grid.read_bytes()
    if hashlib.sha256(original).hexdigest() != GRID_SHA256:
        raise ValueError("grid_host.rs differs from the frozen §175 source")
    updated = _grid(original.decode("utf-8")).encode("utf-8")
    payload = (HERE / "gate.rs").read_bytes()
    with gate.open("xb") as stream:
        stream.write(payload)
    grid.write_bytes(updated)
