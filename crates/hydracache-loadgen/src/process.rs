#[cfg(target_os = "linux")]
pub(crate) fn process_is_alive(pid: u32) -> bool {
    std::path::Path::new(&format!("/proc/{pid}")).exists()
}

#[cfg(target_os = "windows")]
pub(crate) fn process_is_alive(pid: u32) -> bool {
    std::process::Command::new("powershell.exe")
        .args([
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            &format!(
                "if (Get-Process -Id {pid} -ErrorAction SilentlyContinue) {{ exit 0 }} else {{ exit 1 }}"
            ),
        ])
        .status()
        .is_ok_and(|status| status.success())
}

#[cfg(target_os = "macos")]
pub(crate) fn process_is_alive(pid: u32) -> bool {
    use rustix::process::{test_kill_process, Pid};

    // Never interpret an invalid PID as a process group.
    let Some(pid) = i32::try_from(pid).ok().and_then(Pid::from_raw) else {
        return false;
    };
    // Signal 0 sends no signal. Only ESRCH proves the process is gone.
    test_kill_process(pid) != Err(rustix::io::Errno::SRCH)
}

#[cfg(not(any(target_os = "linux", target_os = "windows", target_os = "macos")))]
pub(crate) fn process_is_alive(_pid: u32) -> bool {
    // Unknown process semantics cannot prove an archived PID is gone.
    true
}

#[cfg(all(test, target_os = "macos"))]
mod tests {
    use super::process_is_alive;

    #[test]
    fn distinguishes_live_reaped_and_invalid_pids() {
        assert!(process_is_alive(std::process::id()));
        assert!(!process_is_alive(0));
        assert!(!process_is_alive(u32::MAX));

        let mut child = std::process::Command::new("/usr/bin/true").spawn().unwrap();
        let pid = child.id();
        child.wait().unwrap();
        assert!(!process_is_alive(pid));
    }
}
