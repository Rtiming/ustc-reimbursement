"""统一入口只选择已登记工具；分类、案件绑定及失败不产生财务操作。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))
from assistant_api import AssistantService
from assistant_contract import APIError, dispatch_request, json_routes


class FinanceServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.service = AssistantService(self.root/'tool', [self.root/'materials'])

    def tearDown(self):
        self.temp.cleanup()

    def test_draft_changes_return_only_the_matching_procedure(self):
        from finance_service_catalog import route
        for term, title in [('合单', '合单或增减已建单的发票'), ('撤销报销单', '撤销报销单'), ('补附件', '补付款凭证、订单或其他附件'), ('508撤回', '退回草稿或508节点修改')]:
            with self.subTest(term=term):
                result = route(None, query=term)
                self.assertEqual([card['title'] for card in result['action_guides']], [title])
                self.assertIn('完成标志', result['action_guides'][0]['instructions'])
                self.assertFalse(result['system_write'])
                self.assertFalse(result['browser_access'])
        self.assertEqual(route(None,query='撤销报销单')['next_action']['arguments'], {'topic':'actions'})

    def test_feedback_and_approved_bill_do_not_route_to_draft_upload(self):
        with patch('windows_bridge_setup.capabilities', side_effect=AssertionError('不得探测浏览器')):
            for term, expected, forbidden in [
                ('查挂单原因', 'domain=circulation', 'attachments-save'),
                ('挂单补件', 'reference-bill-read', 'returned-open'),
                ('退回补附件', 'pending-attachments-readback', 'invoice attachments-save'),
                ('挂单补附件', 'pending-attachments-prepare', 'invoice attachments-save'),
                ('挂单后怎么补附件', 'pending-attachments-prepare', 'invoice attachments-save'),
                ('已审批的单补付款凭证', '先查本机工具声明', 'invoice attachments-save'),
                ('补附件', 'invoice attachments-save', 'pending-attachments-save'),
            ]:
                with self.subTest(query=term):
                    result = self.service.services(query=term)
                    self.assertEqual(result['status'], 'action_guide')
                    self.assertEqual(len(result['action_guides']), 1)
                    body = result['action_guides'][0]['instructions']
                    if term == '补附件':
                        self.assertTrue(body.startswith('- **先核状态**'))
                        self.assertIn('审批完成后补录附件', body)
                    self.assertIn(expected, body)
                    self.assertNotIn(forbidden, body)
                    self.assertFalse(result['financial_action_started'])
                    self.assertFalse(result['browser_access'])
                    self.assertFalse(result['system_write'])
        self.assertFalse(self.service.root.exists())

    def test_action_headings_and_mixed_queries_match_the_quick_reference(self):
        from finance_service_catalog import ACTION_TOPICS

        text = (ROOT / 'docs' / '报销操作速查.md').read_text(encoding='utf-8')
        headings = [line[3:] for line in text.splitlines() if line.startswith('## ')]
        for title in ACTION_TOPICS:
            self.assertEqual(headings.count(title), 1, title)
        result = self.service.services(query='改摘要、挂单原因、已审批补付款凭证')
        self.assertEqual([card['title'] for card in result['action_guides']], [
            '改摘要或报销袋名称', '核对财务挂单与补件要求', '审批完成后补录附件',
        ])

    def test_ambiguous_query_keeps_the_case_and_purpose_without_loading_it(self):
        context = {'case_id': 'synthetic_services', 'purpose': 'resume'}
        with patch.object(self.service, 'resolve', side_effect=AssertionError('候选阶段不读取案件')):
            result = self.service.services(query='差旅', **context)
        self.assertEqual(result['status'], 'needs_selection')
        self.assertEqual(result['next_action']['arguments'], context)
        for row in result['matches']:
            self.assertEqual(row['select_action']['arguments'], dict(context, service_id=row['id']))

    def test_chinese_query_returns_concrete_case_selection_without_browser_probe(self):
        with patch('windows_bridge_setup.capabilities', side_effect=AssertionError('不得探测浏览器')):
            r = dispatch_request(self.service, {'method': 'services', 'params': {'query': '帮我查国内差旅的办理', 'purpose': 'prepare'}})
        self.assertEqual([row['id'] for row in r['matches']], ['domestic_travel'])
        self.assertEqual(r['next_action']['tool'], 'reimbursement_cases')
        self.assertEqual(r['next_action']['arguments'], {})
        self.assertIn('case_id', r['needed_inputs'])
        self.assertFalse(r['system_write'])
        self.assertFalse(r['browser_access'])
        self.assertFalse(self.service.root.exists())

    def test_ambiguous_query_requires_selection_and_all_choices_are_callable(self):
        r = self.service.services(query='差旅')
        self.assertEqual(r['status'], 'needs_selection')
        self.assertGreater(len(r['matches']), 1)
        for row in r['matches']:
            action = row['select_action']
            self.assertIn(action['tool'], json_routes())
            chosen = dispatch_request(self.service, {'method': 'services', 'params': action['arguments']})
            self.assertEqual(chosen['matches'][0]['id'], row['id'])

    def test_unsupported_business_never_falls_through_to_an_existing_writer(self):
        with patch.object(self.service, 'resolve', side_effect=AssertionError('不读取无关案件')):
            for query in ('借款', '智采', '专家咨询'):
                r = self.service.services(query=query, purpose='prepare')
                self.assertEqual(r['status'], 'needs_adapter')
                self.assertEqual(r['next_action']['arguments'], {'topic': 'services'})
                self.assertFalse(r['financial_action_started'])
        legacy = self.service.services(query='不等候')
        self.assertEqual(legacy['status'],'partial_native')
        self.assertFalse(legacy['financial_action_started'])
        self.assertEqual([row['id'] for row in legacy['matches']], ['legacy_reimbursement'])
        r = self.service.services(query='不存在的金融业务')
        self.assertEqual(r['status'], 'no_match')
        self.assertFalse(self.service.root.exists())

    def test_registered_case_returns_original_overview_and_preserves_unknown_write(self):
        self.service.new_case('synthetic_services')
        _, paths = self.service.resolve('synthetic_services')
        pending = paths['state'].parent/'pending_write.json'
        pending.write_text('{"synthetic":"unknown"}', encoding='utf-8')
        before = pending.read_bytes()
        with patch.object(self.service, 'enqueue', side_effect=AssertionError('入口不能派发任务')):
            for purpose in ('query', 'prepare', 'resume', 'deliver'):
                r = self.service.services(service_id='daily', case_id='synthetic_services', purpose=purpose)
                self.assertEqual(r['next_action']['tool'], 'reimbursement_overview')
                self.assertEqual(r['next_action']['arguments'], {'case_id': 'synthetic_services'})
                self.assertFalse(r['financial_action_started'])
        self.assertEqual(pending.read_bytes(), before)
        self.assertFalse(self.service.jobs.exists())
        r = self.service.services(case_id='synthetic_services', purpose='resume')
        self.assertEqual(r['status'], 'ready_for_overview')
        self.assertEqual(r['matches'], [])
        self.assertEqual(r['next_action']['arguments'], {'case_id': 'synthetic_services'})

    def test_overview_returns_replacement_order_and_preserves_old_receipt(self):
        case_id = 'synthetic_services'
        self.service.new_case(case_id)
        _, paths = self.service.resolve(case_id)
        receipts = paths['case'].parent / 'legacy-submissions'
        receipts.mkdir()
        old_order = {'order': {'order_id': '100000001'}}
        new_order = {'order': {'order_id': '100000002'}, 'supersedes_order_id': '100000001'}
        for record in (old_order, new_order):
            receipt = receipts / (record['order']['order_id'] + '.json')
            receipt.write_text(json.dumps(record), encoding='utf-8')
        overview = self.service.overview(case_id)
        self.assertEqual(overview['legacy_submitted_orders'], [new_order])
        route = self.service.services(query='不等候', case_id=case_id)
        self.assertTrue(route['orders_are_cached'])
        self.assertEqual(route['submitted_orders'], [new_order])
        self.assertEqual(route['next_action']['tool'], 'reimbursement_overview')
        self.assertEqual(json.loads((receipts / '100000001.json').read_bytes()), old_order)

    def test_case_and_query_validation_rejects_bad_input_without_creating_anything(self):
        invalid = [dict(query=None), dict(query='x'*121), dict(service_id=['daily']),
                   dict(service_id='arbitrary_write'), dict(purpose='submit'),
                   dict(case_id='../other'), dict(case_id='not_registered', service_id='daily')]
        for params in invalid:
            with self.subTest(params=params), self.assertRaises(APIError):
                self.service.services(**params)
        with self.assertRaises(TypeError):
            dispatch_request(self.service, {'method': 'services', 'params': {'execute': True}})
        self.assertFalse(self.service.root.exists())

    def test_material_preparation_reuses_existing_offline_entry(self):
        r = self.service.services(query='支付凭证', purpose='prepare')
        self.assertEqual(r['next_action']['tool'], 'reimbursement_capabilities')
        self.assertEqual(r['next_action']['arguments'], {'intent': 'materials'})
        self.assertFalse(self.service.root.exists())


if __name__ == '__main__':
    unittest.main()
