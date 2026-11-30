"""分类初始化已退出的原单回读证明，使用合成材料。"""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from finance_native_categories import verify_categories_ack
from finance_native_stage import digest

class CategoriesRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        self.c={k:[] for k in ['funding','funding_policy','categories_contract','amount_contract','submission_contract','basic_contracts','used_contracts']}
        self.c.update(stage='categories',case_id='fixture',serial='123',expected_userid='TEST001',expected_amount='91.00',tab_id='11',
                      expense_categories=[{'group':'纸制品','subject':'3029901','subject_name':'学生活动费'}])
        self.plan={'original':{'bill':{'serial':'123'},'basic':[],'invoices':[{'guid':'A'}],
                   'categories':[{'group':'纸制品','group_key':'纸制品!P!1','subject':'30201','subject_name':'办公费','project':'F1','budget':'B1','parameters':'纸制品!P!1&30201&F1&B1'}]},
                   'changes':{'纸制品!P!1':{'subject':'3029901','subject_name':'学生活动费'}},'definition_sha256':'synthetic'}
        self.source="ReimbursementNativeProtocol.response(raw,[]).accepted\nawait execute({check_func:'',procs:win.beforeLoadProcs},context);"
        (self.root/'native-stage-adapter.js').write_text(self.source)
        script=self.root/'save.js';script.write_text('(async()=>{\n'+self.source+'\nreturn await reimbursementCategoriesSave('+json.dumps({**self.c,'expected_plan':self.plan},ensure_ascii=False)+');\n})()')
        self.saved={'script':str(script),'source_sha256':digest(script),'result':{'ok':False,'save_dispatched':True,'system_write':True,'state':'unknown_save_readback_required','error':'NATIVE_PROTOCOL_LOCAL_KEY','completed':[],
                    'requests':[{'endpoint':'loadDefinition.action','status':'received'},{'endpoint':'commonUpdate_responseButtonEvent.action','status':'received'}]}}
        read=self.root/'read.js';read.write_text('(async()=>{\n'+self.source+'\nreturn await reimbursementCategoriesPrepare('+json.dumps(self.c,ensure_ascii=False)+');\n})()')
        self.read={'tab_id':'11','script':str(read),'source_sha256':digest(read),'result':copy.deepcopy(self.plan)}
        # 通用plan身份/时序由stage verifier另测；这里专测分类原文与证据约束。
        p=patch('finance_native_categories.validate_plan');p.start();self.addCleanup(p.stop)

    def test_completed_initialization_and_exact_original_allow_not_applied(self):
        self.assertTrue(verify_categories_ack(self.c,self.plan,self.saved,self.read,'not_applied')['original_unchanged'])

    def test_completed_selection_without_final_save_requires_exact_unchanged_readback(self):
        source=self.source+"\nthrow Error('CATEGORIES_API_SELECTION_NOT_READ_BACK');\n      phase='save';await execute("
        (self.root/'native-stage-adapter.js').write_text(source)
        for entry in [self.saved,self.read]:
            p=Path(entry['script']);p.write_text(p.read_text().replace(self.source,source));entry['source_sha256']=digest(p)
        self.saved['result'].update(error='CATEGORIES_API_SELECTION_NOT_READ_BACK',failed_phase='select',native_response=None,
            native_responses=[{'phase':phase,'status':'pass'}for phase in ['initialize','select']],
            requests=[{'endpoint':e,'status':'received'}for e in ['loadDefinition.action','commonUpdate_responseButtonEvent.action','commonQuery_doQuery.action','commonUpdate_responseButtonEvent.action','commonQuery_doQuery.action']])
        proof=verify_categories_ack(self.c,self.plan,self.saved,self.read,'not_applied')
        self.assertTrue(proof['completed_selection_no_persistent_change'])
        self.assertFalse(proof['completed_initialization_response_unparsed'])
        for change in ['inflight','final_save','failed_phase','unknown_response','changed_category','changed_payment','partial_group']:
            saved=copy.deepcopy(self.saved);read=copy.deepcopy(self.read)
            if change=='inflight':saved['result']['requests'][-1]['status']='dispatched'
            if change=='final_save':saved['result']['requests'].append({'endpoint':'commonUpdate_responseButtonEvent.action','status':'received'})
            if change=='failed_phase':saved['result']['failed_phase']='save'
            if change=='unknown_response':saved['result']['native_responses'][1]['status']='judge'
            if change=='changed_category':read['result']['original']['categories'][0]['subject']='3029901'
            if change=='changed_payment':read['result']['original']['bill']['banksname']='changed'
            if change=='partial_group':saved['result']['completed']=[{'group_key':'纸制品!P!1','subject':'3029901'}]
            with self.subTest(change=change),self.assertRaises(ValueError):verify_categories_ack(self.c,self.plan,saved,read,'not_applied')

    def test_selected_response_can_be_acknowledged_only_with_all_persistent_fields(self):
        source=self.source+"\nphase='select';await execute("
        (self.root/'native-stage-adapter.js').write_text(source)
        for entry in [self.saved,self.read]:
            p=Path(entry['script']);p.write_text(p.read_text().replace(self.source,source));entry['source_sha256']=digest(p)
        self.saved['result'].update(failed_phase='select',error='CATEGORIES_API_LOCAL_SCOPE',native_response='passlocal(61-xtype:纸制品!P!1&3029901 &F1&)',
            native_responses=[{'phase':'initialize','status':'pass'}],requests=[{'endpoint':e,'status':'received'}for e in ['loadDefinition.action','commonUpdate_responseButtonEvent.action','commonQuery_doQuery.action','commonUpdate_responseButtonEvent.action']])
        row=self.read['result']['original']['categories'][0];row.update(subject='3029901',subject_name='学生活动费',parameters='纸制品!P!1&3029901&F1&B1')
        self.assertTrue(verify_categories_ack(self.c,self.plan,self.saved,self.read,'saved')['completed_native_selection_readback'])
        for field,value in [('project','OTHER'),('budget','OTHER'),('subject','30201')]:
            bad=copy.deepcopy(self.read);bad['result']['original']['categories'][0][field]=value
            with self.subTest(field=field),self.assertRaises(ValueError):verify_categories_ack(self.c,self.plan,self.saved,bad,'saved')
        self.saved['result']['native_response']='judge:confirm'
        with self.assertRaises(ValueError):verify_categories_ack(self.c,self.plan,self.saved,self.read,'saved')

    def test_any_other_original_change_blocks(self):
        for key in self.plan['original']:
            value=copy.deepcopy(self.read);value['result']['original'][key]=[]
            if value['result']['original'][key]==self.plan['original'][key]:value['result']['original'][key]=['changed']
            with self.subTest(key=key),self.assertRaises(ValueError):verify_categories_ack(self.c,self.plan,self.saved,value,'not_applied')

    def test_inflight_partial_save_unknown_reply_and_wrong_tab_block(self):
        for change in [{'error':'timeout'},{'completed':[{'group_key':'纸制品!P!1','subject':'3029901'}]},
                       {'requests':self.saved['result']['requests']+[{'endpoint':'save','status':'received'}]}]:
            value={**self.saved,'result':{**self.saved['result'],**change}}
            with self.subTest(change=change),self.assertRaises(ValueError):verify_categories_ack(self.c,self.plan,value,self.read,'not_applied')
        with self.assertRaises(ValueError):verify_categories_ack(self.c,self.plan,self.saved,{**self.read,'tab_id':'12'},'not_applied')
        with self.assertRaises(ValueError):verify_categories_ack(self.c,self.plan,self.saved,self.read,'saved')

    def test_target_missing_after_completed_prefix_requires_exact_partial_readback(self):
        first=self.plan['original']['categories'][0]
        second={**first,'group':'其他发票','group_key':'其他发票!P!2','parameters':'其他发票!P!2&30201&F1&B1'}
        self.plan['original']['categories'].append(second)
        self.plan['changes'][second['group_key']]={'subject':'3029901','subject_name':'学生活动费'}
        self.c['expense_categories'].append({'group':'其他发票','subject':'3029901','subject_name':'学生活动费'})
        source=self.source+"\nif(target.length!==1)throw Error('CATEGORIES_API_TARGET_NOT_UNIQUE');\nphase='select';await execute("
        (self.root/'native-stage-adapter.js').write_text(source)
        expected={k:self.plan[k]for k in ['original','changes','definition_sha256']}
        p=Path(self.saved['script']);p.write_text('(async()=>{\n'+source+'\nreturn await reimbursementCategoriesSave('+json.dumps({**self.c,'expected_plan':expected},ensure_ascii=False)+');\n})()');self.saved['source_sha256']=digest(p)
        p=Path(self.read['script']);p.write_text('(async()=>{\n'+source+'\nreturn await reimbursementCategoriesPrepare('+json.dumps(self.c,ensure_ascii=False)+');\n})()');self.read['source_sha256']=digest(p)
        self.saved['result'].update(error='CATEGORIES_API_TARGET_NOT_UNIQUE',failed_phase='initialize',native_response=None,
            completed=[{'group_key':first['group_key'],'subject':'3029901'}],native_responses=[{'phase':phase,'status':'pass'}for phase in ['initialize','select','save','initialize']],
            requests=[{'status':'received'}for _ in range(8)])
        self.read['result']=copy.deepcopy(self.plan)
        changed=self.read['result']['original']['categories'][0];changed.update(subject='3029901',subject_name='学生活动费',parameters='纸制品!P!1&3029901&F1&B1')
        proof=verify_categories_ack(self.c,self.plan,self.saved,self.read,'needs_correction')
        self.assertTrue(proof['partial_saved']);self.assertEqual(proof['remaining_groups'],1)
        for change in ['unplanned_second','unknown_response','missing_success','wrong_prefix']:
            r=copy.deepcopy(self.read);s=copy.deepcopy(self.saved)
            if change=='unplanned_second':r['result']['original']['categories'][1]['subject']='3029901'
            if change=='unknown_response':s['result']['requests'][0]['status']='dispatched'
            if change=='missing_success':s['result']['native_responses'][2]['status']='judge'
            if change=='wrong_prefix':s['result']['completed'][0]['group_key']=second['group_key']
            with self.subTest(change=change),self.assertRaises(ValueError):verify_categories_ack(self.c,self.plan,s,r,'needs_correction')

if __name__=='__main__':unittest.main()
