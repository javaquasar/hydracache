import json
from pathlib import Path
import sys

def analyze(data):
    arms=data['arms']
    summary=[]
    for arm in arms:
        q=arm['scheduler']
        if not q['observed']:
            continue
        def group(which,keys):
            g=q[which]
            def total(field):
                return sum(g[k][field] for k in keys)
            return dict(invol_per_s=total("invol")*1e9/g["ns"], vol_per_s=total("vol")*1e9/g["ns"],
                        runtime_share=total('runtime_ns')/g['ns'], migrations=total('cpu_changes'),
                        wait_ns=total('wait_ns') if q['wait_available'] else None)
        groups={'grid':['0','1','2'],'client':['client'],'other':['other']}
        report={name:{which:group(which,keys) for which in ['all','overlap','no_overlap','slow','rest']}
                for name,keys in groups.items()}
        for name,keys in groups.items():
            for kind in ['overlap','no_overlap']:
                report[name][kind]['bins']=q[kind]['bins']
        summary.append(dict(name=arm['name'],variant=arm['variant'],**report))
    return summary


if __name__ == '__main__':
    d=Path(sys.argv[1])
    print(json.dumps(analyze(json.loads((d/'results.json').read_bytes())), indent=2))
