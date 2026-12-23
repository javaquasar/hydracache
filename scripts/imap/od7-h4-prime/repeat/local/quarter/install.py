"""Install the §172 quarter-rate harness in one owned disposable source tree."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile


WORK = Path("/var/tmp/hydracache-od7-172-20261217")
MARKER = "hc172-20261217"
FIXTURE = Path("crates/hydracache-server/tests/support/imap_od7_ax42.rs")
INPUTS = {
    "obs01": "45f0a09c02d90492edda66ccde8006f25eeab552889382d2324cac4939416399",
    "obs02": "6f438b6b21f8f4755c566779b4e0fbe136725438c04cb1de9b820603d6ffcc9c",
}
PROFILE_GUARD = """
    assert_eq!(
        std::env::var("HC_OD7_RATE_PERCENT").as_deref(),
        Ok("25"),
        "expected the registered 25 percent fixture profile",
    );
    assert!(
        cfg.kind == Kind::OwnerGet
            && cfg.stage == Stage::Aa
            && cfg.quickack_variant == Some(Variant::E)
            && cfg.observation_sensors == Some(Sensors::Off)
            && cfg.arm_a.generator == Generator::Linux
            && cfg.arm_b.generator == Generator::Linux
            && !cfg.arm_a.marked
            && !cfg.arm_b.marked
            && matches!(cfg.order.as_str(), "ABBABAAB" | "BAABABBA")
            && (cfg.operations_per_block, cfg.warmup_operations) == (FULL_COUNT, SHORT_COUNT),
        "expected a full local E/Linux control with the original sensors off",
    );
"""
TERM_CHECK = """
            let before_preload = admission
                .check("before-preload", &fixture.cluster, &registered)
                .await?;
            // Admission already compared the live leader and owner map in all
            // three views and saved the agreement to owners-before-preload.json.
            let expected_term = 1;
            let observed_term = before_preload.leader.term;
            write_json(
                &output.join("quarter-authority.json"),
                &json!({
                    "expected_leader": 2,
                    "expected_term": expected_term,
                    "observed_term": observed_term,
                    "passed": observed_term == expected_term,
                }),
            )?;
            if observed_term != expected_term {
                return Err("quarter-rate diagnostic expected stable election term 1".into());
            }"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def transform(source):
    edits = (
        (
            "const RATE: f64 = 1_745.185_762_579_507;",
            "const RATE: f64 = 1_745.185_762_579_507 / 4.0;",
        ),
        (
            '            admission\n                .check("before-preload", &fixture.cluster, &registered)\n                .await?;',
            TERM_CHECK.strip("\n"),
        ),
        (
            '    cfg.validate().expect("local loopback preflight");',
            '    cfg.validate().expect("local loopback preflight");\n' + PROFILE_GUARD.strip("\n"),
        ),
        (
            '"tcp_wire":null, "qualification":false, "local_experiment":162',
            '"tcp_wire":null, "qualification":false, "local_experiment":172, "rate_percent":25',
        ),
        (
            '"private_roots_retained":cfg.network.isolated()\n    });',
            '"private_roots_retained":cfg.network.isolated(),"rate_percent":25\n    });',
        ),
    )
    for before, after in edits:
        if source.count(before) != 1:
            raise ValueError(f"expected exactly one fixture marker {before!r}")
        source = source.replace(before, after)
    return source


def install(source, build):
    source = source.resolve(strict=True)
    owner = WORK / "owned-172"
    if (
        build not in INPUTS
        or source != WORK / build / "src"
        or not owner.is_file()
        or owner.is_symlink()
        or owner.read_text(encoding="utf-8").strip() != MARKER
        or (source / ".git").exists()
    ):
        raise ValueError("use the owned disposable §172 source tree for the selected build")
    target = source / FIXTURE
    if not target.is_file() or target.resolve() != target:
        raise ValueError("expected an ordinary fixture in the owned source copy")
    original = target.read_bytes()
    if digest(original) != INPUTS[build]:
        raise ValueError("fixture differs from the pinned §170 source")
    updated = transform(original.decode("utf-8")).encode("utf-8")
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        replacement = Path(temp) / target.name
        replacement.write_bytes(updated)
        replacement.chmod(target.stat().st_mode & 0o777)
        replacement.replace(target)
    return {
        "build": build,
        "file": FIXTURE.as_posix(),
        "input_sha256": digest(original),
        "output_sha256": digest(updated),
        "rate_percent": 25,
        "expected_leader": 2,
        "expected_term": 1,
    }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("--build", required=True, choices=INPUTS)
    args = cli.parse_args()
    print(json.dumps(install(args.source, args.build), sort_keys=True))
