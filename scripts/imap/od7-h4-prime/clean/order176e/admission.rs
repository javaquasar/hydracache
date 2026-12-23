impl Admission {
    /// Apply the existing native admission to the exact reference selected by the issue.
    pub(super) fn from_bound_env(
        output: &Path,
        blocks: &[Block],
        expected_sha256: &str,
    ) -> Result<Self, String> {
        if !enabled()? {
            return Err("issued order requires native fixed owner admission".into());
        }
        let path = env_path(REFERENCE)?;
        if path.is_symlink() || path.canonicalize().map_err(io_error)? != path || !path.is_file() {
            return Err("fixed owner reference must be a canonical regular file".into());
        }
        let mut raw = Vec::new();
        File::open(path)
            .map_err(io_error)?
            .take((1 << 20) + 1)
            .read_to_end(&mut raw)
            .map_err(io_error)?;
        if raw.len() > (1 << 20) || crate::sha256_hex(&raw) != expected_sha256 {
            return Err("fixed owner reference SHA-256 differs from the issued input".into());
        }
        Self::from_raw(output, blocks, &raw)
    }

    pub(super) fn issued_build(&self) -> Value {
        json!(self.reference.build)
    }

    pub(super) fn issued_cpu(&self) -> Value {
        json!(self.reference.cpu)
    }
}
