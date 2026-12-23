"""Independent offline reader for OD-7 §§162–163 T05–T12."""
import argparse
from collections import Counter, defaultdict
from hashlib import file_digest, sha256
import json
from pathlib import Path, PurePosixPath
import re
import tarfile

EVIDENCE = Path('target/od7-pipeline-075/section-162/runs')
DOCS = Path('docs/testing/imap/0.75')
BLOCK = re.compile(r'evidence/block-(\d{3})\.json')
TRACE = re.compile(r'raw/member-([012])/od7-read-trace\.tsv')
CALL = {b'hc2_dispatch', b'hc2_dispatch_done', b'h2_get_read_index_context',
        b'hc2_reply_enqueued', b'hc2_reply_grpc_poll'}
INDEX = {b'begin', b'read_state', b'applied', b'index_done'}
NETWORK = {b'step', b'send_started', b'send_finished', b'send_cancelled'}
MESSAGES = {b'MsgReadIndex', b'MsgReadIndexResp', b'MsgHeartbeat', b'MsgHeartbeatResponse'}


def need(ok, explanation):
    if not ok:
        raise ValueError(explanation)


def verify_manifest(manifest, files, count):
    expected = {}
    for line in manifest.decode().splitlines():
        digest, name = line.split('  ', 1)
        need(name not in expected and re.fullmatch('[a-f0-9]{64}', digest), 'inner manifest row')
        expected[name] = digest
    need(expected == files and len(files) + 1 == count, 'inner manifest inventory or digest')


def unpack(path, receipt, registered):
    with path.open('rb') as f:
        digest = file_digest(f, 'sha256').hexdigest()
    need(path.stat().st_size == receipt['bytes'] == registered['bytes']
         and digest == receipt['sha256'] == registered['sha256'], 'outer archive digest or size')
    for key in ('build', 'native_exit', 'runner_sha256', 'shape', 'tag'):
        need(receipt['receipt'][key] == registered[key], 'receipt identity: ' + key)
    need(receipt['receipt']['exit_code'] == registered['wrapper_exit'], 'wrapper outcome')
    raw, blocks, digests = {}, {}, {}
    manifest = None
    with tarfile.open(path, 'r|gz') as archive:
        for member in archive:
            if member.isdir():
                continue
            name = member.name
            need(member.isfile() and name not in digests and not PurePosixPath(name).is_absolute()
                 and '..' not in PurePosixPath(name).parts and '\\' not in name, 'unsafe archive path')
            with archive.extractfile(member) as f:
                data = f.read()
            if name == 'SHA256SUMS':
                need(manifest is None, 'duplicate inner manifest')
                manifest = data
                continue
            digests[name] = sha256(data).hexdigest()
            if match := BLOCK.fullmatch(name):
                idx = int(match[1])
                item = json.loads(data)
                need(idx == item['index'], 'block identity')
                blocks[idx] = item
            if match := TRACE.fullmatch(name):
                raw[int(match[1])] = data
    need(manifest is not None, 'missing inner manifest')
    verify_manifest(manifest, digests, receipt['files'])
    need(set(raw) == {0, 1, 2} and sorted(blocks) == list(range(len(blocks))), 'capture coverage')
    return raw, blocks


def decode(raw, slot):
    calls, index, net = defaultdict(dict), defaultdict(dict), defaultdict(lambda: defaultdict(list))
    for line in raw.splitlines():
        time, event, context, *fields = line.split(b'\t')
        if event in CALL:
            need(int(fields[0]) == 75001 + slot, 'wrong stream generation')
            key = (int(fields[0]), int(fields[1]))
            need(event not in calls[key], 'repeated invocation stage')
            calls[key][event] = fields[2] if event == b'h2_get_read_index_context' else int(time)
        elif event in INDEX:
            need(event not in index[context], 'repeated local ReadIndex stage')
            index[context][event] = int(time)
        elif event in NETWORK and fields[0] in MESSAGES:
            # Stage and direction remain distinct. Identical message contexts can repeat.
            net[context][(event, fields[0], fields[1], fields[2])].append(int(time))
    return calls, index, net


def stats(values):
    ordered = sorted(values)
    n = len(ordered)
    return dict(n=n, sum_ns=sum(ordered), negative=sum(x < 0 for x in ordered),
                p50_ns=ordered[(n+1)//2-1] if n else None,
                p99_ns=ordered[(99*n+99)//100-1] if n else None)


def measure(raw_slots, attempts, bindings):
    local = [decode(data, slot) for slot, data in enumerate(raw_slots)]
    role_ids = [set() for _ in range(3)]
    for slot in (0, 1):
        for context, rows in local[slot][1].items():
            if b'begin' in rows:
                for kind, msg, sender, target in local[slot][2].get(context, {}):
                    if (kind, msg) == (b'send_started', b'MsgReadIndex'):
                        role_ids[slot].add(sender)
                        role_ids[2].add(target)
    need(all(len(ids) == 1 for ids in role_ids), 'ambiguous participant identities')
    members = [next(iter(ids)) for ids in role_ids]
    need(len(set(members)) == 3, 'duplicate participant')
    case = []
    for slot, (calls, index, net) in enumerate(local):
        n = len(calls)
        slot_attempts = {i for i, a in attempts.items() if a['owner_slot'] == slot}
        need(n == len(slot_attempts), 'slot total differs from SDK successes')
        normalized = {}
        selected = defaultdict(list)
        measured = defaultdict(list)
        unresolved = Counter()
        used = set()
        intervals = []
        for identity, call in calls.items():
            context = call[b'h2_get_read_index_context']
            need(context not in used, 'reused local proof context')
            used.add(context)
            dispatch, done, enqueued, poll = (call[k] for k in (b'hc2_dispatch',
                b'hc2_dispatch_done', b'hc2_reply_enqueued', b'hc2_reply_grpc_poll'))
            start, state, applied, complete = (index[context][k] for k in (b'begin',
                b'read_state', b'applied', b'index_done'))
            need(dispatch <= start <= state <= applied <= complete <= done <= enqueued <= poll,
                 'invocation stages out of order')
            intervals.append((dispatch, done))
            values = dict(dispatch_to_done=done-dispatch, dispatch_to_begin=start-dispatch,
                          begin_to_read_state=state-start, state_to_done=done-state,
                          state_to_applied=applied-state, applied_to_index_done=complete-applied,
                          index_done_to_done=done-complete, done_to_enqueued=enqueued-done,
                          enqueued_to_poll=poll-enqueued, done_to_poll=poll-done)
            if slot < 2:
                f, leader = members[slot], members[2]
                outbound = net.get(context, {})
                inbound = local[2][2].get(context, {})
                specifications = {
                    'request_tx': (outbound, (b'send_started', b'MsgReadIndex', f, leader)),
                    'request_step': (inbound, (b'step', b'MsgReadIndex', f, leader)),
                    'response_tx': (inbound, (b'send_started', b'MsgReadIndexResp', leader, f)),
                    'response_step': (outbound, (b'step', b'MsgReadIndexResp', leader, f)),
                }
                points = {}
                for name, (trace, key) in specifications.items():
                    matches = trace.get(key, [])
                    if len(matches) == 1:
                        points[name] = matches[0]
                    else:
                        unresolved[name + ('_missing' if not matches else '_multiple')] += 1
                if 'request_tx' in points:
                    values['begin_to_request_tx'] = points['request_tx']-start
                if set(points) >= {'request_step', 'response_tx'}:
                    values['request_step_to_response_tx'] = points['response_tx']-points['request_step']
                if set(points) >= {'request_tx', 'request_step', 'response_tx'}:
                    next_phase = values['begin_to_request_tx']
                    lead = values['request_step_to_response_tx']
                    if next_phase >= 0 and lead >= 0:
                        values['paired_unattributed'] = state-start-next_phase-lead
                heartbeat = [t for peer in members[:2] for t in inbound.get(
                    (b'send_started', b'MsgHeartbeat', leader, peer), [])]
                if heartbeat and 'response_tx' in points:
                    values['first_heartbeat_tx_to_response_tx'] = points['response_tx']-min(heartbeat)
                if 'response_step' in points:
                    values['state_to_response_step'] = points['response_step']-state
                for terminal in (b'send_finished', b'send_cancelled'):
                    stamps = outbound.get((terminal, b'MsgReadIndex', f, leader), [])
                    if len(stamps) == 1 and 'request_tx' in points:
                        values['request_tx_to_' + terminal.decode()] = stamps[0]-points['request_tx']
            for name, value in values.items():
                measured[name].append(value)
            if bindings is not None:
                sdk_id = bindings[identity]
                need(sdk_id in slot_attempts, 'SDK binding slot mismatch')
                normalized[sdk_id] = values
                if sdk_id < 4059:
                    for name, value in values.items():
                        selected[name].append(value)
        intervals.sort()
        need(all(p[1] <= q[0] for p, q in zip(intervals, intervals[1:])), 'overlapping dispatch')
        if bindings is not None:
            need(set(normalized) == slot_attempts, 'incomplete SDK binding coverage')
        case.append(dict(slot=slot, n=n, unresolved=dict(unresolved),
                         metrics={name: stats(v) for name, v in measured.items()},
                         prefix_4059={name: stats(v) for name, v in selected.items()},
                         rank_values=normalized))
    return case


def check_block(doc):
    m = doc['measurement']
    phase = m['phase']
    attempts = {}
    issues = Counter()
    seen = set()
    for a in phase['attempts']:
        i = a['id']
        need(i not in seen, 'duplicate attempt ID')
        seen.add(i)
        if a['issue'] or a['primary']['issue']:
            issue = (a['issue'] or a['primary']['issue'])['kind']
            issues[issue] += 1
            if issue == 'in_flight_limit':
                need(a['permit_ns'] is None, 'capacity failure admitted')
            continue
        need(a['owner_slot'] == a['endpoint_slot'], 'SDK route differs')
        need(0 <= a['scheduled_ns'] <= a['primary']['start_ns'] < a['primary']['reply_ns']
             <= phase['elapsed_ns'], 'SDK time order')
        need((a['scheduled_ns'] < 1_000_000_000) == (i < 1746), 'first-second scheduled IDs')
        attempts[i] = a
    need(seen == set(range(len(seen))), 'attempt IDs have holes')
    population = sorted((a['primary']['reply_ns']-a['scheduled_ns'], i) for i,a in attempts.items() if i < 1746)
    need(len(population)==1746, 'unobserved first-second outcome')
    p99, rank_id = population[1728]
    a = attempts[rank_id]
    first = dict(id=rank_id, latency_ns=p99, slot=a['owner_slot'],
                 start_ns=a['primary']['start_ns'], reply_ns=a['primary']['reply_ns'],
                 n=len(population))
    ident = m.get('request_identities') or m.get('transport')
    bindings = None
    if ident:
        need(ident['repeated_stages'] == 0, 'duplicate SDK stages')
        bindings = {(r['generation'],r['correlation']):r['id'] for r in ident['rows']}
        need(len(bindings) == len(ident['rows']) == len(attempts), 'invalid SDK identity inventory')
        need(set(bindings.values())==set(attempts), 'SDK bindings do not match success IDs')
        need(all(g==75001+attempts[i]['owner_slot'] for (g,_),i in bindings.items()), 'wrong SDK generation')
    return attempts, bindings, dict(first_second_p99=first, issues=dict(issues), success=len(attempts),
         passed=doc['passed'], arm=doc['arm'], marked=doc['marked'],
         elapsed_ns=phase['elapsed_ns'], window_end_ns=m['window_end_ns'],
         absent=phase['planned']-len(seen), binding_count=len(bindings) if bindings is not None else None)


def analyze(path, reg):
    tag = path.name.removesuffix('.tar.gz')
    receipt = json.loads(path.with_name(tag + '.json').read_bytes())
    raw, docs = unpack(path, receipt, reg)
    offsets = [0,0,0]
    blocks = {}
    cohort = {}
    print(f'{tag} archive verified',flush=True)
    for idx, doc in sorted(docs.items()):
        attempts, bindings, block = check_block(doc)
        cohort[idx] = {i:(a['scheduled_ns'],a['owner_slot']) for i,a in attempts.items() if i < 4059}
        if doc['marked']:
            marks = doc['server_marks']
            need(marks['errors']==[] and len(marks['receipts'])==3, 'server capture failure')
            ends = [r['total_file_bytes'] for r in marks['receipts']]
            need(all(a < b <= len(raw[j]) for j,(a,b) in enumerate(zip(offsets,ends))), 'receipt prefix range')
            need(all(not r['dropped'] for r in marks['receipts']), 'dropped server marks')
            parsed = [raw[j][a:b] for j,(a,b) in enumerate(zip(offsets, ends))]
            need(all(t.endswith(b'\n') for t in parsed), 'truncated trace row')
            offsets = ends
            block['slots'] = measure(parsed, attempts, bindings)
            rank = block['first_second_p99']['id']
            for slot in block['slots']:
                record = slot.pop('rank_values')
                if rank in record:
                    block['first_second_p99']['server'] = record[rank]
        blocks[idx] = block
        print(f'{tag}/{idx} PASS',flush=True)
    need(offsets == [len(raw[i]) for i in range(3)], 'unexamined raw trace suffix')
    if tag == 't12-server-legacy':
        need(all(cohort[i]==cohort[6] for i in (0,3,5)), 'T12 prefix schedule differs')
        bad = blocks[6]
        need(bad['issues']=={'in_flight_limit':1} and bad['binding_count'] is None and bad['success']==4059,
             'T12 censored stop changed')
    return dict(sha256=receipt['sha256'], mode=receipt['receipt']['mode'], mask=receipt['receipt']['mask'],
                blocks=blocks, exit_code=receipt['receipt']['exit_code'])


def compare_t12(actual):
    docs = DOCS / 'od7-local-163'
    pins = json.loads((docs/'checks.json').read_bytes())
    data = (docs/'service.json').read_bytes()
    need(sha256(data).hexdigest()==pins['outputs']['service.json'], '§163 service digest')
    old = next(a for a in json.loads(data) if a['tag']=='t12-server-legacy')
    n = 0
    for phase, key in [('server','metrics'),('prior_prefix_4059','prefix_4059')]:
        for old_block in old[phase]:
            new_block = actual['blocks'][old_block['index']]
            for expect, observed in zip(old_block['slots'],new_block['slots']):
                a = observed[key]
                need(a['dispatch_to_done']['n']==expect['n'] and a['begin_to_read_state']['n']==expect['n']
                     and a['dispatch_to_done']['sum_ns']==expect['dispatch_ns']
                     and a['begin_to_read_state']['sum_ns']==expect['dispatch_stages_ns']['begin_to_state'],
                     'T12 independently measured intervals disagree')
                n += 4
    return n


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--only', type=int, choices=range(5,13))
    args = parser.parse_args()
    need(not args.output.exists(), 'output already exists')
    docs = DOCS/'od7-local-162'
    pins = json.loads((docs/'checks.json').read_bytes())
    cases = {a['tag']:a for a in pins['cases']}
    files = sorted(p for p in EVIDENCE.glob('t??-*.tar.gz') if int(p.name[1:3]) in (
        [args.only] if args.only else range(5,13)))
    need(len(files)==(1 if args.only else 8), 'missing archive')
    out = {'archives': {}, 'anchors': {}}
    for path in files:
        tag = path.name.removesuffix('.tar.gz')
        found = analyze(path, cases[tag])
        out['archives'][tag] = found
        if tag=='t12-server-legacy':
            out['anchors']['t12_equalities'] = compare_t12(found)
    with args.output.open('x',encoding='utf8',newline='\n') as f:
        json.dump(out,f,sort_keys=True,indent=2)
        f.write('\n')
    print('PASS',len(files),'archives',sum(len(r['blocks']) for r in out['archives'].values()),'blocks',
          out['anchors'],flush=True)


if __name__ == '__main__':
    main()
