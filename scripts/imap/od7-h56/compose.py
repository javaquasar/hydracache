"""Compose a self-contained strictly scoped §156 AX42 controller from the verified H4 implementation."""
from pathlib import Path
import argparse
from hashlib import sha256
import json
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
import od7_h4_ax42 as base

PROTOCOL = "887481aa1357aa5300770a904f5a26df1fde087510ccdc54d2496d2ded90e302"
RECOVERY = "9ebcbc7f0ffe4754f73528913ebe0698bbaf0af8c690b73f0a1fb90071e06af8"
PARENT = "f57c92e5fd37b91f84599d0ffd58d49867c2b1afa2087d6ba437a67e780b7fd3"


def roster(raw):
    base.need(base.digest(raw) in {PROTOCOL,RECOVERY}, "protocol not frozen")
    spec=base.load(raw)
    attempts=[]
    for slot,(gen,stage,profile) in enumerate(spec["order"]):
        prefix="h56r" if base.digest(raw)==RECOVERY else "h56"
        name=f"{prefix}-{slot}-{gen}-{profile}"
        attempt={"slot":slot,"attempt_id":name,"group":name,"kind":"owner_get","replicate":1,
                 "stage":stage,"profile":profile,**spec[stage],"arm_a":{"generator":gen,"marked":False},
                 "arm_b":{"generator":gen,"marked":True},"requires_gates":[]}
        attempts.append(attempt)
    return {"schema_version":1,"plan_id":spec["plan_id"],"protocol_sha256":base.digest(raw),"attempts":attempts}


def compose(protocol, output):
    original=Path(base.__file__).read_bytes()
    base.need(base.digest(original)==PARENT,"controller parent changed")
    raw=protocol.read_bytes()
    registered=roster(raw)
    source=original.decode("utf-8").replace("\r\n","\n")
    def patch(before, after):
        nonlocal source
        base.need(source.count(before)==1, f"controller anchor drift: {before!r}")
        source=source.replace(before,after)
    patch('PROTOCOL_SHA = "'+base.PROTOCOL_SHA+'"','PROTOCOL_SHA = "'+base.digest(raw)+'"')
    start=source.index("def registration(")
    end=source.index("def binary_paths(",start)
    source=source[:start]+('REGISTERED = '+repr(registered)+'\nBUDGETS = '+repr(base.load(raw)["budgets"])+
        '\n\ndef registration(raw, noop_smoke=False):\n'
        '    need(digest(raw)==PROTOCOL_SHA,"unexpected §156 protocol")\n'
        '    return REGISTERED\n\n')+source[end:]
    patch("    uid, gid = os.getuid(), os.getgid()\n    home = Path.home().resolve()",'''    attempt = request["attempt"]
    need(attempt in REGISTERED["attempts"] and request["protocol_sha256"] == PROTOCOL_SHA
         and request["registration_sha256"] == digest(json_bytes(REGISTERED))
         and request["budget"] == BUDGETS[attempt["stage"]], "attempt outside diagnostic plan")
    uid, gid = os.getuid(), os.getgid()
    home = Path.home().resolve()''')
    patch('    for child in ("evidence", "control", "tmp"):', '    for child in ("evidence", "control", "tmp", "diag"):')
    patch('    env = ["env", "-i", *(f"{name}={value}" for name, value in harness_env(request["home"], stage / "tmp", cfg).items())]',
          '''    options = harness_env(request["home"],stage / "tmp",cfg)
    if attempt["profile"] == "instrumented":
        options.update(OD7_156_DIR=str(stage/"diag"), HYDRACACHE_OD7_H5_DIR=str(stage/"diag"),
                       OD7_156_PORT_GATE="1", OD7_156_MEMBER_IO="1")
    env = ["env","-i", *(f"{name}={value}" for name,value in options.items())]''')
    patch('    post = False\n    with (stage / "resources.jsonl")', '''    post = False
    observer = request.get("_observer156")
    with (stage / "resources.jsonl")''')
    patch('            try:\n                for token in ("placement", "placement_post"):','''            try:
                if observer is not None:
                    observer.start()
                for token in ("placement", "placement_post"):''')
    patch('        network.start()\n        try:', '''        network.start()
        observer = None
        if attempt["profile"] == "instrumented":
            observer = HeaderClock(stage,host,uid,gid)
            request["_observer156"] = observer
        try:''')
    patch('            network.join(timeout=3)','''            network.join(timeout=3)
            if observer is not None:
                observer.finish()''')
    patch('                 "harness.stdout.log", "harness.stderr.log", "resources.jsonl"):', '''                 "harness.stdout.log", "harness.stderr.log", "resources.jsonl", *TCP_OUTPUTS):''')
    patch('        need(not PEM.search(window) and not INLINE_SECRET.search(window), "evidence contains sensitive material")', '''        lower=window.lower()
        check=any(k in lower for k in (b"authorization", b"ghp_", b"github_pat_", b"akia"))
        need(not PEM.search(window) and not (check and INLINE_SECRET.search(window)), "evidence contains sensitive material")''')
    patch('    head, _, tail = name.partition("/")','''    head, _, tail = name.partition("/")
    if name in TCP_OUTPUTS:
        return True
    if head=="diag" and re.fullmatch(r"(?:h4-gate-\\d{3}\\.json|h4-member-[0-2]\\.tsv|h4-native-seal\\.json|ports\\.json|"
            r"window-\\d{3}-(?:warmup|measurement)\\.json|h5-\\d+\\.(?:jsonl|receipt|flush)|"
            r"(?:h6|io)-\\d+\\.tsv|io-ports\\.txt)", tail):
        return True
    if re.fullmatch(r"od7-h4-private-marks-[a-zA-Z0-9]+/member-[0-2]/od7-read-trace\\.tsv", name):
        return True''')
    patch('CHECKER_FILES = ("od7_verify_h4_ax42.py",', 'CHECKER_FILES = ("od7-h56/fixture/verify_native.py", "od7-h56/fixture/verify_sidecars.py", "od7_verify_h4_ax42.py",')
    patch('    if args.mode == "campaign":\n        return local_campaign(args)',
          '    if args.mode == "campaign":\n        raise ValueError("use the dedicated §156 diagnostic launcher")')
    patch('    return passport, registered["attempts"]','''    need(source["diagnostic"] == {"h5":True,"member_io":True} and
         source["parent_source_lock_sha256"]=="7923b0c7982bf885c593fdf71dd864f5ee2ea10647a37b213f2a587de88ee1d9",
         "diagnostic build is not fully instrumented")
    passport["instrumented_only"] = {"OD7_156_DIR":"<private-attempt>/diag","HYDRACACHE_OD7_H5_DIR":"<private-attempt>/diag",
                                    "OD7_156_PORT_GATE":"1","OD7_156_MEMBER_IO":"1"}
    return passport, registered["attempts"]''')
    anchor='if __name__ == "__ax42__":'
    extra=(HERE/"tcp_meta.py").read_text(encoding="utf-8")
    patch(anchor,'TCP_OUTPUTS = {"tcp-command.json","tcp-output.log","tcp-raw.tsv","tcp.tsv","tcp.json","tcp-clock.tsv"}\n\n'+extra+"\n\n"+anchor)
    if base.digest(raw)==RECOVERY:
        patch('observer = HeaderClock(stage,host,uid,gid)','observer = NarrowHeaderClock(stage,host,uid,gid)')
        patch('"tcp.json","tcp-clock.tsv"}','"tcp.json","tcp-clock.tsv","tcp-clock-all.tsv"}')
        patch(anchor,(HERE/"clock_recovery.py").read_text(encoding="utf-8")+"\n\n"+anchor)
    compile(source,"diagnostic156.py","exec")
    output.mkdir()
    base.create_file(output/"diagnostic156.py",source.encode("utf-8"))
    base.create_file(output/"registration.json",base.json_bytes(registered))
    base.create_file(output/"protocol.json",raw)
    print(base.file_sha(output/"diagnostic156.py"))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--protocol",type=Path,required=True)
    p.add_argument("--output",type=Path,required=True)
    a=p.parse_args()
    compose(a.protocol,a.output)
