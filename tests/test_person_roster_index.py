import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from person_roster_index import build, MANIFEST
from search_spreadsheets import search


class PersonRosterIndexTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.source=self.root/'原始快照'/'名册.csv';self.source.parent.mkdir()
        self.source.write_text('学号,姓名,学院/单位,年级,类型,状态,删除标记\nPB00001,测试甲,测试学院,2021,S,1,1\nSA00002,测试甲,测试研究院,2025,G,1,0\n00008,测试乙,测试单位,,T,1,0\n',encoding='utf-8-sig')

    def tearDown(self):self.temp.cleanup()

    def test_index_keeps_same_name_multiple_ids_and_source_cells(self):
        m=build(self.source,self.root);r=search([self.source],'测试甲',person_lookup=True)
        self.assertEqual(m['rows'],3);self.assertEqual(m['unique_identifiers'],3)
        self.assertEqual(r['unique_name_student_id_pairs'],[('测试甲','PB00001'),('测试甲','SA00002')])
        self.assertEqual(r['matches'][0]['cell'],'B2');self.assertEqual(r['matches'][0]['student_id_cell'],'A2')
        self.assertEqual(r['matches'][0]['source_metadata']['deletion_flag'],'1')
        self.assertFalse(r['indexes'][0]['identity_auto_merge'])

    def test_existing_lookup_also_handles_id_before_name_without_index(self):
        r=search([self.source],'测试甲',person_lookup=True)
        self.assertEqual(len(r['unique_name_student_id_pairs']),2)

    def test_leading_zero_id_and_truncation(self):
        build(self.source,self.root)
        self.assertEqual(search([self.source],'00008',exact=True)['matches'][0]['value'],'00008')
        r=search([self.source],'测试甲',person_lookup=True,limit=1)
        self.assertTrue(r['truncated']);self.assertEqual(r['total'],2)

    def test_source_change_reports_stale_without_rebuilding(self):
        build(self.source,self.root);before=(self.root/MANIFEST).read_bytes()
        with self.source.open('a')as f:f.write('SA00003,测试甲,,,,,\n')
        r=search([self.source],'测试甲',person_lookup=True)
        self.assertFalse(r['ok']);self.assertIn('重建',r['warnings'][0]['error'])
        self.assertEqual((self.root/MANIFEST).read_bytes(),before)

    def test_index_corruption_is_not_a_false_zero_result(self):
        m=build(self.source,self.root);(self.root/m['index']).write_bytes(b'corrupt')
        r=search([self.source],'测试甲',person_lookup=True)
        self.assertFalse(r['ok']);self.assertIn('SHA',r['warnings'][0]['error'])

    def test_manifest_cannot_escape_to_an_external_database(self):
        build(self.source,self.root);p=self.root/MANIFEST;m=json.loads(p.read_text());m['index']='../outside.sqlite';p.write_text(json.dumps(m))
        r=search([self.source],'测试甲',person_lookup=True)
        self.assertFalse(r['ok']);self.assertIn('登记目录',r['warnings'][0]['error'])

    def test_unregistered_source_does_not_return_registered_people(self):
        build(self.source,self.root);p=self.root/'另一份.csv';p.write_text('姓名,学号\n另一个人,PB4\n')
        self.assertEqual(search([p],'测试甲',person_lookup=True)['total'],0)

    def test_index_does_not_include_contacts_and_queries_do_not_write(self):
        m=build(self.source,self.root);db=self.root/m['index'];before=db.read_bytes()
        self.assertNotIn('脱敏手机',m['source_fields'])
        for _ in range(2):self.assertTrue(search([self.source],'测试甲',person_lookup=True)['ok'])
        self.assertEqual(db.read_bytes(),before)

    def test_inconsistent_adjacent_id_columns_are_not_associated(self):
        p=self.root/'歧义.csv';p.write_text('学号,姓名,学工号\nPB1,测试甲,SA2\n')
        self.assertEqual(search([p],'测试甲',person_lookup=True)['total'],0)


if __name__=='__main__':unittest.main()
