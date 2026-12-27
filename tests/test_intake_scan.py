"""只读异常定位使用合成数据，测试结果不包含业务字段值。"""
import sqlite3
import unittest

from app.services.intake_scan import scan_source


class IntakeScanTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.executescript("""
            CREATE TABLE visits (visit_date TEXT, visit_type TEXT, department TEXT,
                                 visit_id TEXT, patient_id TEXT, doctor_id TEXT);
            INSERT INTO visits VALUES
              ('2026-11-30 15:20:00','急诊','内科','A','患者秘密','医生秘密'),
              ('2026-11-30','门诊','内科','A','患者秘密','医生秘密'),
              ('2026-02-30',NULL,'','B','患者秘密','医生秘密'),
              ('2026-11-01','专家门诊','外科','C','患者秘密','医生秘密');
            CREATE TABLE revenue (date TEXT, amount REAL, department TEXT, revenue_id TEXT);
            INSERT INTO revenue VALUES
              ('2026-11-30 15:30:00',-10,'内科','R1'),
              ('2026-11-01',100,'外科','R2'),
              ('2026-11-02',200,'内科','R2'),
              ('invalid',NULL,NULL,'R3');
            CREATE TABLE finance_summary (date TEXT, type TEXT, amount REAL);
            INSERT INTO finance_summary VALUES ('2026-11-01','income',300),
              ('2026-11-02','expense',-20), ('invalid',NULL,NULL);
            CREATE TABLE admissions (admission_date TEXT, department TEXT, length_of_stay REAL);
            INSERT INTO admissions VALUES ('2026-11-01','内科',5),('2026-11-01','内科',NULL),
              ('2026-11-01','内科',-1);
            CREATE TABLE surgeries (surgery_date TEXT, department TEXT);
            INSERT INTO surgeries VALUES ('2026-11-01','外科'),(NULL,'');
            CREATE TABLE drg_records (record_date TEXT, department TEXT, total_cost REAL, weight_score REAL);
            INSERT INTO drg_records VALUES ('2026-11-01','内科',0,0),
              ('2026-11-02','内科',NULL,NULL),('2026-11-03','外科',-1,-1);
            CREATE TABLE 门诊量 (日期 TEXT, 科室 TEXT, 专科 TEXT, 数量 REAL);
            INSERT INTO 门诊量 VALUES ('2026-11-01','内科',NULL,0),('2026-11-01','',NULL,-1);
            CREATE TABLE 目标值 (年, 月, 科室, 专科, 目标值);
            INSERT INTO 目标值 VALUES ('2026','01','内科',NULL,10),
              (2026,1,'内科',NULL,20), ('2026','13','外科','普通',0),
              ('bad','01','外科','普通',10), ('2026','03','外科','普通',5);
        """)
        self.db.execute('PRAGMA query_only=ON')

    def tearDown(self):
        self.db.close()

    def test_pagination_duplicate_candidates_and_distinct_count(self):
        first = scan_source(self.db, 'visits', limit=2)
        second = scan_source(self.db, 'visits', offset=2, limit=2)
        self.assertEqual(first['total'], 3)
        self.assertEqual(second['total'], 3)
        self.assertEqual([row['rowid'] for row in first['rows']], [1, 2])
        self.assertEqual([row['rowid'] for row in second['rows']], [3])
        self.assertIn('重复候选', first['rows'][0]['problem'])
        self.assertIn('就诊日期', second['rows'][0]['fields'])
        self.assertIn('科室', second['rows'][0]['fields'])
        self.assertNotIn('患者秘密', repr(first) + repr(second))
        self.assertNotIn('医生秘密', repr(first) + repr(second))
        self.assertNotIn("'A'", repr(first) + repr(second))

    def test_no_private_identifier_column_is_read(self):
        def authorize(action, table, column, database, inner):
            if action == sqlite3.SQLITE_READ and column in ('patient_id', 'doctor_id'):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        self.db.set_authorizer(authorize)
        result = scan_source(self.db, 'visits')
        self.assertEqual(result['total'], 3)

    def test_missing_identifier_is_a_checkable_unknown(self):
        other = sqlite3.connect(':memory:')
        self.addCleanup(other.close)
        other.execute('CREATE TABLE visits (visit_date TEXT, visit_type TEXT, department TEXT, visit_id TEXT)')
        other.execute("INSERT INTO visits VALUES ('2026-11-01','门诊','内科',NULL)")
        result = scan_source(other, 'visits')
        self.assertEqual(result['total'], 1)
        self.assertIn('标识缺失', result['rows'][0]['problem'])

    def test_refunds_and_emergency_visits_are_not_errors(self):
        result = scan_source(self.db, 'revenue')
        self.assertEqual(result['total'], 3)
        self.assertEqual([row['rowid'] for row in result['rows']], [2, 3, 4])
        self.assertIn('金额', result['rows'][-1]['fields'])
        self.assertEqual([row['rowid'] for row in scan_source(self.db, 'finance_summary')['rows']], [3])

    def test_target_combination_normalizes_month_and_retains_null_specialty(self):
        result = scan_source(self.db, '目标值')
        self.assertEqual([row['rowid'] for row in result['rows']], [1, 2, 3, 4])
        self.assertTrue(all('重复目标候选' in row['problem'] for row in result['rows'][:2]))
        self.assertIn('月份', result['rows'][2]['fields'])
        self.assertIn('门诊月目标', result['rows'][2]['fields'])

    def test_numeric_and_missing_values_across_sources(self):
        self.assertEqual([r['rowid'] for r in scan_source(self.db, 'admissions')['rows']], [2, 3])
        self.assertEqual([r['rowid'] for r in scan_source(self.db, 'surgeries')['rows']], [2])
        self.assertEqual([r['rowid'] for r in scan_source(self.db, 'drg_records')['rows']], [2, 3])
        self.assertEqual([r['rowid'] for r in scan_source(self.db, '门诊量')['rows']], [2])

    def test_missing_source_and_unsafe_rowid_are_explained(self):
        other = sqlite3.connect(':memory:')
        self.addCleanup(other.close)
        self.assertIn('未找到', scan_source(other, 'surgeries')['notes'][0])
        other.executescript('CREATE TABLE revenue (id TEXT PRIMARY KEY, date TEXT) WITHOUT ROWID;')
        result = scan_source(other, 'revenue')
        self.assertEqual(result['rows'], [])
        self.assertIn('无法逐行检查', result['notes'][0])
        other.execute('DROP TABLE revenue')
        other.execute('CREATE VIEW revenue AS SELECT 1 AS date')
        self.assertIn('无法逐行检查', scan_source(other, 'revenue')['notes'][0])

    def test_missing_columns_and_rowid_shadow_are_explained(self):
        other = sqlite3.connect(':memory:')
        self.addCleanup(other.close)
        other.execute('CREATE TABLE revenue (date TEXT, rowid TEXT)')
        other.execute("INSERT INTO revenue VALUES ('invalid','业务值')")
        result = scan_source(other, 'revenue')
        self.assertEqual(result['rows'][0]['rowid'], 1)
        self.assertIn('缺少字段', result['notes'][0])
        self.assertIn('无法检查重复候选', str(result['notes']))
        other.execute('DROP TABLE revenue')
        other.execute('CREATE TABLE revenue (rowid TEXT, _rowid_ TEXT, oid TEXT)')
        self.assertIn('无法安全定位', scan_source(other, 'revenue')['notes'][0])

    def test_whitelist_and_pagination_validation(self):
        for source in ('patients', 'revenue; DROP TABLE visits', '', None):
            with self.subTest(source=source), self.assertRaises(ValueError):
                scan_source(self.db, source)
        for offset, limit in ((-1, 40), (True, 40), (0, 0), (0, 201), (0, True)):
            with self.subTest(offset=offset, limit=limit), self.assertRaises(ValueError):
                scan_source(self.db, 'visits', offset=offset, limit=limit)


if __name__ == '__main__':
    unittest.main()
