import csv
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from microgrid import CSV_COLUMNS, read_profile

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / 'examples/import_profile/synthetic_half_hour.csv'


def cli(*args):
    return subprocess.run([sys.executable, str(ROOT / 'microgrid.py'), *map(str,args)],
                          capture_output=True, text=True, timeout=30)


class ProfileTests(unittest.TestCase):
    def test_real_cli_half_hour_cost_emissions_and_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'out'
            result = cli('--input-csv', EXAMPLE, '--interval-minutes', 30, '--output', out)
            self.assertEqual(result.returncode, 0, result.stderr)
            summary = json.loads((out/'summary.json').read_text())
            # Independent arithmetic: 2*.2 + 3*.4 + 1*.1 = 1.7,
            # solar-only uses 2,2,0 kWh = 1.2 EUR and 0.6 kgCO2e.
            self.assertAlmostEqual(summary['grid_only']['metrics']['grid_bill_eur'], 1.7)
            self.assertAlmostEqual(summary['grid_only']['metrics']['operational_grid_kgco2e'], 1.1)
            self.assertAlmostEqual(summary['solar_only']['metrics']['grid_bill_eur'], 1.2)
            self.assertAlmostEqual(summary['solar_only']['metrics']['operational_grid_kgco2e'], 0.6)
            for scenario in ('solar_battery_cost', 'solar_battery_carbon'):
                data = summary[scenario]['dispatch']
                self.assertAlmostEqual(data['soc'][-1], 5)
                self.assertLessEqual(max(data['charge']), 2 + 1e-8)
                self.assertLessEqual(max(data['discharge']), 2 + 1e-8)
                self.assertLess(summary[scenario]['metrics']['maximum_equality_residual'], 1e-8)
            with (out/'dispatch.csv').open(newline='') as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 12)
            first = rows[:3]
            self.assertEqual([r['timestamp_utc'] for r in first],
                             ['2026-01-01T00:00:00Z','2026-01-01T00:30:00Z','2026-01-01T01:00:00Z'])
            self.assertEqual([float(r['price_eur_per_kwh']) for r in first], [.2,.4,.1])
            profile = json.loads((out/'profile.json').read_text())
            self.assertEqual(profile['input_sha256'], hashlib.sha256(EXAMPLE.read_bytes()).hexdigest())
            self.assertEqual(profile['interval_minutes'], 30)
            self.assertEqual(profile['interval_count'], 3)
            self.assertEqual(profile['source_kind'], 'user_provided_csv')

            result = cli('--output', out)
            self.assertEqual(result.returncode, 0, result.stderr)
            profile = json.loads((out/'profile.json').read_text())
            self.assertEqual(profile['source_kind'], 'synthetic_day')
            self.assertIsNone(profile['input_sha256'])
            with (out/'dispatch.csv').open(newline='') as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 96)
            self.assertEqual(rows[0]['hour'], '0')
            self.assertNotIn('timestamp_utc', rows[0])

    def test_rejects_gaps_duplicates_order_ambiguous_times_and_invalid_numbers(self):
        header = ','.join(CSV_COLUMNS)
        first = '2026-01-01T00:00:00Z,2,0,0.2,0.1'
        invalid = {
            'gap': [first,'2026-01-01T01:00:00Z,2,0,0.2,0.1'],
            'duplicate': [first,first],
            'reverse': [first,'2025-12-31T23:30:00Z,2,0,0.2,0.1'],
            'naive': ['2026-01-01T00:00:00,2,0,0.2,0.1'],
            'offset': ['2026-01-01T00:00:00+01:00,2,0,0.2,0.1'],
            'negative': ['2026-01-01T00:00:00Z,2,0,-0.2,0.1'],
            'nan': ['2026-01-01T00:00:00Z,NaN,0,0.2,0.1'],
            'infinity': ['2026-01-01T00:00:00Z,inf,0,0.2,0.1'],
            'missing': ['2026-01-01T00:00:00Z,2,0,0.2'],
            'blank': ['2026-01-01T00:00:00Z,,0,0.2,0.1'],
            'empty': [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'profile.csv'
            for name, rows in invalid.items():
                with self.subTest(name=name):
                    path.write_text('\n'.join([header, *rows])+'\n', encoding='utf-8')
                    with self.assertRaises(ValueError):
                        read_profile(path, 30)

    def test_bom_and_single_declared_interval_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'profile.csv'
            path.write_text(','.join(CSV_COLUMNS)+'\n2026-01-01T00:00:00Z,2,0,0.2,0.1\n', encoding='utf-8-sig')
            inputs, times, digest = read_profile(path, 15)
            self.assertEqual(times, ['2026-01-01T00:00:00Z'])
            self.assertEqual(inputs[0].tolist(), [2])
            self.assertEqual(digest, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_cli_errors_do_not_create_output_or_overwrite_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out = base/'new'
            for args in (['--input-csv', EXAMPLE], ['--interval-minutes', 30],
                         ['--input-csv', EXAMPLE, '--interval-minutes', 0]):
                with self.subTest(args=args):
                    result = cli(*args, '--output', out)
                    self.assertEqual(result.returncode, 2)
                    self.assertFalse(out.exists())
                    self.assertNotIn('Traceback', result.stderr)
            bad = base/'bad.csv'
            bad.write_text('wrong,header\n')
            result = cli('--input-csv', bad, '--interval-minutes', 30, '--output', out)
            self.assertEqual(result.returncode, 2)
            self.assertFalse(out.exists())
            source = base/'dispatch.csv'
            source.write_bytes(EXAMPLE.read_bytes())
            result = cli('--input-csv', source, '--interval-minutes', 30, '--output', base)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(source.read_bytes(), EXAMPLE.read_bytes())

if __name__ == '__main__':
    unittest.main()
