"""§179 Linux-only, offline. Compile a disposable test copy and run three pure contract tests."""
from hashlib import file_digest
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
SUPPORT = Path("crates/hydracache-server/tests/support")
BASE = ROOT / "target/od7-pipeline-075/section-175c"
SEAL = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
PRIOR = "bb1414e33dff5b7bd2c73a5d39fdb3179e98a19210be6ca541b99baa48c58d90"


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(path):
    with path.open("rb") as f:
        return file_digest(f,"sha256").hexdigest()


def helper(rel, pin):
    path = HERE.parent / rel
    check(sha(path)==pin, rel)
    spec = importlib.util.spec_from_file_location(path.stem, path)
    lib = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lib)
    return lib


def assemble(tree, out):
    src = BASE / "source-s2-175c/source.tar.gz"
    archive = BASE / "s2-175c-be/attempts/comparison-e-c1-1/archive/evidence.tar.gz"
    check(sha(src)==SEAL and sha(archive)==PRIOR,"input seal")
    old = helper("clean/order176b/install.py","f62c6f1ced9029ebb133ea025ead386e1cdcd4a6f44f026ac1797402a97297c9")
    fixture = helper("c4/fixture_install.py","fda860b496982e819e398fe14c59214c25eb1b4ed3f239e54663a41bb42c38fb")
    with tarfile.open(src) as t:
        for name,info in old.file_index(t).items():
            dest = tree / name
            dest.parent.mkdir(parents=True,exist_ok=True)
            with t.extractfile(info) as reader, dest.open("xb") as writer:
                shutil.copyfileobj(reader,writer)
            dest.chmod(info.mode & 0o777)
    def index():
        return {p.relative_to(tree):sha(p) for p in tree.rglob("*") if p.is_file()}
    before = index()
    overlay = fixture.FixtureOverlay(tree)
    fixture.owner_registration(overlay)
    overlay.edit("imap_od7_fixed_owners","struct Plan {\n","pub(super) struct Plan {\n")
    overlay.edit("imap_od7_fixed_owners","fn plan_contract(\n","pub(super) fn plan_contract(\n")
    anchor = '#[path = "imap_od7_ax42_cpu.rs"]'
    overlay.edit("imap_od7_ax42",anchor,'#[path = "c1_export.rs"]\nmod local_plan_179;\n\n'+anchor)
    for name,value in overlay.outputs.items():
        check(Path(name).parent==SUPPORT,"scope")
        (tree/name).write_bytes(value.encode())
    with tarfile.open(archive) as t:
        placement = json.load(t.extractfile("evidence/plan.json"))["placement"]
        roster = json.load(t.extractfile("evidence/owners-reference.json"))["reference"]["roster"]
    old.copy_new(tree/SUPPORT/"c1_inputs.json",json.dumps(dict(placement=placement,roster=roster)).encode())
    old.copy_new(tree/SUPPORT/"c1_export.rs",(HERE/"c1_export.rs").read_bytes())
    rtt = SUPPORT/"imap_od7_rtt.rs"
    check(sha(tree/rtt)==sha(ROOT/rtt),"R9 contract drift")
    with (tree/rtt).open("ab") as f:
        f.write(b"\n"+(HERE/"r9_vectors.rs").read_bytes())
    after = index()
    changed = {str(p):h for p,h in after.items() if before.get(p)!=h}
    check(len(changed)==5 and all(Path(n).parent==SUPPORT for n in changed),"test overlay")
    (out/"assembly.json").write_text(json.dumps(dict(source_sha256=SEAL, placement_sha256=PRIOR,
        original_files=len(before), changed_test_files=changed, delivered_build=False,
        member_rtt_qualified=False, issued_gets=0, execution_authorized=False),indent=2,sort_keys=True)+"\n")
    print("sealed inputs",len(before),"files, changes in isolated tests only",len(changed),flush=True)


def build(out):
    check(sys.platform=="linux" and os.geteuid()!=0,"non-root Linux only")
    check(out.is_relative_to(ROOT/"target/od7-pipeline-075/section-179/c1"),"output location")
    out.mkdir()
    with tempfile.TemporaryDirectory(prefix="od7-179-") as raw:
        temp = Path(raw).resolve()
        source = temp/"src"
        assemble(source,out)
        export = out/"export"
        export.mkdir()
        env = {k:v for k,v in os.environ.items() if not k.startswith(("HC_", "HYDRACACHE_", "OD7_"))}
        env.update(PATH=str(Path.home()/".cargo/bin")+":"+env["PATH"], CARGO_NET_OFFLINE="true",
                   CARGO_INCREMENTAL="0", CARGO_PROFILE_TEST_DEBUG="0", CARGO_PROFILE_DEV_DEBUG="0",
                   CARGO_BUILD_JOBS="5", CARGO_TARGET_DIR=str(temp/"target"),
                   RUSTUP_TOOLCHAIN="1.94.0", OD7_EXPORT_179=str(export))
        log = out/"build.jsonl"
        with log.open("xb") as f:
            subprocess.run(["cargo","test","--locked","--offline","-p","hydracache-server",
                "--features","od7-read-trace","--test","hc2_daemon_process","--no-run",
                "--message-format=json-render-diagnostics"],cwd=source,env=env,stdout=f,check=True)
        data = [json.loads(s) for s in log.read_text().splitlines()]
        exe, = [Path(row["executable"]) for row in data if row.get("executable")
                and row["target"]["name"]=="hc2_daemon_process"]
        check(exe.is_relative_to(temp/"target"),"test executable")
        catalog = subprocess.check_output([exe,"--list"],env=env,cwd=source).decode()
        names = [s.split(": test")[0] for s in catalog.splitlines() if "::local179_" in s]
        check(len(names)==3 and {n.split("::")[-1] for n in names}==
              {"local179_reject","local179_c1","local179_r9"},"unexpected test selection")
        for name in sorted(names):
            result = subprocess.run([exe,"--exact",name,"--include-ignored","--test-threads=1"],
                env=env,cwd=source,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
            (out/(name.split("::")[-1]+".log")).write_bytes(result.stdout)
            print(result.stdout.decode(),flush=True)
            check(result.returncode==0 and b"1 passed" in result.stdout,name)
        check(len(list(export.iterdir()))==18,"export count")
        sums = {p.name:sha(p) for p in sorted(export.iterdir())}
        (out/"verified.json").write_text(json.dumps(dict(tests=names,executable_sha256=sha(exe),
            contract_export=sums,issued_gets=0,qualification=False),sort_keys=True,indent=2)+"\n")


if __name__ == "__main__":
    build(Path(sys.argv[1]).resolve())
