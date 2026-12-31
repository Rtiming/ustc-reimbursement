"""用固定标签夹具核对D0008的选择、关闭、新开、登录和待核边界。"""
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'tools'))
from finance_account import AccountContext
from finance_session_tidy import tidy


def tab(tab_id, *, state='ready', **fields):
    return {'device': 'fixture', 'tab_id': str(tab_id), 'window_id': '40', 'userid': 'TEST001',
            'page_type': 'cas' if state == 'login' else 'finance',
            'path': ('https://id.ustc.edu.cn/cas/login' if state == 'login'
                     else 'https://cwzh.ustc.edu.cn/YBX/main.jsp'),
            'reusable': state == 'ready', 'http_status': 404 if state == 'expired' else None,
            'foreground': False, 'finance_scope': True, 'frozen': state == 'frozen',
            'discarded': state == 'discarded', **fields}


class Bridge:
    def __init__(self, *rows, cas_ready=False, portal_ready=False):
        self.rows = {row['tab_id']: row for row in rows}
        self.closed = []
        self.opens = 0
        self.credentials = []
        self.portal_attempts = []
        self.cas_ready = cas_ready
        self.portal_ready = portal_ready
        self.errors = {}
        self.pending_login = False

    def inventory(self):
        return {'epoch': 'same', 'tab_id_namespace': 'same', 'session_tabs': list(self.rows.values()),
                'tabs': list(self.rows.values()), 'all_tab_ids': list(self.rows)}

    def foreground(self, snapshot):
        return {'pid': 42}

    def inspect(self, snapshot, account):
        return [dict(row) for row in snapshot['tabs']]

    def close(self, snapshot, row):
        self.closed.append(row['tab_id'])
        del self.rows[row['tab_id']]

    def open(self, snapshot, request_id, output):
        self.opens += 1
        new = str(90 + self.opens)
        self.rows[new] = tab(new, state='login')
        return {'page_opened': True, 'new_tab_id': new}

    def page_error(self, snapshot, row):
        status = self.errors.get(row['tab_id'])
        return {'state': 'page_error_probe', 'http_status': status, 'login_form': status is None}

    def portal(self, snapshot, row, account, name, *, navigate):
        # D0021：门户标签原样保留，入口在同窗口另开新标签。
        self.portal_attempts.append(row['tab_id'])
        new = str(80 + len(self.portal_attempts))
        self.rows[new] = tab(new) if self.portal_ready else tab(new, state='login')
        if self.portal_ready:
            # 入口能签发，说明门户会话有效；门户本身原样，只是核实了账号。
            self.rows[row['tab_id']].update(http_status=None, userid='TEST001', identity_verified=True)
        return {'state': 'ready' if self.portal_ready else 'portal_session_expired', 'tab_id': new,
                'portal_tab_id': row['tab_id'], 'portal_preserved': True}

    def login(self, snapshot, row, request_id, output, credential):
        self.credentials.append(credential)
        if credential and self.pending_login:
            return {'state': 'login_pending', 'tab_id': row['tab_id'], 'login_submitted': True}
        if credential or self.cas_ready:
            self.rows[row['tab_id']] = tab(row['tab_id'])
        return {'state': 'ready' if credential or self.cas_ready else 'owner_login_required', 'tab_id': row['tab_id']}


class TidyTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.service = SimpleNamespace(root=self.root)
        self.account = AccountContext('one', 'TEST001', credential_reference='fixture')

    def run_tidy(self, port, **kw):
        output = self.root/(str(len(list(self.root.glob('*.json'))))+'.json')
        return tidy(self.service, self.account, output, port=port, **kw)

    def test_reuse_and_foreground(self):
        port = Bridge(tab(1))
        report = self.run_tidy(port)
        self.assertTrue(report['ok'])
        self.assertTrue(report['foreground_preserved'])
        self.assertEqual(report['reused_tab_id'], '1')
        self.assertEqual(report['recovery_level'], 1)
        self.assertEqual((port.opens, port.closed), (0, []))

    def test_all_invalid_and_credential_login(self):
        port = Bridge(tab(1, state='expired'), tab(2, state='login'), tab(3, state='frozen'),
                      tab(4, state='discarded'))
        report = self.run_tidy(port)
        self.assertTrue(report['ok'])
        self.assertEqual(report['closed_tab_ids'], ['1', '2', '3', '4'])
        self.assertEqual(report['selected_tab_id'], '91')
        self.assertEqual((port.opens, port.credentials), (1, [False, True]))
        self.assertEqual(report['recovery_level'], 4)
        self.assertIn('credential_login', report['timing_seconds'])

    def test_expired_ybx_uses_unverified_portal_then_checks_account(self):
        portal = tab(2, state='expired')
        portal.update(page_type='finance-portal', path='https://cwzh.ustc.edu.cn/WFManager/home2.jsp',
                      userid=None, identity_verified=False)
        port = Bridge(tab(1, state='expired'), portal, portal_ready=True)
        report = self.run_tidy(port)
        self.assertTrue(report['ok'])
        self.assertEqual(report['recovery_level'], 2)
        self.assertEqual(report['selected_tab_id'], '81')
        self.assertEqual((port.portal_attempts, port.opens, port.closed), (['2'], 0, ['1']))
        self.assertEqual(port.rows['2']['path'], 'https://cwzh.ustc.edu.cn/WFManager/home2.jsp')
        self.assertIn('portal_reentry', report['timing_seconds'])

    def test_verified_portal_kept_as_anchor_and_duplicates_closed(self):
        def portal(tab_id):
            row = tab(tab_id, state='unknown')
            row.update(page_type='finance-portal', path='https://cwzh.ustc.edu.cn/WFManager/home2.jsp',
                       reusable=False, identity_verified=True)
            return row
        port = Bridge(tab(1), portal(5), portal(6))
        report = self.run_tidy(port)
        self.assertTrue(report['ok'])
        self.assertEqual(report['reused_tab_id'], '1')
        self.assertIn('5', port.rows)
        self.assertEqual(port.closed, ['6'])

    def test_portal_new_tab_intent_is_rechecked_without_touching_the_portal(self):
        import json
        portal = tab(2, state='expired')
        portal.update(page_type='finance-portal', path='https://cwzh.ustc.edu.cn/WFManager/home2.jsp',
                      userid=None, identity_verified=False)
        port = Bridge(tab(1, state='expired'), portal, portal_ready=True)
        key_dirs = lambda: list((self.root/'.local/finance-session-tidy').glob('*'))
        first = self.run_tidy(port)
        self.assertTrue(first['ok'])
        ledger = key_dirs()[0]
        # 上一次另开的标签还没核实：同一桥连接下保留原意图，不再另开。
        (ledger/'portal-attempt.json').write_text(json.dumps({'tab_id': '2', 'epoch': 'same', 'receipt': 'x',
                                                              'tabs_before': ['1', '2']}))
        port.rows.pop('81')
        port.rows['1'] = tab(1, state='expired')
        port.rows['77'] = tab(77, state='login', identity_verified=False, userid=None)
        attempts = len(port.portal_attempts)
        held = self.run_tidy(port)
        self.assertFalse(held['ok'])
        self.assertEqual(len(port.portal_attempts), attempts)
        self.assertTrue((ledger/'portal-attempt.json').exists())
        # 没有新标签出现：另开未发生，清掉意图后可再另开一次。
        port.rows.pop('77')
        again = self.run_tidy(port)
        self.assertTrue(again['ok'])
        self.assertEqual(len(port.portal_attempts), attempts+1)
        self.assertFalse((ledger/'portal-attempt.json').exists())

    def test_expired_portal_falls_through_to_cas_before_credentials(self):
        portal = tab(2, state='expired')
        portal.update(page_type='finance-portal', path='https://cwzh.ustc.edu.cn/WFManager/home2.jsp',
                      identity_verified=True)
        port = Bridge(portal, tab(3, state='login'), cas_ready=True)
        report = self.run_tidy(port)
        self.assertTrue(report['ok'])
        self.assertEqual(report['recovery_level'], 3)
        self.assertEqual((port.portal_attempts, port.opens, port.credentials), (['2'], 1, [False]))
        self.assertIn('existing_cas', report['timing_seconds'])

    def test_foreground_pending_and_nonfinance_cas_protected(self):
        port = Bridge(tab(1), tab(2, state='expired', foreground=True), tab(3, state='frozen'),
                      tab(4, state='login'))
        port.rows['4']['finance_scope'] = False
        with patch('finance_session_tidy.pending_protections', return_value=({'3'}, False, False)):
            report = self.run_tidy(port)
        self.assertEqual(port.closed, [])
        self.assertEqual([row['tab_id'] for row in report['protected_tabs']], ['2', '3', '4'])

    def test_manual_login_retains_one(self):
        port = Bridge(tab(1, state='login'))
        self.account = AccountContext('one', 'TEST001')
        first = self.run_tidy(port)
        second = self.run_tidy(port)
        self.assertEqual(first['new_tab_id'], '91')
        self.assertIsNone(second['new_tab_id'])
        self.assertEqual(second['login_tab_id'], '91')
        self.assertIn('标签91登录', second['next'])
        self.assertEqual((port.opens, port.credentials), (1, [False]))
        self.assertEqual((first['recovery_level'], second['recovery_level']), (5, 5))
        self.assertTrue(first['login_prompt_new'])
        self.assertFalse(second['login_prompt_new'])

    def test_duplicate_keeps_draft_and_other_distinct_contexts(self):
        port = Bridge(tab(1), tab(2), tab(3, serial='1234'), tab(4, serial='1234'))
        report = self.run_tidy(port)
        self.assertEqual(port.closed, ['2', '4'])
        self.assertEqual(report['selected_tab_id'], '3')

    def test_preserve_original_and_unverified_write_block_replacement(self):
        port = Bridge(tab(1, state='expired'))
        self.assertEqual(self.run_tidy(port, preserve_original=True)['state'], 'original_page_protected')
        with patch('finance_session_tidy.pending_protections', return_value=({'1'}, False, True)):
            report = self.run_tidy(port)
        self.assertEqual(report['state'], 'original_page_protected')
        self.assertEqual((port.opens, port.closed), (0, []))

    def test_unacknowledged_new_candidate_is_preserved_without_adoption(self):
        import json

        port = Bridge(tab(1, state='expired'))
        def unknown(snapshot, request_id, output):
            output.write_text(json.dumps({'before': snapshot}))
            port.rows['91'] = tab(91, state='login')
            raise TimeoutError
        with patch.object(port, 'open', side_effect=unknown) as opened:
            self.assertEqual(self.run_tidy(port)['new_tab_candidates'], ['91'])
            followup = self.run_tidy(port)
            self.assertEqual(followup['closed_tab_ids'], [])
            self.assertEqual([row['tab_id'] for row in followup['protected_tabs']], ['91'])
            self.assertIsNone(followup['selected_tab_id'])
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(port.credentials, [])

    def test_unknown_open_never_repeats(self):
        port = Bridge(tab(1, state='expired'))
        with patch.object(port, 'open', side_effect=TimeoutError) as opened:
            self.assertEqual(self.run_tidy(port)['state'], 'tidy_unconfirmed')
            self.assertEqual(self.run_tidy(port)['state'], 'original_entry_retained')
        self.assertEqual(opened.call_count, 1)


    def test_gateway_error_after_credential_submit_retires_original_and_relogs(self):
        port = Bridge(tab(1, state='expired'))
        port.pending_login = True
        first = self.run_tidy(port)
        self.assertEqual(first['state'], 'login_pending')
        self.assertEqual((port.opens, port.credentials), (1, [False, True]))
        self.assertEqual(self.run_tidy(port)['state'], 'original_entry_retained')
        self.assertEqual(port.opens, 1)
        port.errors['91'] = 504
        port.pending_login = False
        third = self.run_tidy(port)
        self.assertTrue(third['ok'])
        self.assertEqual(third['selected_tab_id'], '92')
        self.assertIn('91', third['closed_tab_ids'])
        self.assertEqual(third['gateway_error']['http_status'], 504)
        self.assertTrue(third['gateway_error']['retired'])
        self.assertEqual(port.opens, 2)
        self.assertEqual(port.credentials[-1], True)
        ledger = next((self.root/'.local/finance-session-tidy').iterdir())
        self.assertEqual(len(list(ledger.glob('*-gateway-retired.json'))), 1)
        self.assertFalse((ledger/'entry.json').exists())

    def test_gateway_retries_are_capped_per_hour(self):
        import json, time
        port = Bridge(tab(1, state='expired'))
        port.pending_login = True
        self.run_tidy(port)
        ledger = next((self.root/'.local/finance-session-tidy').iterdir())
        now = time.time()
        (ledger/'gateway-retries.json').write_text(json.dumps([{'at': now-60*i, 'request_id': 'x', 'http_status': 504}
                                                               for i in range(3)]))
        port.errors['91'] = 504
        report = self.run_tidy(port)
        self.assertEqual(report['state'], 'original_entry_retained')
        self.assertFalse(report['gateway_error']['retired'])
        self.assertIn('稍后', report['next'])
        self.assertEqual(port.opens, 1)
        self.assertNotIn('91', port.closed)

    def test_login_page_without_gateway_error_keeps_original_intent(self):
        port = Bridge(tab(1, state='expired'))
        port.pending_login = True
        self.run_tidy(port)
        port.errors['91'] = None
        report = self.run_tidy(port)
        self.assertEqual(report['state'], 'original_entry_retained')
        self.assertNotIn('gateway_error', report)
        self.assertEqual(port.opens, 1)
    def test_cas_page_without_finance_service_is_treated_as_failed_attempt(self):
        port = Bridge(tab(1, state='expired'))
        port.pending_login = True
        self.run_tidy(port)
        port.rows['91'] = {**port.rows['91'], 'finance_scope': False}
        port.pending_login = False
        report = self.run_tidy(port)
        self.assertTrue(report['ok'])
        self.assertEqual(report['gateway_error']['signal'], 'cas_left_finance_service')
        self.assertIn('91', report['closed_tab_ids'])
        self.assertEqual(report['selected_tab_id'], '92')

    def test_loading_cas_page_keeps_original_intent(self):
        port = Bridge(tab(1, state='expired'))
        port.pending_login = True
        self.run_tidy(port)
        port.rows['91'] = {**port.rows['91'], 'finance_scope': False, 'loading': True}
        report = self.run_tidy(port)
        self.assertEqual(report['state'], 'original_entry_retained')
        self.assertEqual(port.opens, 1)

class TabBindingTests(unittest.TestCase):
    def test_tab_reads_are_browser_operations(self):
        from finance_session_tidy import uses_browser_tab
        self.assertTrue(uses_browser_tab({'operation': 'invoice', 'parameters': {'action': 'nonvat-inspect', 'tab_id': '7'}}))
        self.assertFalse(uses_browser_tab({'operation': 'invoice', 'parameters': {'action': 'scan'}}))
        self.assertFalse(uses_browser_tab({'operation': 'record_result', 'parameters': {'tab_id': '7'}}))
        export = {'operation': 'pdf_export', 'parameters': {'tab_id': '7'}}
        self.assertFalse(uses_browser_tab({**export, 'execute': False}))
        self.assertTrue(uses_browser_tab({**export, 'execute': True}))
        self.assertTrue(uses_browser_tab(export))

    def test_recovery_binds_existing_tab_without_tidy(self):
        from finance_session_tidy import bind_supplied_tab
        port = Bridge(tab(5), tab(6))
        receipt, target = bind_supplied_tab(None, 'case', '6', port=port)
        self.assertEqual((receipt['tab_id_namespace'], target['window_id']), ('same', '40'))
        self.assertTrue(receipt['bound_without_tidy'])
        self.assertIsNone(bind_supplied_tab(None, 'case', '9', port=port))
        self.assertEqual((port.opens, port.closed), (0, []))

if __name__ == '__main__':
    unittest.main()
