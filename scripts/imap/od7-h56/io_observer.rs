//! Diagnostic overlay for the private Linux fixture. Never installed globally.
//! File descriptors and monotonic ordinals, never pointers or application data.
use std::cell::Cell;
use std::collections::HashMap;
use std::fs::File;
use std::io::Write;
use std::sync::{Arc, Mutex, OnceLock};
use std::task::{Wake, Waker};

#[derive(Clone, Copy, Default)]
struct Stream {
    id: u64,
    local: u16,
    remote: u16,
    inspected: bool,
}
struct Log {
    file: File,
    locals: [u16; 3],
    ordinal: u64,
    next: u64,
    fds: HashMap<i32, Stream>,
    tokens: HashMap<usize, i32>,
}
static LOG: OnceLock<Option<Mutex<Log>>> = OnceLock::new();
thread_local! {
    static EP: Cell<u64> = const { Cell::new(0) };
    static EVENT: Cell<Option<(Stream,u64)>> = const { Cell::new(None) };
}
fn log() -> Option<&'static Mutex<Log>> {
    LOG.get_or_init(|| {
        if std::env::var("OD7_156_MEMBER_IO").as_deref() != Ok("1")
            || std::env::var_os("HYDRACACHE_OD7_AX42_TRACE_CONTROL").is_none() {
            return None;
        }
        let dir = std::path::PathBuf::from(std::env::var_os("OD7_156_DIR")?);
        let ports = std::fs::read_to_string(dir.join("io-ports.txt")).expect("private fixture ports");
        let locals: Vec<u16> = ports.split_whitespace().map(|s| s.parse().unwrap()).collect();
        let mut file = File::create_new(dir.join(format!("io-{}.tsv",std::process::id()))).unwrap();
        writeln!(file,"ordinal\tstream\tlocal\tremote\tevent\tmono_ns\tparent_ns\tbytes").unwrap();
        Some(Mutex::new(Log{file,locals:locals.try_into().unwrap(),ordinal:0,next:0,
            fds:HashMap::new(),tokens:HashMap::new()}))
    }).as_ref()
}
fn now() -> u64 {
    let mut t = libc::timespec{tv_sec:0,tv_nsec:0};
    // SAFETY: this is a valid writable timespec for the duration of this call.
    assert_eq!(unsafe {libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut t)},0);
    t.tv_sec as u64*1_000_000_000+t.tv_nsec as u64
}
impl Log {
    fn mark(&mut self, stream:Stream, event:&str, at:u64, origin:u64, n:usize) {
        self.ordinal += 1;
        let s = format!("{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\n",self.ordinal,stream.id,stream.local,stream.remote,event,at,origin,n);
        self.file.write_all(s.as_bytes()).expect("OD-7 I/O trace write");
    }
}
pub fn register(fd:i32, token:usize, fresh:bool) {
    if let Some(log) = log() {
        let mut g = log.lock().unwrap();
        if fresh || !g.fds.contains_key(&fd) {
            g.tokens.retain(|_,f| *f!=fd);
            g.next+=1;
            let id = g.next;
            g.fds.insert(fd,Stream{id,..Stream::default()});
        }
        g.tokens.insert(token,fd);
    }
}
pub fn forget(fd:i32) {
    if let Some(log) = log() {
        let mut g = log.lock().unwrap();
        g.fds.remove(&fd);
        g.tokens.retain(|_,f| *f!=fd);
    }
}
pub fn returned() {
    if log().is_some() { EP.with(|v| v.set(now())); }
}
pub struct Event;
impl Drop for Event {fn drop(&mut self){EVENT.with(|c|c.set(None));}}
pub fn event(token:usize, read:bool) -> Event {
    if read {
        if let Some(log) = log() {
            let at = now();
            let mut g = log.lock().unwrap();
            let s = g.tokens.get(&token).and_then(|fd| g.fds.get(fd)).copied();
            if let Some(s) = s.filter(|s|s.local!=0) {
                let ep = EP.with(Cell::get);
                g.mark(s,"readable",at,ep,0);
                EVENT.with(|v|v.set(Some((s,at))));
            }
        }
    }
    Event
}
struct Notify(Waker,Stream,u64);
impl Notify {
    fn record(&self) {
        let at=now();
        log().unwrap().lock().unwrap().mark(self.1,"waker",at,self.2,0);
    }
}
impl Wake for Notify {
    fn wake(self:Arc<Self>) {self.record(); self.0.wake_by_ref();}
    fn wake_by_ref(self:&Arc<Self>){self.record(); self.0.wake_by_ref();}
}
pub fn reader(real:Waker) -> Waker {
    match EVENT.with(Cell::get) {
        Some((stream,at)) => Waker::from(Arc::new(Notify(real,stream,at))),
        None => real,
    }
}
pub struct Read(Stream,u64);
pub fn entering(fd:i32, ports:impl FnOnce()->Option<(u16,u16)>) -> Option<Read> {
    let log=log()?;
    let at=now();
    let mut g=log.lock().unwrap();
    let mut stream=*g.fds.get(&fd)?;
    if !stream.inspected {
        if let Some((local,remote))=ports() {
            if g.locals.contains(&local) {stream.local=local;stream.remote=remote;}
            stream.inspected=true;
            g.fds.insert(fd,stream);
        }
    }
    if stream.local==0 {return None;}
    Some(Read(stream,at))
}
impl Read {
    pub fn finish(self,n:usize, pending:bool, ok:bool) {
        let end=now();
        let kind=if pending {"pending"} else if !ok {"error"} else if n>0 {"read"} else {"eof"};
        log().unwrap().lock().unwrap().mark(self.0,kind,end,self.1,n);
    }
}
