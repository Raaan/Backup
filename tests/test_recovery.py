import json
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from unittest import mock

from openpyxl import load_workbook

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'modules/usage'), str(ROOT/'modules/usage/v1_core')]
import generate_reports
import live_ingest
from recovery import accept_small_rollover, coverage_gaps, ensure_schema


class Limits(unittest.TestCase):
    def test_install_and_upgrade_manifest_ships_the_same_gap_module(self):
        import runpy
        files = runpy.run_path(str(ROOT/'scripts/program_files.py'))['program_files']
        for options in ({}, {'mail':True,'renew':True}):
            deployed = {name:data for name,data,_ in files(ROOT, 'fixture-node', **options)}
            for name in ('recovery.py','live_ingest.py','generate_reports.py'):
                source = ROOT/'modules/usage/v1_core'/name
                self.assertEqual(deployed['/opt/la-portal/v1_core/'+name],source.read_bytes())

    def test_either_inclusive_boundary_can_pass_and_both_exceeded_fail(self):
        cap = 10*1024*1024
        cases = [
            (5_000_000_000, cap, True),       # Absolute only; exact limit.
            (5_000_000_000, cap+1, False),    # Neither limit is satisfied.
            (2*cap*1000, cap+1, True),       # Relative only.
            (2*cap*1000, 2*cap, True),       # Relative only; exact limit.
            (2*cap*1000, 2*cap+1, False),    # Neither limit is satisfied.
            (cap*1000, cap, True),           # Exactly both limits.
            (2*cap*1000, -1, False),         # Over-recording is not a shortfall.
        ]
        for total, miss, allowed in cases:
            with self.subTest(total=total, miss=miss), sqlite3.connect(':memory:') as db:
                db.executescript((ROOT/'modules/usage/schema.sql').read_text())
                db.execute("INSERT INTO accounts VALUES ('acc_fixture','Fixture','active')")
                db.execute("INSERT INTO billing_periods VALUES ('period','period',NULL,0)")
                db.execute("DROP VIEW v1_account_period")
                db.execute(f"""CREATE VIEW v1_account_period AS
                     SELECT 'period' period_id,'acc_fixture' account_id,'Fixture' canonical_name,
                     0 upload_bytes,{total-miss} download_bytes,{total-miss} total_bytes""")
                got = accept_small_rollover(
                    db, {'fixture':(0,total)}, 'period', '2025-01-10T00:00:00+00:00',
                    '2025-01-10T00:01:00+00:00', {('lab/xhttp443','fixture')}, False
                )
                self.assertEqual(got, (0,miss) if allowed else None)
                self.assertEqual(len(coverage_gaps(db)), int(allowed))


@unittest.skipUnless(sys.platform == 'linux', 'Production swap requires Linux')
class RecoveryIntegration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = pathlib.Path(self.temp.name)
        sample, identities = self.dir/'sample.json', self.dir/'identities.json'
        self.raw = 'Lab,Fixture'
        self.key = f'user>>>{self.raw}>>>traffic>>>downlink'
        self.other = 'Lab,OtherFixture'
        self.other_key = f'user>>>{self.other}>>>traffic>>>downlink'
        self.base = '2025-01-09T23:55:00+00:00'
        sample.write_text(json.dumps({
            'last_updated':self.base, 'collector_generations':{'main':'m1','xhttp443':'x1','hy2':'h1'},
            'last_counters':{self.key:100,self.other_key:100}, 'xhttp443_last_counters':{self.key:200},
            'hy2_last_counters':{}
        }))
        identities.write_text(json.dumps({self.raw:'Fixture',self.other:'OtherFixture'}))
        out = self.dir/'baseline'
        subprocess.run([sys.executable,str(ROOT/'scripts/init-new-v1.py'),
                        '--schema',str(ROOT/'modules/usage/schema.sql'),
                        '--sample',str(sample),'--identities',str(identities),
                        '--out',str(out)],check=True,stdout=subprocess.DEVNULL)
        self.db = out/'usage.db'
        self.state = out/'current.json'

    def step(self, when, gen, counter, cumulative, main=100_000_100, extra=0):
        config = json.loads(self.state.read_text())
        config['last_updated'] = when
        config['collector_generations']['xhttp443'] = gen
        config['xhttp443_last_counters'][self.key] = counter
        config['last_counters'][self.key] = main
        config['users'] = {self.raw:{'uplink':0,'downlink':cumulative}}
        if extra:
            config['users'][self.other] = {'uplink':0,'downlink':extra}
        self.state.write_text(json.dumps(config))
        self.ingest()

    def ingest(self):
        with mock.patch.multiple(live_ingest,DB=self.db,STATE=self.state), mock.patch('builtins.print'):
            live_ingest.run()

    def test_new_and_existing_ledger_two_resets_and_preview(self):
        self.step('2025-01-09T23:56:00+00:00','x1',200,100_000_000)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(coverage_gaps(db),[])
        self.step('2025-01-09T23:57:00+00:00','x2',11,100_000_013)
        snapshot = self.db.read_bytes()
        self.ingest()
        self.assertEqual(self.db.read_bytes(),snapshot)
        self.step('2025-01-09T23:58:00+00:00','x3',11,100_000_026)
        self.step('2025-01-10T01:01:00+00:00','x3',12,100_000_027)
        with sqlite3.connect(self.db) as db:
            self.assertEqual([gap[2] for gap in coverage_gaps(db)],[2,2])
            self.assertEqual(db.execute('SELECT SUM(total_bytes) FROM v1_account_period').fetchone()[0],100_000_027)
            self.assertEqual(db.execute('SELECT SUM(total_bytes) FROM v1_account_hourly').fetchone()[0],100_000_023)
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(),[])
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(),('ok',))
            before = set(db.iterdump())
            ensure_schema(db)
            self.assertEqual(set(db.iterdump()),before)

        class ReviewTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2025,1,10,1,10,tzinfo=timezone.utc).astimezone(tz)

        out = self.dir/'preview'
        before = self.db.read_bytes()
        with mock.patch.multiple(generate_reports,DATABASE=self.db,OUT=out,datetime=ReviewTime), mock.patch('builtins.print'):
            generate_reports.main()
        self.assertEqual(self.db.read_bytes(),before)
        msg = BytesParser(policy=policy.default).parsebytes((out/'weekly_email_preview.eml').read_bytes())
        self.assertIn('incomplete hourly cells are blank, not zero',msg.get_body().get_content())
        for filename in ('weekly_preview.xlsx','monthly_preview.xlsx'):
            wb = load_workbook(out/filename)
            try:
                self.assertTrue(any(x[0]=='Collection coverage' for x in wb['Monthly Status'].values))
                rows = [r for r in wb['Hourly Usage'].values if r[0]=='2025-01-10 07:00']
                self.assertTrue(rows)
                self.assertTrue(all(v is None for v in rows[0][1:]))
            finally:
                wb.close()

    def test_absolute_only_through_production_entry(self):
        self.step('2025-01-09T23:56:00+00:00','x1',200,100_000_000)
        gap = 2*1024*1024
        self.step('2025-01-09T23:57:00+00:00','x2',11,100_000_011+gap)
        with sqlite3.connect(self.db) as db:
            self.assertEqual([g[2] for g in coverage_gaps(db)],[gap])

    def test_relative_only_through_production_entry(self):
        baseline = 20_000_000_000
        self.step('2025-01-09T23:56:00+00:00','x1',200,baseline,main=baseline+100)
        gap = 11*1024*1024
        self.step('2025-01-09T23:57:00+00:00','x2',11,baseline+11+gap,main=baseline+100)
        with sqlite3.connect(self.db) as db:
            self.assertEqual([g[2] for g in coverage_gaps(db)],[gap])

    def test_invalid_samples_never_change_the_legacy_layout(self):
        self.step('2025-01-09T23:56:00+00:00','x1',200,100_000_000)
        before = self.db.read_bytes()
        cases = [
            ('2025-01-09T23:57:00+00:00','x2',11,110_485_772,0),
            ('2025-01-09T23:57:00+00:00','x2',11,100_000_010,0),
            ('2025-01-09T23:57:00+00:00','x1',201,100_000_003,0),
            ('2025-01-10T00:00:00+00:00','x2',11,100_000_013,0),
            ('2025-01-09T23:57:00+00:00','x2',11,100_000_013,1),
        ]
        for at,gen,value,total,extra in cases:
            with self.subTest(gen=gen,total=total,at=at,extra=extra):
                with self.assertRaisesRegex(RuntimeError,'V1_ACCOUNT_RECONCILIATION_FAILED'):
                    self.step(at,gen,value,total,extra=extra)
                self.assertEqual(self.db.read_bytes(),before)


if __name__ == '__main__':
    unittest.main()
