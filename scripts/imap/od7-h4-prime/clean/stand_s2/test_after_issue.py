"""Replay a post-launch failure using a copy of the first archived calibration only."""
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
from stand_s2 import campaign_s2 as run

def check(work):
    stage = run.SCOPE+'-cal'
    name = 'calibration-b-linux'
    parents = ('coordinator/baseline.json','authority.json','session.txt','calibration-plan.json',
               'calibration-boundary.json','readiness-01','scheduler-control-01','source-'+run.SCOPE,
               'build-'+run.SCOPE,'transfer-'+run.SCOPE,stage)
    with tempfile.TemporaryDirectory(dir=work/'coordinator') as temp:
        dest = Path(temp)/'section-175c'
        for part in parents:
            src = work/part
            if src.is_file():
                (dest/part).parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(src,dest/part)
            else:
                shutil.copytree(src,dest/part,ignore=shutil.ignore_patterns('attempts'))
        (dest/stage/'attempts').mkdir()
        auth = run.read(dest/'authority.json')
        assert run.history(dest,auth)[:2]==('calibration',0)
        def local_copy(*args,**kwargs):
            shutil.copytree(work/stage/'attempts'/name,dest/stage/'attempts'/name,
                            ignore=shutil.ignore_patterns('crosscheck.json','witness.json'))
        with patch.object(run.driver,'run_one',side_effect=local_copy) as no_dispatch, \
             patch.object(run.campaign,'measurement',side_effect=ValueError('independent replay interrupted')):
            try:
                run.campaign.main(dest,'run-cal')
            except ValueError as ex:
                assert str(ex)=='independent replay interrupted'
                print('expected outer failure',ex)
            else:
                raise AssertionError('missing failure')
            assert (dest/'issued'/name/'closed.json').is_file()
            try:
                run.campaign.main(dest,'run-cal')
            except ValueError as ex:
                assert str(ex)=='failed or incomplete attempt',str(ex)
                print('expected history block',ex)
            else:
                raise AssertionError('unexpected continuation')
            assert no_dispatch.call_count==1 and len(list((dest/'issued').iterdir()))==1
    print('PASS: closed refers to export and journal disposal only, never to the independent decision')


if __name__=='__main__':
    check(Path(sys.argv[1]).resolve())
