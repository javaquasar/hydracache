"""Cross-check both §175a replays and expose send, receiver step and leader observation separately."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path

from analyze import extract, rows_csv
from experiment import need, read, save, sha


def timeline(tag, raw, trace):
    files = extract(raw)
    events = [json.loads(line) for i in range(3)
              for line in files[f'startup/member-{i}.jsonl'].splitlines()]
    slots = {e['data']['local_id']: e['slot'] for e in events if e['event'] == 'state'}
    serving = [e['ns'] for e in events if e['event'] == 'serve_polled_pending']
    need(len(serving) == len(slots) == 3 and max(serving) == trace['ready_ns'], tag + ' readiness')
    rows = []
    for e in sorted(events, key=lambda x: (x['ns'], x['slot'], x['seq'])):
        data = e['data'] or {}
        v = data.get('vote', data)
        row = dict(tag=tag, relative_ns=e['ns']-max(serving), slot=e['slot'], seq=e['seq'],
                   event=e['event'], point=data.get('point'), tick_index=data.get('index'),
                   role=data.get('role'), term=v.get('term'), leader=slots.get(data.get('leader')),
                   kind=v.get('type'), source=slots.get(v.get('from')), target=slots.get(v.get('to')),
                   reject=v.get('reject'), connect_error=data.get('connect_error'), http=data.get('http_status'))
        rows.append(row)
    return rows


def decision(events, slot):
    tag = events[0]['tag']
    winners = [e for e in events if e['event'] == 'state' and e['role'] == 'leader']
    need(len(winners) == 1 and winners[0]['slot'] == winners[0]['leader'] == slot
         and winners[0]['term'] == 1, tag + ' leader')
    seen = winners[0]['relative_ns']
    responses = [e for e in events if e['kind'] == 'MsgRequestVoteResponse' and e['target'] == slot
                 and not e['reject'] and e['event'] == 'vote_step_return' and e['relative_ns'] < seen]
    need(len(responses) == 1, tag + ' first returning grant')
    voter = responses[0]['source']

    def when(name, kind=None, src=None, dst=None, actor=None, tick=None):
        stamps = [r['relative_ns'] for r in events if r['event'] == name and
                  (kind is None or (r['kind'], r['source'], r['target'], r['term'], r['reject']) ==
                   ('MsgRequest'+kind, src, dst, 1, False)) and
                  (actor is None or actor == r['slot']) and (tick is None or tick == r['tick_index'])]
        need(len(stamps) == 1, tag + ' non-unique event ' + name)
        return stamps[0]

    path = {}
    for kind, a, b in [('Vote', slot, voter), ('VoteResponse', voter, slot)]:
        for name in ['vote_send_submit', 'vote_step_begin', 'vote_step_return']:
            path[kind+'_'+name[5:]+'_ns'] = when(name, kind, a, b)
    path['leader_seen_ns'] = seen
    need(list(path.values()) == sorted(path.values()), tag + ' reversed grant times')
    return dict(tag=tag, leader=slot, voter=voter, campaign_2_ns=when('campaign_begin', actor=2),
                tick9_0_ns=when('tick_call', actor=0, tick=8), **path)


def join(work, primary, secondary, out):
    left, right = read(primary/'outcomes.json'), read(secondary/'replay.json')
    need(left['registration_sha256'] == right['registration_sha256'] == sha(work/'registration.json'),
         'registration')
    with (primary/'ballots.csv').open(encoding='utf8') as f:
        votes = list(csv.DictReader(f))
    need(len(left['rows']) == len(right['rows']) == 22, 'incomplete')
    data, leaders, checked = [], [], []
    totals = {m: Counter() for m in ['p', 's2']}
    for row, test in zip(left['rows'], right['rows'], strict=True):
        tag = row['tag']
        raw = work/'runs'/(tag+'.tar.gz')
        need(all(row[k] == test[k] for k in ('tag','mode','native_exit','pair','record','archive_sha256'))
             and sha(raw) == row['archive_sha256'] and row['admitted'] == test['passed']
             and test['zero_get_blocks'] is True, tag + ' receipt')
        need(row['snapshots'].keys() == test['observations'].keys(), tag + ' snapshots')
        for label, obs in row['snapshots'].items():
            compare = test['observations'][label]
            need((obs['leader'], obs['term'], obs['accepted'], 271) ==
                 (compare['leader'], compare['term'], compare['passed'], compare['matching_pairs']),
                 tag + ' observation ' + label)
        a, b = row['trace'], test['trace']
        checked.append(tag)
        if not row['record']:
            need(a is b is None, tag + ' expected OFF')
            continue
        if row['outcome'] == 'missing_member':
            need(b['no_calls'] and len(a['timeouts']) == 2, tag + ' incomplete group')
            continue
        events = timeline(tag, raw, b)
        data.extend(events)
        requests = [r for r in votes if r['tag'] == tag and not r['kind'].endswith('Response')]
        early = [r for r in votes if r['tag'] == tag and r['before_bind_error'] == 'True']
        req_keys = Counter((r['kind'], int(r['source']), int(r['target']), int(r['term']),
                            int(r['sent_rel_ns'])) for r in requests)
        right_keys = Counter((r['kind'], r['slot'], r['target_slot'], r['term'],
                              r['from_ready_ns']) for r in b['ballots'])
        need(req_keys == right_keys, tag + ' request identities')
        need(Counter((r['kind'], int(r['source']), int(r['target']), int(r['sent_rel_ns']),
                      int(r['returned_rel_ns'])) for r in early) ==
             Counter((r['type'], r['source_slot'], r['target_slot'], r['submit_ns']-b['ready_ns'],
                      r['return_ns']-b['ready_ns']) for r in b['early_connect_failures']),
             tag + ' connection evidence')
        need(b['campaign_ns'] - b['ready_ns'] == a['campaign_rel_ns'] and
             sum(t['pre_ready_calls'] for t in b['timers']) == a['pre_ready_calls'] and
             all(t['calls'] == t['returns'] == 16 for t in b['timers']), tag + ' timer')
        if row['pair'] is None:
            need(test['refusal'] == 'missing_tick_witness', tag + ' control')
            continue
        leader = decision(events, row['snapshots']['initial']['leader'])
        leaders.append(leader)
        need(any(g['kind'] == 'MsgRequestVoteResponse' and g['candidate'] == leader['leader']
                 and g['voter'] == leader['voter'] and g['from_ready_ns'] == leader['VoteResponse_step_return_ns']
                 for g in b['observed_grants']), tag + ' grant match')
        early_requests = [r for r in requests if r['sent_before_ready']=='True']
        count = totals[row['mode']]
        count.update(ordinary=1, admitted=int(row['admitted']), tick_calls=sum(t['calls'] for t in b['timers']),
                     tick_returns=sum(t['returns'] for t in b['timers']),
                     tick_before_T=a['pre_ready_calls'], nonzero_due_by_T=a['nonzero_due_by_ready'],
                     short_gaps=sum(t['short_gaps'] for t in b['timers']),
                     campaigns_before_T=int(a['campaign_rel_ns']<0),
                     leader_observed_before_T=int(leader['leader_seen_ns']<0),
                     prevote_before_T=sum(r['kind']=='MsgRequestPreVote' for r in early_requests),
                     vote_before_T=sum(r['kind']=='MsgRequestVote' for r in early_requests),
                     requests_before_target_ready=a['requests_before_target_ready'],
                     requests_before_target_bind=a['requests_before_target_bind'],
                     errors_request_prebind=a['proven_prebind_errors'],
                     errors_response_prebind=len(early)-a['proven_prebind_errors'],
                     ambiguous_prebind_keys=len(b['ambiguous_early_attempts']),
                     ambiguous_prebind_sends=sum(r['tag']==tag and r['sent_before_target_bind']=='True'
                                                 and r['unique']=='False' for r in votes))
        if row['mode']=='s2':
            need(a['overdue_at_release'] == a['ambiguous_at_release'] == 0, tag + ' timer debt')
            count.update(nonzero_debt_at_release=0, ambiguous_at_release=0)
    need(len(set(checked)) == 22 and len(leaders) == 16, 'matrix')
    out.mkdir(parents=True, exist_ok=False)
    rows_csv(out/'events.csv', data)
    rows_csv(out/'decisions.csv', leaders)
    save(out/'agreement.json', dict(checked=checked, ordinary_recorded=totals, registration=left['registration_sha256'],
                                    primary=sha(primary/'outcomes.json'), secondary=sha(secondary/'replay.json')))
    print('matched',len(checked),'ordinary decisions',len(leaders),json.dumps(totals,sort_keys=True))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('work','primary','secondary','out'):
        parser.add_argument(key, type=Path)
    join(**vars(parser.parse_args()))
