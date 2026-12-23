use super::{ACTIVE, BATCHES, RINGS, ROW_LIMIT, Row, Ordering};
use std::{
    fs::{self, File}, io::{self, BufWriter, Write}, path::Path,
    thread, time::Duration,
};

#[cfg(target_os = "linux")]
mod os {
    use std::{ffi::{c_int, c_long}, mem::MaybeUninit};
    #[repr(C)]
    struct Timespec { seconds: c_long, nanos: c_long }
    unsafe extern "C" {
        fn clock_gettime(clock: c_int, data: *mut Timespec) -> c_int;
        fn gettid() -> c_int;
    }
    pub(super) fn ns() -> Option<u64> {
        let mut time = MaybeUninit::uninit();
        // CLOCK_MONOTONIC is 1 on Linux. On success the kernel fills the timespec.
        if unsafe { clock_gettime(1, time.as_mut_ptr()) } != 0 { return None; }
        let time = unsafe { time.assume_init() };
        Some(u64::try_from(time.seconds).ok()?.checked_mul(1_000_000_000)?
            .checked_add(time.nanos.try_into().ok()?)?)
    }
    pub(super) fn tid() -> u64 { unsafe { gettid() }.try_into().unwrap_or(0) }
}

#[cfg(not(target_os = "linux"))]
mod os {
    pub(super) fn ns() -> Option<u64> { None }
    pub(super) fn tid() -> u64 { 0 }
}

pub(super) fn ns() -> Option<u64> { os::ns() }
pub(super) fn tid() -> u64 { os::tid() }

impl Row {
    fn write(&self, out: &mut impl Write) -> io::Result<()> {
        for value in [self.ns, self.kind as u64, self.id, self.tid, self.meta.from,
            self.meta.to, self.meta.term, self.meta.index] { out.write_all(&value.to_le_bytes())?; }
        out.write_all(&self.meta.context)?;
        for value in self.fields { out.write_all(&value.to_le_bytes())?; }
        Ok(())
    }
}

pub fn start_controller() -> io::Result<()> {
    let Some(directory) = std::env::var_os("HYDRACACHE_OD7_LOCAL_PROGRESS_MEMBER") else { return Ok(()) };
    if std::env::var("HC_OD7_LOCAL_162").as_deref() != Ok("local_loopback")
        || std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() != Ok("1")
        || ns().is_none() {
        return Err(io::Error::other("progress controller requires the local Linux fixture"));
    }
    let directory = std::path::PathBuf::from(directory);
    if !directory.is_dir() { return Err(io::Error::other("progress member directory unavailable")); }
    thread::Builder::new().name("od7-progress".into()).spawn(move || {
        if let Err(error) = controller(&directory) {
            ACTIVE.store(0, Ordering::Release);
            let _ = fs::write(directory.join("progress.error"), error.to_string());
        }
    })?;
    Ok(())
}

fn clock_ns() -> io::Result<u64> { ns().ok_or_else(|| io::Error::other("monotonic progress clock")) }

fn controller(directory: &Path) -> io::Result<()> {
    let boot = fs::read_to_string("/proc/sys/kernel/random/boot_id")?;
    let time_ns = fs::read_link("/proc/self/ns/time")?;
    let pid = std::process::id();
    let mut previous = String::new();
    let mut finished_epoch = 0;
    let mut window = None;
    loop {
        if let Ok(request) = fs::read_to_string(directory.join("request")) {
            if request != previous {
                let fields: Vec<_> = request.split_ascii_whitespace().collect();
                let [command, epoch, mode] = fields.as_slice() else { return Err(io::Error::other("bad progress command")); };
                let epoch = epoch.parse::<u64>().map_err(io::Error::other)?;
                let on = match *mode { "0" => false, "1" => true, _ => return Err(io::Error::other("bad progress mode")) };
                match (*command, window) {
                    ("open", None) if epoch > finished_epoch => {
                        if on {
                            for shard in RINGS.iter() {
                                let mut ring = shard.lock().expect("progress recorder lock");
                                if ring.rows.capacity() == 0 { ring.rows.reserve_exact(ROW_LIMIT); }
                            }
                        }
                        let opened = clock_ns()?;
                        if on { ACTIVE.store(epoch, Ordering::Release); }
                        window = Some((epoch, on, opened));
                    }
                    ("close", Some((active, recorded, opened))) if active == epoch && recorded == on => {
                        ACTIVE.store(0, Ordering::Release);
                        let closed = clock_ns()?;
                        let mut written = 0;
                        let mut attempted = 0;
                        let stem = format!("progress-{epoch}");
                        if on {
                            let mut output = BufWriter::with_capacity(1 << 20, File::create_new(directory.join(format!("{stem}.bin")))?);
                            for shard in RINGS.iter() {
                                let mut ring = shard.lock().expect("progress recorder lock");
                                attempted += std::mem::take(&mut ring.attempted);
                                for row in ring.rows.drain(..) {
                                    row.write(&mut output)?;
                                    written += 1;
                                }
                            }
                            output.flush()?;
                            BATCHES.lock().expect("progress batch lock").take();
                        }
                        let mut receipt = File::create_new(directory.join(format!("{stem}.receipt")))?;
                        writeln!(receipt, "od7-progress-v1\t{pid}\t{epoch}\t{mode}\t{opened}\t{closed}\t{attempted}\t{written}\t{}\t{}\t{}",
                            attempted-written, boot.trim(), time_ns.display())?;
                        finished_epoch = epoch;
                        window = None;
                    }
                    _ => return Err(io::Error::other("out of order progress command")),
                }
                fs::write(directory.join("ack.incoming"), format!("{command}\t{epoch}\t{mode}\t{pid}"))?;
                fs::rename(directory.join("ack.incoming"), directory.join("ack"))?;
                previous = request;
            }
        }
        thread::sleep(Duration::from_millis(10));
    }
}
