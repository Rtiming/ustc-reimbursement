import json,tempfile,unittest,sys
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from finance_note_files import source_files,attachment_target,command,verify_resume_progress,rebuild_reuse
from finance_native_create import ref


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name)
        self.file=self.p/'support.pdf';self.file.write_bytes(b'support')
        self.meta={**ref(self.file),'size':7,'name':'support.pdf'}
        self.manifest=self.p/'manifest.json';self.write(self.manifest,{'schema':'ustc-other-attachments-v1','case_id':'case','files':[self.meta]})
        self.case=self.p/'case.json';self.write(self.case,{'material_context':{'other_attachments_manifest':ref(self.manifest)}})
        self.invoices=self.p/'invoices.json';self.write(self.invoices,{'original_files':[]})
        self.service=SimpleNamespace(material_path=lambda p:Path(p));self.paths={'case':self.case,'invoices':self.invoices}

    def tearDown(self):self.tmp.cleanup()
    def write(self,p,x):p.write_text(json.dumps(x))
    def test_plain_auxiliary_source_accepted(self):
        _,rows=source_files(self.service,'case',self.paths);self.assertEqual(rows,[self.meta])
    def test_rebuild_reuse_requires_same_expenses_owner_serial_and_complete_prior_ack(self):
        import copy
        old=self.p/'old';old.mkdir();form=self.p/'form.json';self.write(form,{'serial':'200','amount':'10.00'})
        oldform=old/'form.json';self.write(oldform,{'serial':'100','amount':'10.00'})
        authority=self.p/'authority.json';self.write(authority,{'case_id':'case','source_case':'former','former_serial':'100','same_expenses_reused':True,'user_cancellation_confirmation':'cancelled'})
        self.write(self.case,{'material_context':{'rebuild_source':ref(authority)}});self.paths['form']=form
        config=old/'input.json';self.write(config,{'case_id':'former','serial':'100','expected_userid':'TEST001','source_files':[self.meta]})
        self.write(old/'request.json',{'operation':'invoice','parameters':{'action':'attachments-save'}})
        ack={'status':'operator_readback_recorded','outcome':'saved','verification':{'input':ref(config)},'native_note_files_readback':{'case_id':'former','serial':'100','outcome':'saved','independent_http_readback':True,'files':[{'meta':self.meta,'filecode':'a'*32,'sha256':self.meta['sha256'],'verified':True}]}}
        self.write(old/'operator_readback_ack.json',ack)
        service=SimpleNamespace(resolve=lambda cid:(None,{'form':oldform}),job_folder=lambda cid,jid:old)
        source={'case_id':'former','job_id':'prior'}
        self.assertEqual(rebuild_reuse(service,'case',self.paths,source,[self.meta],'TEST001')['existing_files'][0]['filecode'],'a'*32)
        for mode in ['owner','serial','unverified','partial','other_source']:
            bad=copy.deepcopy(ack);src=dict(source);who='TEST001'
            if mode=='owner':who='OTHER'
            elif mode=='serial':bad['native_note_files_readback']['serial']='999'
            elif mode=='unverified':bad['native_note_files_readback']['files'][0]['verified']=False
            elif mode=='partial':bad['native_note_files_readback']['files']=[]
            else:src['case_id']='unrelated'
            self.write(old/'operator_readback_ack.json',bad)
            with self.subTest(mode=mode),self.assertRaises(ValueError):rebuild_reuse(service,'case',self.paths,src,[self.meta],who)
    def test_resume_requires_original_prefix_and_verified_uploaded_bytes(self):
        import copy,hashlib
        c={'case_id':'case','serial':'100','expected_userid':'TEST001','token':'fixed','source_files':[self.meta]}
        f={'meta':self.meta,'phase':'staging','received':3,'filecode':None,'prefix_sha256':hashlib.sha256(b'sup').hexdigest()}
        p={'ok':True,'complete':True,'action':'note-files-progress',**{k:c[k]for k in ['case_id','serial','expected_userid','token']},'save_dispatched':False,'system_write':False,'files':[f]}
        self.assertEqual(verify_resume_progress(c,p),[(0,3)])
        for mode in ['unknown_upload','wrong_prefix','save_dispatched','wrong_case','missing_file']:
            bad=copy.deepcopy(p)
            if mode=='unknown_upload':bad['files'][0]['phase']='upload_requested'
            elif mode=='wrong_prefix':bad['files'][0]['prefix_sha256']='0'*64
            elif mode=='save_dispatched':bad['save_dispatched']=True
            elif mode=='wrong_case':bad['case_id']='other'
            else:bad['files']=[]
            with self.subTest(mode=mode),self.assertRaises(ValueError):verify_resume_progress(c,bad)
        p['files'][0].update(phase='upload_received',received=7,filecode='a'*32,sha256=self.meta['sha256'],verified=True)
        self.assertEqual(verify_resume_progress(c,p),[])
        p['files'][0]['verified']=False
        with self.assertRaises(ValueError):verify_resume_progress(c,p)
    def test_invoice_source_rejected(self):
        self.write(self.invoices,{'original_files':[ref(self.file)]})
        with self.assertRaises(ValueError):source_files(self.service,'case',self.paths)
    def test_changed_source_rejected(self):
        self.file.write_bytes(b'changed')
        with self.assertRaises(ValueError):source_files(self.service,'case',self.paths)
    def test_other_case_rejected(self):
        with self.assertRaises(ValueError):source_files(self.service,'other',self.paths)

    def test_only_matching_native_prior_file_mirror_is_updated(self):
        original={'t.SPEC_FILE':'OLD','t.preticket':'OLD','t.spec_response':'old text'}
        saved={'native_save':{'original':original},'target':{**original,'t.SPEC_FILE':'OLD|NEW','t.spec_response':'new text'}}
        target=attachment_target(saved);self.assertEqual(target['t.preticket'],'OLD|NEW');self.assertEqual(target['t.spec_response'],'new text')
        self.assertEqual(saved['target']['t.preticket'],'OLD')
        original['t.preticket']='UNRELATED'
        self.assertEqual(attachment_target(saved)['t.preticket'],'OLD')

    def test_pruning_misbound_references_requires_saved_bytes_and_empty_baseline(self):
        form=self.p/'form.json';self.write(form,{'serial':'100','amount':'1.00','expected_userid':'TEST001','explanations':{'general':'Support'}})
        paths={**self.paths,'form':form};old=self.p/('j_'+'1'*24);base=self.p/('j_'+'2'*24);old.mkdir();base.mkdir()
        file={'meta':self.meta,'filecode':'A'*32,'verified':True,'sha256':self.meta['sha256']}
        keep='A'*32+'&support.pdf&.pdf&WF_YBX';expected='B'*32+'&wrong.pdf&.pdf&WF_YBX|'+keep
        self.write(old/'request.json',{'operation':'invoice','parameters':{'action':'attachments-save'},'execute':True})
        self.write(old/'operator_readback_ack.json',{'status':'operator_readback_recorded','outcome':'saved','native_note_files_readback':{'outcome':'saved','uploaded_files_count':1,'files':[file]}})
        self.write(old/'output.json',{'dispatch_intent_at_utc':'2026-11-05T14:00:00+00:00','result':{'ok':True,'save_dispatched':True,'case_id':'case','serial':'100','expected_userid':'TEST001','files':[file],'target':{'t.SPEC_FILE':expected}}})
        self.write(base/'request.json',{'operation':'business','execute':False,'parameters':{'domain':'notes'}})
        baseline={'phase':'script_completed','executed_at_utc':'2026-11-05T12:00:00+00:00','result':{'action':'bill-read','domain':'notes','complete':True,'system_write':False,'case_id':'case','serial':'100','expected_userid':'TEST001','sections':[{'funcno':'76','kind':'form','rows':[{'SPEC_FILE':''}]}]}}
        self.write(base/'output.json',baseline)
        service=SimpleNamespace(python=sys.executable,material_path=lambda p:Path(p),resolve=lambda cid:(self.p/'operator.json',paths),job_folder=lambda cid,jid:self.p/jid)
        req={'case_id':'case','execute':True,'request_id':'repair','parameters':{'action':'attachments-save','tab_id':'9','job_id':old.name,'repair_baseline_job_id':base.name}}
        folder=self.p/'repair';folder.mkdir()
        with patch.dict('os.environ',{'REIMBURSEMENT_EXPECTED_USERID':'TEST001'}):command(service,req,folder)
        frozen=json.loads((folder/'note-files-input.json').read_text());self.assertEqual(frozen['attachment_ref_repair']['expected_original'],expected);self.assertEqual(len(frozen['existing_files']),1)
        for mode in ['nonempty','othercase','unfinished']:
            bad=json.loads(json.dumps(baseline))
            if mode=='nonempty':bad['result']['sections'][0]['rows'][0]['SPEC_FILE']='existing legitimate file'
            elif mode=='othercase':bad['result']['case_id']='other'
            else:bad['phase']='dispatched'
            self.write(base/'output.json',bad);out=self.p/mode;out.mkdir()
            with self.subTest(mode=mode),patch.dict('os.environ',{'REIMBURSEMENT_EXPECTED_USERID':'TEST001'}),self.assertRaises(ValueError):command(service,req,out)

    def test_owner_authorized_replace_requires_fresh_exact_baseline(self):
        from datetime import datetime,timezone,timedelta
        form=self.p/'form.json';self.write(form,{'serial':'100','amount':'1.00','expected_userid':'TEST001','explanations':{'general':''}})
        paths={**self.paths,'form':form};base=self.p/('j_'+'3'*24);base.mkdir()
        old={'filecode':'C'*32,'name':'01_old.pdf','sha256':'d'*64};spec='C'*32+'&01_old.pdf&.pdf&WF_YBX'
        authority=self.p/'replace.json'
        good={'schema':'ustc-attachment-replace-user-authority-v1','case_id':'case','serial':'100','user_text':'看过了，换吧','replaced_files':[old],'baseline_job_id':base.name}
        self.write(authority,good)
        self.write(base/'request.json',{'operation':'business','execute':False,'parameters':{'domain':'notes'}})
        now=datetime.now(timezone.utc)
        baseline={'phase':'script_completed','executed_at_utc':now.isoformat(),'result':{'action':'bill-read','domain':'notes','complete':True,'system_write':False,'case_id':'case','serial':'100','expected_userid':'TEST001','sections':[{'funcno':'76','kind':'form','rows':[{'SPEC_FILE':spec}]}]}}
        self.write(base/'output.json',baseline)
        def material(value):
            if Path(value).suffix.lower()=='.json':raise ValueError('material_format')
            return Path(value)
        service=SimpleNamespace(python=sys.executable,material_path=material,resolve=lambda cid:(self.p/'operator.json',paths),job_folder=lambda cid,jid:self.p/jid)
        req={'case_id':'case','execute':True,'request_id':'replace','parameters':{'action':'attachments-save','tab_id':'9','replace_authority':str(authority)}}
        folder=self.p/'replace';folder.mkdir()
        with patch.dict('os.environ',{'REIMBURSEMENT_EXPECTED_USERID':'TEST001'}):command(service,req,folder)
        frozen=json.loads((folder/'note-files-input.json').read_text())
        self.assertEqual(frozen['attachment_ref_repair']['expected_original'],spec);self.assertNotIn('existing_files',frozen);self.assertEqual(frozen['source_files'],[self.meta])
        cases={'drift':('base',lambda b:b['result']['sections'][0]['rows'][0].update(SPEC_FILE=spec+'|'+'E'*32+'&x.pdf&.pdf&WF_YBX')),
               'stale':('base',lambda b:b.update(executed_at_utc=(now-timedelta(hours=7)).isoformat())),
               'othercase':('base',lambda b:b['result'].update(case_id='other')),
               'written':('base',lambda b:b['result'].update(system_write=True)),
               'no_text':('auth',lambda a:a.update(user_text=' ')),
               'other_serial':('auth',lambda a:a.update(serial='999')),
               'same_file':('auth',lambda a:a['replaced_files'][0].update(sha256=self.meta['sha256']))}
        for mode,(kind,edit) in cases.items():
            b=json.loads(json.dumps(baseline));a=json.loads(json.dumps(good));edit(b if kind=='base'else a)
            self.write(base/'output.json',b);self.write(authority,a);out=self.p/mode;out.mkdir()
            with self.subTest(mode=mode),patch.dict('os.environ',{'REIMBURSEMENT_EXPECTED_USERID':'TEST001'}),self.assertRaises(ValueError):command(service,req,out)
        self.write(base/'output.json',baseline);self.write(authority,good)
        mixed={**req,'parameters':{**req['parameters'],'job_id':'j_'+'1'*24}};out=self.p/'mixed';out.mkdir()
        with patch.dict('os.environ',{'REIMBURSEMENT_EXPECTED_USERID':'TEST001'}),self.assertRaises(ValueError):command(service,mixed,out)


if __name__=='__main__':unittest.main()


class BrowserSourceHashTest(unittest.TestCase):
    def test_newlines_match_dispatched_text_and_reject_other_edits(self):
        from finance_note_files import matches_browser_source
        from tempfile import TemporaryDirectory
        from hashlib import sha256
        with TemporaryDirectory() as folder:
            script = Path(folder) / 'receipt.js'
            expected = 'const n=1;\nreturn n;\n'
            encoded = expected.encode('utf-8')
            receipt = {'script': str(script), 'source_sha256': sha256(encoded).hexdigest(), 'source_bytes': len(encoded)}
            for newline in (b'\r\n', b'\n'):
                script.write_bytes(encoded.replace(b'\n', newline))
                self.assertTrue(matches_browser_source(receipt, expected))
            self.assertFalse(matches_browser_source({**receipt, 'source_bytes': 1}, expected))
            script.write_text(expected.replace('n=1', 'n=2'), encoding='utf-8')
            self.assertFalse(matches_browser_source(receipt, expected))
