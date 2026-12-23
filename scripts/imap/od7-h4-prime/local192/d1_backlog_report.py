"""Condense the saved per-process reconstruction without reweighting arms."""
import argparse
import json
from pathlib import Path
from statistics import median


def paced(arms):
    def total(key):
        return sum(a[key] for a in arms)
    result = {key:total(key) for key in ('tail','ranked_tail_lag_majority',
              'ranked_tail_inherited_majority','ranked_tail_fresh_majority','ranked_tail_only_fresh_lag')}
    result['sensitivity']={}
    for k in ('1','4','16'):
        rows=[a['sensitivity'][k] for a in arms]
        res={key:sum(r[key] for r in rows) for key in ('episodes','single_row','tail_in_single_row',
             'tail_in_episodes','tail_in_recovery_without_further_threshold_residual',
             'tail_with_inherited_at_threshold','top_three_tail_episode_count','censored')}
        peaks=[r['peak_episode'] for r in rows if r['peak_episode']]
        recoveries=[p for p in peaks if p['observed_recovery']]
        res.update(max_episode_length=max(r['max_episode_length'] for r in rows),
                   recoveries_observed=len(recoveries), peaks=len(peaks),
                   median_peak_recovery_rows=median(p['recovery_rows'] for p in recoveries),
                   maximum_peak_recovery_rows=max(p['recovery_rows'] for p in recoveries),
                   median_peak_recovery_ns=median(p['recovery_ns'] for p in recoveries),
                   maximum_peak_recovery_ns=max(p['recovery_ns'] for p in recoveries))
        result['sensitivity'][k]=res
    arm=max(arms,key=lambda a:a['lag_ns']['maximum'])
    result['worst']={key:arm[key] for key in ('path','pid','rate','lag_ns','step_ns','p99_ns')}
    result['worst']['peak_episode_4_steps']=arm['sensitivity']['4']['peak_episode']
    return result


def closed(arms):
    result={str(k):{
        field:sum(a['gap_context'][str(k)][field] for a in arms)
        for field in ('gaps','ranked_tail_preceded_by_gap','non_tail_preceded_by_gap')
    } for k in (5000,10000,50000)}
    clusters=[a['dispatch_clusters'] for a in arms]
    steps=[c['following_rows'] for c in clusters if c['following_rows'] is not None]
    result.update(tail=sum(a['tail'] for a in arms),
                  singleton=sum(c['singleton'] for c in clusters),
                  longest_tail_cluster=max(c['maximum_rows'] for c in clusters),
                  recovered_after_peak=len(steps), median_rows_to_outside_tail=median(steps),
                  maximum_rows_to_outside_tail=max(steps), peak=max(clusters,key=lambda c:c['peak_ns']),
                  p99_between_calls_range_ns=[min(a['between_calls_ns']['p99'] for a in arms),
                                              max(a['between_calls_ns']['p99'] for a in arms)])
    return result


def summarize(arms):
    results={}
    for group in ('aa','ab','calibration','ABBA','BAAB'):
        for is_paced in (True,False):
            subset=[a for a in arms if a['group']==group and bool(a['rate'])==is_paced]
            if subset:
                stats=paced(subset) if is_paced else closed(subset)
                stats.update(processes=len(subset), rows=sum(a['count'] for a in subset))
                results[group+('/paced' if is_paced else '/C1')]=stats
    results['selected_controls']={}
    for group in ('ABBA','BAAB'):
        for profile in ('128-util_50','4096-inflight_1','4096-util_80'):
            for kind in ('placement','observer'):
                key=f'{group}/{profile}/{kind}'
                controls=[a for a in arms if a['group']==group and f'/{profile}/{kind}/' in a['path']]
                if len(controls)!=4:
                    raise ValueError(f'not a quartet: {key}')
                results['selected_controls'][key]=[{
                    field:a[field] for field in ('pid','cpu','rate','p99_ns','start_unix_ns','end_unix_ns')
                } | {
                    'ranked_tail_inherited_majority':a.get('ranked_tail_inherited_majority'),
                    'longest_4_step_episode_rows':a.get('sensitivity',{}).get('4',{}).get('max_episode_length')
                } for a in controls]
    return results


if __name__ == '__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('input',type=Path)
    opt=cli.parse_args()
    print(json.dumps(summarize(json.loads(opt.input.read_bytes())['arms']),indent=2))

