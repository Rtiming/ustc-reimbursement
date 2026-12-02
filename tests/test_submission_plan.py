"""A read-only draft check must not need or create approval authority."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from submission_plan import validate_action_plan, validate_plan


class SubmissionPlanTests(unittest.TestCase):
    def setUp(self):
        self.form = dict(case_id='fixture', serial='123', amount='10.00',
                         basic={'fields': {'t-abst': 'Fixture', 't-req_mobile': '12345678901'}},
                         contract={'exists': False})
        self.plan = dict(case_id='fixture', serial='123', amount='10.00',
                         summary='Fixture', phone='12345678901', contract_exists=False,
                         delegate_finance_print=False, submit_authorized=False, source='fixture')

    def test_inspection_preserves_plan_and_all_case_bindings(self):
        before = deepcopy(self.plan)
        for action in ['inspect', 'workflow-inspect']:
            self.assertTrue(validate_action_plan(self.plan, self.form, action)['ok'])
            for key, value in [('serial', 'other'), ('amount', '11.00'), ('summary', 'other')]:
                with self.subTest(action=action, key=key), self.assertRaises(ValueError):
                    validate_action_plan({**self.plan, key: value}, self.form, action)
        self.assertEqual(self.plan, before)
        with self.assertRaises(ValueError):
            validate_plan(self.plan, self.form)

    def test_draft_option_authority_does_not_authorize_submission(self):
        with self.assertRaisesRegex(ValueError, '草稿选项'):
            validate_action_plan(self.plan, self.form, 'options')
        self.plan['draft_options_authorized'] = True
        self.assertTrue(validate_action_plan(self.plan, self.form, 'options')['ok'])
        for action in ['next', 'promise', 'department', 'applicant-agree', 'workflow-recover']:
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, '明确授权'):
                validate_action_plan(self.plan, self.form, action)

    def test_old_submission_module_reexports_the_same_validator(self):
        import submission
        self.assertIs(submission.validate_plan, validate_plan)
