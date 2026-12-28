//! Cost of durable flushes. Arguments: a directory on a real disk.
use std::time::Instant;
fn report(name: &str, mut v: Vec<f64>, wall: f64) {
    v.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let q = |p: f64| v[((v.len() - 1) as f64 * p) as usize];
    println!("{} n={} p50={:.2} p99={:.2} max={:.2} ms rate={:.0}/s",
        name, v.len(), q(0.5), q(0.99), q(1.0), v.len() as f64 / wall);
}
fn main() {
    let root = std::path::PathBuf::from(std::env::args().nth(1).unwrap());
    for (name, size, threads, each) in [("small-1", 100, 1, 1500), ("small-8", 100, 8, 400), ("large-1", 200_000, 1, 300)] {
        let path = root.join(name);
        let _ = std::fs::remove_dir_all(&path);
        let db = sled::Config::new().path(&path).flush_every_ms(None).open().unwrap();
        db.insert("warm", "up").unwrap(); db.flush().unwrap();
        let start = Instant::now();
        let all: Vec<_> = (0..threads).map(|t| { let db = db.clone(); std::thread::spawn(move || (0..each).map(|n| {
            let s = Instant::now();
            db.insert(format!("{}-{:06}", t, n), vec![n as u8; size]).unwrap(); db.flush().unwrap();
            s.elapsed().as_secs_f64() * 1e3 }).collect::<Vec<_>>()) }).collect();
        let v: Vec<f64> = all.into_iter().flat_map(|h| h.join().unwrap()).collect();
        report(name, v, start.elapsed().as_secs_f64());
        drop(db);
    }
    let path = root.join("reopen"); let _ = std::fs::remove_dir_all(&path);
    let db = sled::Config::new().path(&path).flush_every_ms(None).open().unwrap();
    for n in 0..2000 { db.insert(format!("{:06}", n), vec![1; 40_000]).unwrap(); }
    db.flush().unwrap(); drop(db);
    let v: Vec<f64> = (0..10).map(|_| { let s = Instant::now(); let db = sled::Config::new().path(&path).flush_every_ms(None).open().unwrap(); let t = s.elapsed().as_secs_f64() * 1e3; drop(db); t }).collect();
    println!("files {}", std::fs::read_dir(path.join("blobs")).unwrap().count());
    report("reopen", v, 1.0);
}
