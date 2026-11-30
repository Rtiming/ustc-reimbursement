"""Budget warning scope and pre-injection recovery stay bound to the original intent."""
import copy
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from finance_funding_confirmation import warning,rejected_before_injection,script,next_action
from finance_native_stage import verify_funding_context_rejection


class FundingConfirmationTests(unittest.TestCase):
    def test_warning_requires_matching_user_confirmed_amount_project_and_serial(self):
        authority={'serial':'123','project':'WW1000000001','amount':'10.00','overrun':'2.00','user_text':'继续保存'}
        raw='afterjslocal(dialog:多项目推荐报错;dialogmsg:项目WW1000000001预算项支出分配报销金额：10.00元，超支2.00元;dialogbutton:继续保存FUNCUUIDFUNC多项目推荐报错!P!123 !P!N,重新选择FUNCNULL;)'
        saved={'phase':'script_completed','result':{'error':'FUNDING_API_RESPONSE_CONTEXT','save_dispatched':True,'responses':[{'name':'save','text':raw}]}}
        self.assertEqual(warning(saved,authority),'多项目推荐报错!P!123 !P!N')
        wrapped=copy.deepcopy(saved);wrapped['result']['responses'][-1]['text']+='@'
        self.assertEqual(warning(wrapped,authority),'多项目推荐报错!P!123 !P!N')
        wrapped['result']['responses'][-1]['text']+='@'
        with self.assertRaises(ValueError):warning(wrapped,authority)
        for field,value in [('serial','124'),('project','OTHER'),('amount','11.00'),('overrun','3.00'),('user_text','')]:
            with self.subTest(field=field),self.assertRaises(ValueError):
                warning(saved,{**authority,field:value})

    def test_guidance_reuses_exact_authority_and_never_reconfirms_a_dispatched_or_old_job(self):
        job='j_'+'a'*24
        authority={'serial':'123','project':'WW1000000001','amount':'10.00','overrun':'2.00','user_text':'继续保存','save_job':job}
        raw='afterjslocal(dialog:多项目推荐报错;dialogmsg:项目WW1000000001预算项支出分配报销金额：10.00元，超支2.00元;dialogbutton:继续保存FUNCUUIDFUNC多项目推荐报错!P!123 !P!N,重新选择FUNCNULL;)'
        envelope={'phase':'script_completed','result':{'error':'FUNDING_API_RESPONSE_CONTEXT','save_dispatched':True,'responses':[{'name':'save','text':raw}]}}
        pending={'operation':'step:funding','case_id':'fixture','serial':'123','output_directory':'/private/jobs/'+job}
        form={'amount':'10.00','funding':[{'code':'WW1000000001'}],'expected_userid':'TEST001'}
        action=next_action(envelope,authority,pending,job,'fixture','99',form)
        self.assertEqual(action['tool'],'reimbursement_stage')
        self.assertEqual(action['arguments']['warning_job_id'],job)
        self.assertTrue(action['arguments']['execute'])
        self.assertEqual(next_action(envelope,{},pending,job,'fixture','99',form)['tool'],'reimbursement_result')
        sent={**pending,'funding_confirmation':{'path':'original'}}
        self.assertEqual(next_action(envelope,authority,sent,job,'fixture','99',form)['tool'],'reimbursement_business')
        self.assertIsNone(next_action(envelope,authority,{},job,'fixture','99',form))
        self.assertIsNone(next_action(envelope,authority,pending,'j_'+'b'*24,'fixture','99',form))

    def test_native_confirmation_carries_case_context_and_does_not_claim_persistence(self):
        protocol=(Path(__file__).resolve().parents[1]/'tools/finance_native_protocol.js').read_text()
        adapter=protocol+"""
async function reimbursementFundingBuild(c){return{report:c.original_prepared};}
function createReimbursementHttp(){
 const data={'0-USERINFO.USERID':'TEST001'};
 return{contextCopy:()=>({data,set:(key,value)=>{data[(key.startsWith('0-')?'':'WF_YBX$')+key.toUpperCase()]=value;}}),
 post:async(url,data)=>{calls.push({url,data});
 if(url.startsWith('loadDefinition'))return{wins:[{winno:41,beforeLoadProcs:['`$f4d49885b898048c118d6c420973cc8b:#0-userinfo.userid#;#61-serialno#']}]};
 if(data.procName==='$9eed298d9fe52ffc5d3ca42a1a325ac5')return schoolReply;
 return 'pass';}};
}
"""
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'adapter.js';path.write_text(adapter)
            c={'case_id':'fixture','serial':'123','expected_userid':'TEST001','authority':{},'parameter':'多项目推荐报错!P!123 !P!N',
               'adapter':{'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()},
               'original_prepared':{k:{} for k in ['bill','original','changes','candidates','definition_sha256']},
               'prior_responses':[{'text':'passlocal(61-main_bxamt:10.00;61-ismulti_proj:N)'}]}
            for response,success,count in [('passlocal(dialogResult:pass)',True,3),('error:拒绝',False,1)]:
                js="""const vm=require('node:vm');const calls=[];
const window={dialogArr:{'多项目推荐报错':{'继续保存':'$9eed298d9fe52ffc5d3ca42a1a325ac5|#0-userinfo.userid#,#0-dialog_buttonNameParams#'}}};
(async()=>{const value=await vm.runInNewContext(SOURCE,{window,calls,schoolReply:RESPONSE});console.log(JSON.stringify({value,calls}));})().catch(e=>{console.error(e);process.exitCode=1;});""".replace('RESPONSE',json.dumps(response,ensure_ascii=False)).replace('SOURCE',json.dumps(script(c),ensure_ascii=False))
                output=json.loads(subprocess.check_output(['node','-e',js],text=True))
                self.assertEqual(output['value']['ok'],success)
                self.assertEqual(len(output['calls']),count)
                first=json.loads(output['calls'][0]['data']['userData'])
                self.assertEqual(first['0-G0SERIALNO'],'123')
                self.assertEqual(first['WF_YBX$61-SERIALNO'],'123')
                self.assertEqual(first['WF_YBX$61-MAIN_BXAMT'],'10.00')
                if success:
                    returned=json.loads(output['calls'][-1]['data']['userData'])
                    self.assertEqual(returned['WF_YBX$DIALOGRESULT'],'pass')
                    self.assertFalse(output['value']['persistent_funding_verified'])

    def test_transport_timeout_does_not_allow_a_second_confirmation(self):
        saved={'phase':'unknown','result':{'injection_acknowledged':False,'error':'Mac财务桥拒绝/失败：frozen_tab_not_woken'}}
        self.assertTrue(rejected_before_injection(saved))
        for change in [{'phase':'script_completed'},{'injection_acknowledged':True},{'result':{'injection_acknowledged':True,'error':'frozen_tab_not_woken'}},{'result':{'injection_acknowledged':False,'error':'timeout'}}]:
            self.assertFalse(rejected_before_injection({**saved,**change}))

    def test_completed_rejection_must_preserve_the_complete_persistent_bill_and_budget(self):
        c={'bound_procedures':True,'case_id':'fixture','serial':'123','expected_userid':'TEST001'}
        bill={'t.status':'-99','t.lc_finish':'F','t.total_amt':'10.00','t.uni_prj_code':'OLD'}
        plan={'bill':bill,'original':{'budget_rows':[]},'changes':{'projects':['NEW']},'candidates':[],'definition_sha256':'test'}
        saved={'result':{'ok':False,'state':'unknown_save_readback_required','save_dispatched':True,'prepared':plan,'error':'FUNDING_API_RESPONSE_CONTEXT','steps':[{'name':'initialize','state':'accepted'},{'name':'save','state':'dispatched'}]}}
        body={'ok':True,'complete':True,'action':'bill-read','domain':'categories','system_write':False,'business_transport':'native_http',**{k:c[k] for k in ['case_id','serial','expected_userid']},'bill':bill,'sections':[{'funcno':'307','kind':'grid','complete':True,'rows':[]}]}
        read={'phase':'script_completed','result':body}
        self.assertTrue(verify_funding_context_rejection(c,plan,saved,read)['repair_required'])
        for change in ['bill','budget','scope']:
            bad=copy.deepcopy(read)
            if change=='bill':bad['result']['bill']['t.uni_prj_code']='NEW'
            if change=='budget':bad['result']['sections'][0]['rows']=[{}]
            if change=='scope':bad['result']['serial']='124'
            with self.subTest(change=change),self.assertRaises(ValueError):
                verify_funding_context_rejection(c,plan,saved,bad)


if __name__=='__main__':
    unittest.main()
