import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from finance_settlement_reference import resolve, original_payments
from finance_native_stage import verify_corporate_binding_plan, verify_payments


class SettlementReferenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.receipt = self.root / 'receipt.jpg'
        self.receipt.write_bytes(b'synthetic current receipt')
        self.ref = self.root / 'reference.json'
        self.row = dict(BANKSNAME='Synthetic settlement centre', BANKACNT='123456789012',
                        BANKNAME='123456789012/Synthetic branch', TAXPAYER_ORD='',
                        IS_ENTRUST_BJ_LABORATORY='N', AMOUNT='6000')
        self.envelope = {'phase': 'script_completed', 'result': dict(
            ok=True, complete=True, reference_only=True, system_write=False,
            case_id='fixture', expected_userid='TEST001', serial='123', domains=[
                dict(domain='payments', result=dict(bill={
                    't.status': '30', 't.lc_finish': 'T', 't.REQ_INFO': 'TEST001-Example', 't.serial_no': '123'},
                    sections=[dict(funcno='24', kind='form', rows=[self.row])]))])}
        self.request = {'parameters': {'domain': 'archive-summary'}}
        self.payment = dict(mode='corporate_transfer', name=self.row['BANKSNAME'],
                            bank_name='Synthetic branch', bank_account=self.row['BANKACNT'], amount='180',
                            source_refs=[str(self.receipt)],
                            non_taxpayer_reference={'job_id': 'synthetic', 'artifact_id': 'output.json'})
        def typed(*args):
            self.assertEqual(args, ('fixture', 'synthetic', 'output.json', 'business', ['reference-bill-read']))
            self.ref.write_text(json.dumps(self.envelope))
            return self.ref, self.envelope, self.request
        self.service = SimpleNamespace(_typed_case_artifact=typed, material_path=Path)

    def test_source_bound_reference_preserves_current_amount_and_roundtrips(self):
        resolved = resolve(self.service, 'fixture', [self.payment], 'TEST001')
        self.assertEqual(resolved[0]['amount'], '180')
        self.assertEqual(original_payments(resolved), [self.payment])
        self.assertNotIn('verified_non_taxpayer_reference', self.payment)
        proof = resolved[0]['verified_non_taxpayer_reference']
        binding = dict(row_index=0, name=self.row['BANKSNAME'], account=self.row['BANKACNT'],
                       bank_name=self.row['BANKNAME'], resolve_required=True, non_taxpayer_reference=proof)
        plan = {'corporate_bindings': [binding], 'changes': {'24': [copy.deepcopy(self.row)]}}
        accepted = {**binding, 'state': 'accepted', 'taxpayer_ord': ''}
        self.assertEqual(verify_corporate_binding_plan(plan, {'corporate_resolution': [accepted]})['changes']['24'][0]['TAXPAYER_ORD'], '')
        accepted['non_taxpayer_reference'] = {}
        with self.assertRaises(ValueError):
            verify_corporate_binding_plan(plan, {'corporate_resolution': [accepted]})
        self.receipt.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            original_payments(resolved)

    def test_wrong_identity_state_or_missing_current_source_rejected(self):
        baseline = copy.deepcopy(self.envelope)
        payment = copy.deepcopy(self.payment)
        for mode in ['user', 'case', 'incomplete', 'write', 'not_paid', 'row_name', 'account', 'bank', 'taxpayer', 'duplicate', 'no_current_source', 'forged']:
            self.envelope = copy.deepcopy(baseline)
            self.payment = copy.deepcopy(payment)
            result = self.envelope['result']
            section = result['domains'][0]['result']
            row = section['sections'][0]['rows'][0]
            if mode == 'user': result['expected_userid'] = 'OTHER'
            if mode == 'case': result['case_id'] = 'other'
            if mode == 'incomplete': result['complete'] = False
            if mode == 'write': result['system_write'] = True
            if mode == 'not_paid': section['bill']['t.status'] = '-99'
            if mode == 'row_name': row['BANKSNAME'] = 'Other'
            if mode == 'account': row['BANKACNT'] = '999999999999'
            if mode == 'bank': row['BANKNAME'] = '123456789012/Other'
            if mode == 'taxpayer': row['TAXPAYER_ORD'] = 'some-id'
            if mode == 'duplicate': section['sections'][0]['rows'].append(copy.deepcopy(row))
            if mode == 'no_current_source': self.payment['source_refs'] = []
            if mode == 'forged': self.payment['verified_non_taxpayer_reference'] = {}
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                resolve(self.service, 'fixture', [self.payment], 'TEST001')

    def test_only_source_bound_new_unit_accepts_native_non_entrust_default(self):
        resolved = resolve(self.service, 'fixture', [self.payment], 'TEST001')
        proof = resolved[0]['verified_non_taxpayer_reference']
        target = {'22': [], '24': [{**self.row, 'AMOUNT': '180', 'IS_ENTRUST_BJ_LABORATORY': ''}]}
        binding = dict(name=self.row['BANKSNAME'], account=self.row['BANKACNT'],
                       bank_name=self.row['BANKNAME'], non_taxpayer_reference=proof)
        plan = {'original': {'24': []}, 'corporate_bindings': [binding]}
        read = {'sections': [dict(funcno='22', kind='form', rows=[]),
                             dict(funcno='24', kind='form', rows=[{**self.row, 'AMOUNT': '180'}])]}
        result = verify_payments(target, read, plan, 'saved')
        self.assertEqual(result['server_derived_unit_flags'][0]['is_entrust'], 'N')
        for mode in ['wrong_flag', 'wrong_amount', 'wrong_account', 'existing_row', 'no_proof']:
            p, r = copy.deepcopy(plan), copy.deepcopy(read)
            row = r['sections'][1]['rows'][0]
            if mode == 'wrong_flag': row['IS_ENTRUST_BJ_LABORATORY'] = 'Y'
            if mode == 'wrong_amount': row['AMOUNT'] = '181'
            if mode == 'wrong_account': row['BANKACNT'] = '999999999999'
            if mode == 'existing_row': p['original']['24'] = [self.row]
            if mode == 'no_proof': p['corporate_bindings'][0].pop('non_taxpayer_reference')
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                verify_payments(target, r, p, 'saved')


if __name__ == '__main__':
    unittest.main()
