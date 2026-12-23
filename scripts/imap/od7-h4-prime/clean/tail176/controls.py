"""Descriptive cross-checks for §176 with no fitted timestamps in the lag calculation."""
import argparse
from pathlib import Path
import numpy as np
import pandas as pd
from timeline import need, csv_out, nearest


def lag_counts(block, lags):
    # The same operation may occur in multiple pairs. No crossing a measured block boundary.
    selected = block[block.same.eq(0)]
    schedule = selected.scheduled_ns.to_numpy()
    high = selected.sdk_ns.to_numpy() >= 1_200_000
    cumulative = np.r_[0, high.cumsum()]
    results = []
    for lag in lags:
        ref = schedule[high] + lag * 1_000_000
        left = schedule.searchsorted(ref - 2_000_000, side="left")
        right = schedule.searchsorted(ref + 2_000_000, side="right")
        results.append((lag, int((right-left).sum()), int((cumulative[right]-cumulative[left]).sum())))
    return results


def run(directory, out):
    out.mkdir()
    reader = []
    for path in sorted((directory / 'timeline').glob('*-e-linux-*.csv.gz')):
        v = pd.read_csv(path)
        phase = pd.read_csv(directory / 'phase' / path.name)
        need(v[['name','block','id']].equals(phase[['name','block','id']]), "wrong phase labels")
        v['inside'] = (phase.held_block_distance_ns <= 2_000_000).astype(int)
        reader.append(v)
    e = pd.concat(reader, ignore_index=True)
    need(len(e) == 589824, "incomplete E roster")
    periods, adjacency, timing = [], [], []
    for (phase, name, block), frame in e.groupby(['phase', 'name', 'block']):
        common = dict(phase=phase, name=name, block=block)
        for lag, n, hits in lag_counts(frame, [50, 250, 375, 500, 745, 750, 755, 1500, 2250]):
            periods.append(dict(**common, lag_ms=lag, pairs=n, both_slow=hits))
        # Neighbours use fixed planned ID distance. Heads of blocks have no predecessor.
        tail = frame.sdk_tail.eq(1)
        adjacent_same = pd.Series(False, index=frame.index)
        adjacent_other = adjacent_same.copy()
        for delta in (-1, 1):
            hot = tail.shift(delta, fill_value=False)
            same = frame.owner == frame.owner.shift(delta)
            adjacent_same |= hot & same
            adjacent_other |= hot & ~same
        for label, cond in (('all', frame.same == 0), ('no_active', (frame.same+frame.other) == 0),
                            ('deep_followers', (frame.owner < 2) & (frame.streak >= 5))):
            for event in (0, 1):
                mask = cond & frame.sdk_tail.eq(event)
                adjacency.append(dict(**common, group=label, sdk_tail=event, n=int(mask.sum()),
                    same=int((mask & adjacent_same).sum()), other=int((mask & adjacent_other).sum()),
                    either=int((mask & (adjacent_same | adjacent_other)).sum())))
    lags = pd.DataFrame(periods)
    csv_out(lags, out / 'lag-blocks.csv')
    csv_out(lags.groupby(['phase','lag_ms'], as_index=False)[['pairs','both_slow']].sum(), out / 'lag.csv')
    csv_out(pd.DataFrame(adjacency).groupby(['phase','group','sdk_tail'], as_index=False)
            [['n','same','other','either']].sum(), out / 'adjacent.csv')
    e['group'] = np.select([(e.same == 0) & (e.other == 0), e.same == 0,
                            (e.owner < 2) & (e.streak >= 5)], ['empty', 'other', 'same_deep'], default='same_rest')
    e['level'] = e.streak.clip(upper=5)
    e['role'] = np.where(e.owner < 2, 'follower', 'leader')
    for (phase, role, level), group in e.groupby(['phase', 'role', 'level']):
        timing.append(dict(phase=phase, role=role, level=level, n=len(group),
            sdk_median_ns=nearest(group.sdk_ns, 50), schedule_median_ns=nearest(group.schedule_ns, 50),
            active_same=int(group.same.gt(0).sum()), sdk_tail=int(group.sdk_tail.sum()),
            at_least_two=int(group.same.ge(2).sum()), two_or_more_tail=int(group[group.same >= 2].sdk_tail.sum()),
            inside=int(group.inside.sum()), inside_tail=int(group[group.inside == 1].sdk_tail.sum())))
    csv_out(pd.DataFrame(timing), out / 'steps.csv')
    csv_out(e.groupby(['phase','group','inside'], as_index=False).agg(
        n=('id','size'), sdk_tail=('sdk_tail','sum'), schedule_tail=('schedule_tail','sum')),
        out / 'partition.csv')
    eligible = e[e.same == 0]
    stats = []
    for (phase, label), g in eligible.groupby(['phase','group']):
        tail = g[g.sdk_tail == 1]
        stats.append(dict(phase=phase, group=label, total=len(g), tail=len(tail),
            unique_planned_ids=tail.id.nunique(), distinct_block_ids=len(tail.drop_duplicates(['block','id'])),
            first_block_id=int(tail.id.eq(0).sum()), after_start_same=int(tail.later_same.gt(0).sum()),
            after_start_other=int(tail.later_other.gt(0).sum()),
            after_start_both=int(((tail.later_same > 0) & (tail.later_other > 0)).sum()),
            max_simultaneous_other=int(tail.other.max()), min_pre_ns=int(tail.pre_ns.min()),
            median_pre_ns=nearest(tail.pre_ns,50), max_pre_ns=int(tail.pre_ns.max()),
            median_sdk_ns=nearest(tail.sdk_ns,50)))
    csv_out(pd.DataFrame(stats), out / 'no-same.csv')
    print('independent lag counts', len(lags), 'blocks', len(lags)//9)


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('directory',type=Path)
    cli.add_argument('out',type=Path)
    opt = cli.parse_args()
    run(opt.directory, opt.out)
