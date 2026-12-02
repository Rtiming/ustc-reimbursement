"""端到端自动化流水线：收件巡检 → 批次导入 → 全量刷新（归并/分类/消费类目/全链/SQLite/看板） → 跨源漏报核查 → 行动清单。

默认只读预览；加`--apply`后落盘并留存运行回执。外部归档节点不可达时不阻断本地刷新，明确区分状态。
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from . import digest as DG
from . import store
from .insights import cutoff_date

from . import api
from .store import FlowError, now, receipt


def run(ctx: dict, *, batch: str = '', since: str = '', with_chat: bool = False,
        with_index: bool = False, min_amount: Decimal = Decimal('50'), apply: bool = False,
        take_lock: bool = False, as_of=None) -> dict:
    steps, problems = {}, []
    stage = ['lock']
    try:
        with store.write_lock(ctx['home'], ctx['device'], take_lock) if apply else store.read_snapshot(ctx['home']):
            report = _run(dict(ctx, config=store.load_config(ctx['home'])), batch, since, with_chat, with_index,
                          min_amount, apply, cutoff_date(as_of), steps, problems, stage)
            if apply:
                report['receipt'] = str(receipt(ctx['home'], 'pipeline', report))
            return report
    except Exception as exc:
        progressed = bool(steps) and apply
        if isinstance(exc, api.GenerationCheckError):
            steps['check'] = exc.result
            problems.extend(_problem(batch, 'check', reason) for reason in exc.result['errors'])
        else:
            problems.append(_problem(batch, stage[0], str(exc)))
        return dict(applied=apply, steps=steps, problems=problems,
                    status='partial' if progressed else 'blocked' if isinstance(exc, FlowError) else 'error')


def _problem(item, stage, reason):
    return dict(item=item or stage, stage=stage, reason=reason, original=reason, next_step='核对该步骤的输入后重试')


def _run(ctx, batch, since, with_chat, with_index, min_amount, apply, cutoff, steps, problems, stage):
    stage[0] = "intake"
    actions: list[dict] = []

    # 1. 可选：邮件归档拉取新账单附件
    if batch and since:
        try:
            mail_res = api.intake_mail(ctx, batch, since, None, apply=apply)
            steps['intake_mail'] = {'status': 'ok', **mail_res}
            if mail_res.get('new', 0) > 0:
                actions.append({'priority': 'P1', 'topic': '新账单邮件',
                                'detail': f'发现{mail_res["new"]}个新账单附件（批次{batch}）'})
        except FlowError as exc:
            problems.append(_problem(batch, 'intake_mail', str(exc)))
            steps['intake_mail'] = {'status': 'unavailable', 'reason': str(exc)}
            actions.append({'priority': 'P2', 'topic': '邮件归档暂不可达', 'detail': str(exc)})

    # 2. 可选：检查收件批次并导入未导入账单
    batch_dir = store.safe_child_path(ctx['home'] / '收件', batch, label='批次名') if batch else None
    if batch_dir and not batch_dir.is_dir() and not since:
        raise FlowError(f'没有这个收件批次：{batch}')
    if batch and batch_dir and batch_dir.is_dir():
        st_res = api.intake_status(ctx, batch, apply=apply)
        steps['intake_status'] = st_res
        for item in st_res.get('pending', []):
            problems.append(_problem(item, 'intake_status', '原件缺失或尚待解压'))
        if st_res.get('pending'):
            actions.append({'priority': 'P2', 'topic': '批次待解压或缺失原件',
                            'detail': f'{len(st_res["pending"])}项待处理：{"、".join(st_res["pending"][:5])}'})
        imp_res = api.intake_import(ctx, batch, apply=apply)
        steps['intake_import'] = {
            'files': len(imp_res['files']), 'new_total': imp_res['new_total'],
            'unrecognized': imp_res['unrecognized'], 'applied': imp_res['applied'],
        }
        for entry in imp_res['unrecognized']:
            problems.append(_problem(entry['file'], 'intake_import', entry['reason']))
        if imp_res['unrecognized']:
            actions.append({'priority': 'P3', 'topic': '存在未识别格式的收件文件',
                            'detail': f'{len(imp_res["unrecognized"])}个文件未自动匹配解析器'})

    # 3. 刷新全链＋消费类目＋SQLite＋分析报告
    stage[0] = 'refresh'
    inputs = api._inputs(ctx, cutoff) if apply else None
    manifest = store.generation(ctx['home'])
    cached = apply and api._valid_generation(ctx['home'], manifest, inputs)
    publish = apply and not cached
    generation = 'gen-' + uuid.uuid4().hex if publish else manifest.get('generation_id', '')
    snapshot = api._snapshot(ctx, as_of=cutoff, generation_id=generation, use_cache=cached, apply=publish)
    state, cc_res, audit_res, analysis = snapshot
    generation = state['generation_id']
    if publish:
        ref_res = api._publish(ctx, snapshot, inputs)
    elif cached:
        ref_res = dict(manifest['summary'], cache_hit=True)
    else:
        ref_res = api._preview(snapshot)
    steps['analyze'] = {'personal': analysis['slices']['全部']['personal']}
    steps['refresh'] = ref_res

    # 4. 四源跨源漏报与重复核查
    stage[0] = 'crosscheck'
    canonical_cc = cc_res
    if with_chat or min_amount != Decimal('50'):
        cc_res = api.CC.run(state, ctx['config'], with_chat=with_chat, min_amount=min_amount)
    state['_pipeline_crosscheck'] = canonical_cc
    steps['crosscheck'] = cc_res['summary']
    chat = cc_res['chat_archive']
    if with_chat and chat['status'] != 'ok':
        problems.append(_problem('chat_archive', 'crosscheck', chat.get('reason') or chat['status']))
    p1 = cc_res['summary'].get('by_priority', {}).get('P1_高置信漏报')
    if p1 and p1['count']:
        actions.append({'priority': 'P1', 'topic': '疑似漏报销高置信项',
                        'detail': f'{p1["count"]}笔共{p1["net_amount"]}元待确认是否漏登记台账'})
    p3 = cc_res['summary'].get('by_priority', {}).get('P3_疑似已报待核对')
    if p3 and p3['count']:
        actions.append({'priority': 'P2', 'topic': '疑似已报销待归并项',
                        'detail': f'{p3["count"]}笔共{p3["net_amount"]}元在台账/学校单据有近似记录，可核对后link-add'})
    if cc_res['summary'].get('claim_diffs'):
        actions.append({'priority': 'P2', 'topic': '报销单明细差额',
                        'detail': f'{cc_res["summary"]["claim_diffs"]}张报销单本地明细与申报额存在差额'})

    stage[0] = 'digest'
    steps['health_score'] = audit_res.get('health_score')
    steps['audit'] = audit_res
    digest = DG.write_monthly_digest if apply else DG.build_monthly_digest
    steps['monthly_digest'] = digest(ctx['home'], state, ctx['config'], audit=audit_res, as_of=cutoff)
    if with_index and apply:
        stage[0] = 'index'
        from . import indexer
        steps['search_index'] = indexer.build_index(ctx['home'], ctx['profile'], ctx['config'], state=state)
    stage[0] = 'check'
    chk_res = api.K.run(ctx['home'], state['view'], verify_sha=apply)
    for reason in chk_res['errors']:
        problems.append(_problem(batch, 'check', reason))
    steps['check'] = {'ok': chk_res['ok'], 'errors': chk_res['errors'], 'warnings': chk_res['warnings'][:10]}
    if not chk_res['ok']:
        actions.append({'priority': 'P0', 'topic': '数据自检不通过',
                        'detail': f'{len(chk_res["errors"])}项错误：{"；".join(chk_res["errors"][:3])}'})

    report = {
        'status': 'partial' if problems else 'complete', 'problems': problems,
        'generation_id': generation, 'as_of': cutoff, 'generated_at': now(),
        'applied': apply,
        'batch': batch,
        'action_digest': actions,
        'steps': steps,
        'top_findings': cc_res['findings'][:15],
    }
    return report
