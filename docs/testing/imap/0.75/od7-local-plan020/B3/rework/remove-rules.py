import subprocess,re,sys
p='crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs'
orig=open(p,'rb').read(); s=orig.decode()
run=lambda: subprocess.run([sys.executable,'docs/testing/imap/0.75/od7-local-plan020/B3/developer/windows-validator-smoke.py'],capture_output=True,text=True,encoding='utf8',errors='replace')
def show(n,r):
    o=r.stdout+r.stderr; print(n,'| compile',re.findall(r'compile exit=(\d+)',o),'|',re.findall(r'test result:.*?ignored',o),'|',sorted(set(re.findall(r"test (\S+) \.\.\. FAILED|^    (read_index\S+)$",o,re.M))),flush=True)
    if re.findall(r'compile exit=(\d+)',o)!=['0']: print(o[-1500:])
show('unchanged',run())
M=[('timeout rule','(read.outcome == Outcome::Timeout &&','(false && read.outcome == Outcome::Timeout &&'),
('lost authority','        || (revoked\n','        || (false && revoked\n'),
('observed epoch','                seen_epoch = seen_epoch.max(retired.epoch);','                let _ = retired;'),
('room for transitions','.is_none_or(|indices| indices < since)','.is_none_or(|indices| indices < 1)'),
('delivered index','seen_index = seen_index.max(attempt.proof_index.unwrap_or(0));',''),
('candidate order','            || attempt.candidate_index < seen_index\n',''),
('local image','Some(LocalImage::Absent | LocalImage::Unreadable) => {\n                attempt','Some(LocalImage::Absent | LocalImage::Unreadable) => {\n                false && attempt'),
('cancel after image','Some(LocalImage::Exact) => attempt.outcome == Cancelled,','Some(LocalImage::Exact) => false,'),
('same-epoch retry','if since == 0 && !retry_explained','if false && since == 0 && !retry_explained'),
('wrong echo explains retry','retry_explained = wrong_echo','retry_explained = false'),
('pause between attempts','let pauses = index as u64 * CONFIRMATION_PAUSE_NS;','let pauses = 0 * (index as u64 * CONFIRMATION_PAUSE_NS);'),
('expired without time','(attempt.outcome == Expired && decision.remaining_us != 0)','false'),
('prior version','|| prior.version == 0','|| false'),
('prior epoch','prior.epoch > attempt.route_epoch','prior.epoch > attempt.install_epoch'),
('cancel only while waiting','if attempt.outcome == Cancelled && !waiting','if false && attempt.outcome == Cancelled && !waiting'),
('final epoch','if final_cut.epoch != attempt.epoch','if false && final_cut.epoch != attempt.epoch'),
('retry after exact image','(retried_by_raft && attempt.candidate_index == seen_index)','(false && retried_by_raft && attempt.candidate_index == seen_index)'),
('backup count','if count("backup", "started") > expected','if false && count("backup", "started") > expected')]
try:
    for n,a,b in M:
        assert s.count(a)==1,(n,s.count(a))
        t=s.replace(a,b)
        if n=='local image': t=t.replace('attempt.decision.is_some() || !matches!(attempt.outcome, Rejected | Expired)','(attempt.decision.is_some() || !matches!(attempt.outcome, Rejected | Expired))')
        open(p,'wb').write(t.encode()); show(n,run())
finally: open(p,'wb').write(orig)
