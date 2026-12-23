// Standalone harness for the module shared with the disposable Rust build.
#[derive(Clone, Copy, Debug)]
enum MessageType {
    MsgHeartbeat,
}

#[path = "capture.rs"]
mod capture;
