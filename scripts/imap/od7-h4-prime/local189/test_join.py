"""Recheck immutable input sets, including missing and swapped receipts."""
from pathlib import Path
import tempfile
import unittest

from join import inventory, sealed


class SourceBinding(unittest.TestCase):
    def test_each_binding_is_mandatory(self):
        names = ('grid.json', 'results/2-0.json', 'commands/2.json', 'native-after.json',
                 'i5-native/128-saturation-1/level.json', 'i5-native/4096-saturation.json',
                 'i5-native/128-util_50/plan.json', 'i5-native/128-util_50/phase.json',
                 'i5-native/128-util_50/preload.json', 'read-128-util_50-off/phase.json',
                 'read-128-util_50-on/phase.json', 'reserve.csv', 'machine.txt', 'net-start.txt',
                 'net-end.txt', 'build.txt', 'd1/128-util_50.json.gz', 'd1/build/build.json',
                 'fsync/fsync.json', 'fsync/samples.csv')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in names:
                file = root/name
                file.parent.mkdir(exist_ok=True, parents=True)
                file.write_bytes(name.encode())
            roots = dict(run=root)
            frozen = inventory(roots)
            sealed(roots, frozen)
            for name in names:
                with self.subTest(name=name):
                    file = root/name
                    file.unlink()
                    with self.assertRaisesRegex(ValueError, 'incomplete'):
                        sealed(roots, frozen)
                    file.write_bytes(b'substitution')
                    with self.assertRaisesRegex(ValueError, 'substituted'):
                        sealed(roots, frozen)
                    file.write_bytes(name.encode())
            sealed(roots, frozen)


if __name__ == '__main__':
    unittest.main()
