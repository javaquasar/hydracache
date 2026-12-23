"""§180. Independently join server frames and client reads in the short §161 D/C1."""
import bisect
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path
import sys
from controls import need, open_part, raw_files, counter_rows, table, write, digest

ATTEMPT = "wire-d-c1-both-1-i"


def shape(frames, ends, lo, hi):
    """Plaintext offsets are half-open. A complete read may contain multiple frames."""
    begin=bisect.bisect_right(ends,lo)
    end=bisect.bisect_left(ends,hi)+1
    need(0<=lo<hi and begin<end<=len(ends),"read beyond retained frames")
    touched=frames[begin:end]
    updates=[x for x in touched if x["ty"]==8]
    whole=(0 if begin==0 else ends[begin-1])==lo and ends[end-1]==hi
    if not updates:
        tag="no_window_update"
    elif not whole:
        tag="partial_frame"
    elif len(updates)!=len(touched):
        tag="mixed_frames"
    elif not all(x["length"]==4 and x["window_increment_nonzero"] is True for x in updates):
        tag="invalid_window_update"
    else:
        tag="eligible"
    return tag,whole,range(begin+1,end+1)


def unique(index,key,value):
    need(key not in index,"duplicate evidence key")
    index[key]=value


def cursor(position, event):
    lo,n,previous=position
    need(event["read_number"]==n+1 and event["plain_lo"]==lo and
         event["plain_hi"]>lo and previous<=event["poll_began_ns"]<=
         event["observed_ns"]<=event["mono_ns"],"gap or clock reversal")
    return event["plain_hi"],n+1,event["mono_ns"]


def load():
    with open_part(5) as z:
        prefix,=[p.removesuffix("archive/evidence.tar.gz") for p in z.namelist()
                 if p.endswith(ATTEMPT+"/archive/evidence.tar.gz")]
        raw=z.read(prefix+"archive/evidence.tar.gz")
        index=z.read(prefix+"observer-replay/windows.jsonl.gz")
        prior=[json.loads(line) for line in gzip.decompress(index).splitlines()]
        return raw_files(raw,True),prior,dict(archive_sha256=digest(raw),index_sha256=digest(index))


def audit(data,prior,origin,out):
    out.mkdir()
    run=json.loads(data["evidence/run.json"])
    need((run["quickack_variant"],run["order"],run["operations_per_block"])==("D","ABBA",1024),
         "short D/C1 fixture")
    ports=json.loads(data["diag/ports.json"])["public"]
    need(len(ports)==len(set(ports))==3,"public slot set")
    ledgers=[[json.loads(line) for line in raw.splitlines()] for path,raw in data.items()
             if path.startswith("diag/h5-") and path.endswith(".jsonl")]
    need(len(ledgers)==4,"expected four ledgers")
    client,=[a for a in ledgers if any(x["event"]=="socket" and x["client"] for x in a)]
    readers={(e["local"],e["peer"]):ports.index(int(e["peer"].rsplit(":",1)[1]))
             for e in client if e["event"]=="socket" and e["client"]}
    need(len(readers)==3 and set(readers.values())==set(range(3)),"client roster")
    servers={}
    for stream in ledgers:
        if stream is client:
            continue
        sock,=[e for e in stream if e["event"]=="socket" and not e["client"]]
        slot=readers[sock["peer"],sock["local"]]
        unique(servers,slot,stream)
    markers={}
    submits={}
    boundaries={}
    for e in client:
        if e["event"]=="submit":
            unique(submits,(e["block"],e["id"]),(e["generation"],e["correlation"]))
        if e["event"] in ("window_boundary","window_read"):
            key=e["block"],readers[e["local"],e["peer"]]
            if e["event"]=="window_boundary":
                unique(boundaries,(*key,e["begin"]),e)
            else:
                markers.setdefault(key,[]).append(e)
    target_index={}
    for b in (1,2):
        m=json.loads(data[f"evidence/block-{b:03}.json"])["measurement"]
        named=[(row["id"],row["owner_slot"]) for row in m["phase"]["attempts"]]
        owners=dict(named)
        need(len(named)==len(owners)==1024 and set(owners)==set(range(1024)),"GET roster")
        counters=counter_rows(run,b,"B",json.loads(data[f"evidence/quickack-block-{b:03}-measurement.json"]),
                              Counter(owners.values()))
        need(all(c["window_update_attempts"]==c["window_update_skipped"]==0 for c in counters),
             "unexpected WU counters")
        for r in m["transport"]["rows"]:
            identity=r["generation"],r["correlation"]
            need(identity==submits[b,r["id"]] and r["generation"]==75001+owners[r["id"]],
                 "GET identity or generation")
            unique(target_index,identity,(b,r["id"],owners[r["id"]]))
    need(len(target_index)==len(submits)==2048 and len(boundaries)==12 and len(markers)==6,
         "marked coverage")
    old={}
    for w in prior:
        unique(old,(w["block"],w["physical_slot"],w["read_number"]),w)
    rows=[]
    segments=[]
    update_origins=[]
    all_links=defaultdict(list)
    for slot,events in sorted(servers.items()):
        frames=[x for x in events if x["event"]=="frame"]
        ends=[]
        for i,e in enumerate(frames,1):
            need(e["frame"]==i and e["plain_hi"]==(ends[-1] if ends else 0)+9+e["length"],
                 "frame numbering or plaintext gap")
            ends.append(e["plain_hi"])
            if e["ty"]==8:
                update_origins.append(dict(slot=slot,frame=i,plain_hi=e["plain_hi"],
                    before_marked=all(e["plain_hi"]<=boundaries[b,slot,True]["plain_hi"] for b in (1,2)),
                    valid=e["length"]==4 and e.get("window_increment_nonzero") is True))
        reverse=defaultdict(set)
        replies={}
        for msg in (e for e in events if e["event"]=="message" and e["target"]):
            ident=msg["identity"]["generation"],msg["identity"]["correlation"]
            if ident not in target_index:
                continue
            b,op,source=target_index[ident]
            need(slot==source and 1<=msg["first_frame"]<=msg["last_frame"]<=len(frames),"foreign reply")
            unique(replies,(b,op),ident)
            for i in range(msg["first_frame"],msg["last_frame"]+1):
                reverse[i].add((b,op))
        for b in (1,2):
            first=boundaries[b,slot,True]
            last=boundaries[b,slot,False]
            pos=first["plain_hi"],first["reads"],first["mono_ns"]
            for x in markers[b,slot]:
                pos=cursor(pos,x)
                tag,whole,touch=shape(frames,ends,x["plain_lo"],x["plain_hi"])
                ids=sorted(set().union(*(reverse[j] for j in touch)))
                need(ids and all(k[0]==b for k in ids),"read cannot be mapped to target responses")
                for key in ids:
                    all_links[key].append(x["read_number"])
                before=old.pop((b,slot,x["read_number"]))
                need((before["independent_read_shape"],before["consumed_frame_ordinals"])==(tag,list(touch))
                     and before["plain_lo"]==x["plain_lo"] and before["plain_hi"]==x["plain_hi"]
                     and before["observed_ns"]==x["observed_ns"],"observer replay disagreement")
                need(tag=="no_window_update" and x["call"] is None and x["standalone"] is False
                     and x["skipped"]==0, "unexpected update eligibility")
                rows.append(dict(block=b,slot=slot,read=x["read_number"],lo=x["plain_lo"],hi=x["plain_hi"],
                    first_frame=touch[0],last_frame=touch[-1],whole_frames=whole,shape=tag,
                    overlapping_response_ids="|".join(str(k[1]) for k in ids),wu_to_get=False))
            need(pos[:2]==(last["plain_hi"],last["reads"]) and pos[2]<=last["mono_ns"],
                 "incomplete read cursor")
            segments.append(dict(block=b,slot=slot,first=first["reads"]+1,last=last["reads"],
                                 reads=len(markers[b,slot]),lo=first["plain_hi"],hi=last["plain_hi"]))
        need(set(replies)=={(b,op) for b,op,s in target_index.values() if s==slot},"reply coverage")
    need(not old and set(all_links)==set(submits),"unmatched receipt")
    need(len(update_origins)==3 and all(r["before_marked"] and r["valid"] for r in update_origins),
         "unexpected server WU outside roster")
    table(out/"read-index.csv",rows)
    table(out/"responses.csv",[dict(block=b,id=op,generation=submits[b,op][0],correlation=submits[b,op][1],
         reads="|".join(map(str,seq))) for (b,op),seq in sorted(all_links.items())])
    table(out/"windows.csv",segments)
    table(out/"early-updates.csv",update_origins)
    result=dict(origin,attempt=ATTEMPT,scope="short D/C1 instrumented control, marked measurements only",
        gets=len(all_links),read_events=len(rows),whole_frame_reads=sum(r["whole_frames"] for r in rows),
        fragmented_reads=sum(not r["whole_frames"] for r in rows),
        response_read_counts=dict(Counter(len(x) for x in all_links.values())),
        early_updates=len(update_origins),window_update_in_read=0,eligible=0,calls=0,
        linked_update_gets=0,mechanism_qualified=False,qualification=False)
    write(out/"result.json",result)
    print(result)


if __name__=="__main__":
    audit(*load(),Path(sys.argv[1]))
