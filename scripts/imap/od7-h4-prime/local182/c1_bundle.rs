//! Bind the copied C1 harness and the sibling daemon to one common executable path.
use std::fs;
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

static C1_DAEMON: OnceLock<PathBuf> = OnceLock::new();

pub(crate) fn sibling(harness: &Path) -> io::Result<PathBuf> {
    let candidate = harness.with_file_name("daemon");
    if !fs::symlink_metadata(&candidate)?.is_file() || candidate.canonicalize()? != candidate {
        return Err(io::Error::other("C1 requires the original sibling daemon ELF"));
    }
    let mut elf = [0;4];
    fs::File::open(&candidate)?.read_exact(&mut elf)?;
    if &elf != b"\x7fELF" {
        return Err(io::Error::other("C1 sibling daemon must be ELF"));
    }
    Ok(candidate)
}

pub(crate) fn bind() -> io::Result<()> {
    let executable = std::env::current_exe()?.canonicalize()?;
    C1_DAEMON.set(sibling(&executable)?).map_err(|_| io::Error::other("C1 bundle already bound"))
}

pub(crate) fn daemon() -> &'static Path {
    C1_DAEMON.get().map(PathBuf::as_path)
        .unwrap_or_else(|| Path::new(env!("CARGO_BIN_EXE_hydracache-server")))
}
