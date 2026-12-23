"""Link one P position to raw three-slot TSV slices and native close CPU receipts.

No network path. The usual pair reader must also check timing, process and SDK
receipts. This companion does not issue GETs or grant admission.
"""
import archive_check as ac
from archive_replay import need, identity, EXPORTED
from p_protocol import normalize_close, exact, validate_close, positive, ack


def capture_size(row):
    need(row["profile"]=="P" and row["generator"] in ack.PER_BLOCK and
         row["stage"] in ("P-short","P-full"), "not a P capture")
    short=row["stage"]=="P-short"
    size=1024 if short else ack.PER_BLOCK[row["generator"]]
    need(row["order"] in (("ABBA",) if short else ("ABBABAAB","BAABABBA")), "P sequence")
    exact([row["n_each_arm"],row["samples_per_block"]],[size*(2 if short else 4),size],"P size")
    return size


def native_capture(run, row, blocks, readings, streams):
    """streams contains the *final*, unmodified TSV byte sequence per member."""
    need(len(streams)==3 and all(type(x) is bytes for x in streams), "three raw member streams")
    offsets = [0]*3
    epoch, joined = 0, 0
    epochs, seen, closes = set(), set(), []
    pair = ac.previous.private_readers()[0]
    size = capture_size(row)
    for index,(arm,block,reading) in enumerate(zip(row["order"],blocks,readings,strict=True)):
        need(arm in ("A","B"), "P arm")
        exact([block["index"],block["arm"]],[index,arm],"P order")
        snap = normalize_close(run,block,reading)
        epoch += 2 if arm=="B" else 1
        exact(snap["epoch"],epoch,"skipped gate")
        closes.append(snap)
        phase = block["measurement"]
        if arm=="A":
            exact(block["server_off"]["Ok"]["expected_total_file_bytes"],offsets,"OFF drift")
            need(phase["transport"] is None, "OFF has SDK observer")
            continue
        data = identity(phase,size)
        need(data["sdk"],"P requires both sensors")
        proof = block["server_marks"]
        need(proof["scope"]=="process_relative_monotonic_ns", "server clock")
        exported = []
        for slot, receipt in enumerate(proof["receipts"]):
            end = receipt["total_file_bytes"]
            need(positive(end) and offsets[slot]<end<=len(streams[slot]), "TSV length")
            payload = streams[slot][offsets[slot]:end]
            need(payload.count(b"\n")==receipt["written"], "raw row count")
            for line in payload.decode("ascii").splitlines(keepends=True):
                event = ac.parse(line,slot)
                if event["event"] in EXPORTED:
                    exported.append(event)
            offsets[slot] = end
        exact(exported,proof["rows"],"projection differs from native TSV")
        result = ac.join(pair,exported,proof["receipts"],epoch,data,epochs,seen,
                         f"block {index}",size)
        joined += result["joined"]
    exact(offsets,list(map(len,streams)),"unclaimed suffix")
    validate_close(closes,row)
    exact(joined,row["n_each_arm"],"missing linked GET")
    return dict(joined=joined,close=closes,bytes_by_slot=offsets)
