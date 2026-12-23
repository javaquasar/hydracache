// Appended only to the archived test module in a disposable tree.
#[test]
#[ignore = "explicit local vector export"]
fn local179_r9() {
    use std::io::Write;
    let directory = std::path::PathBuf::from(std::env::var_os("OD7_EXPORT_179").unwrap());
    assert!(directory.is_dir() && directory.is_absolute());
    for (loaded, name) in [(false, "idle"), (true, "under_load")] {
        for (run, count) in [(175179, 12), (75179, 10002)] {
            let path = directory.join(format!("body-{name}-{run}.bin"));
            let mut file = std::fs::File::create_new(path).unwrap();
            for ordinal in 0..count {
                let c = Context::for_slot(run, loaded, ordinal);
                let request = c.body(false);
                let reply = c.body(true);
                c.check(c.from, c.to, &request, &reply).unwrap();
                file.write_all(&request).unwrap();
                file.write_all(&reply).unwrap();
            }
        }
    }
}
