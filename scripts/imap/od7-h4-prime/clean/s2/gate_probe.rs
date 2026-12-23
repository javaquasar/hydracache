//! Test-only executable for the original S2 gate. No Raft or application protocol.
#[path = "gate.rs"]
mod gate;

fn run() -> Result<(), String> {
    let identity = gate::Gate::from_env().map_err(|e| e.to_string())?;
    let bootstrap = std::env::var("HC_OD7_S2_SLOT").as_deref() == Ok("2");
    identity.check_campaign_slot(bootstrap).map_err(|e| e.to_string())?;
    let rt = tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap();
    rt.block_on(async {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let (send, receive) = tokio::sync::oneshot::channel();
        tokio::spawn(async move { gate::serve(listener.accept(), send).await });
        let until = gate::deadline();
        let roster = identity.before_tick(receive, until).await.map_err(|e| e.to_string())?;
        if bootstrap {
            identity.before_campaign(&roster, until).await.map_err(|e| e.to_string())?;
        }
        Ok(())
    })
}

fn main() {
    use std::io::Write;
    let start = std::time::Instant::now();
    if std::env::args().nth(1).as_deref() == Some("hold") {
        println!("holding");
    } else {
        let result = run();
        println!("{}", serde_json::json!({"success":result.is_ok(), "error":result.err(),
                                         "elapsed_us":start.elapsed().as_micros()}));
    }
    std::io::stdout().flush().unwrap();
    // Remain a live sibling until the test parent closes its own pipe.
    std::io::stdin().read_line(&mut String::new()).unwrap();
}
