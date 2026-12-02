/* 批量导出与挂单清单的固定只读查询。只读学校列表与审批记录，不写入、不导航、不点按钮。 */
async function reimbursementBillBatch(c) {
  'use strict';
  const requests = [], started = performance.now();
  const http = createReimbursementHttp(c.expected_userid, {prefix: 'BILL_BATCH', requests, timeout: 30000,
    allowed: ['definition', 'query']});
  const {post} = http, {decode} = ReimbursementHttpValues;
  const QUERY = 'commonQuery_doQuery.action?funcno=';
  async function definition(winno) {
    const value = await post('loadDefinition.action?type=W', {winno, projid: 'WF_YBX'});
    if (!value || !Array.isArray(value.funcs)) throw Error('BILL_BATCH_DEFINITION');
    return value;
  }
  const finish = value => ({ok: true, action: c.action, system_write: false, business_transport: 'native_http',
    requests: requests.length, elapsed_ms: Math.round(performance.now() - started), ...value});

  if (c.action === 'list') {
    const list = await definition('70'), grid = list.funcs.find(f => String(f.funcno) === '101');
    if (!grid?.tablenames?.startsWith('(@{ybx_query_pc_package.wf_query_main_list_v1:') ||
        grid.multifields !== 't.serial_no' || !Array.isArray(grid.colModel)) throw Error('BILL_BATCH_LIST_DEFINITION');
    const needed = ['t.serial_no', 't.REQ_INFO', 't.status', 't.status_name', 't.total_amt', 't.abst', 't.lc_finish'];
    if (needed.some(name => !grid.colModel.some(col => col.name === name))) throw Error('BILL_BATCH_LIST_COLUMNS');
    const native = Object.fromEntries(String(http.contextCopy().get('0-YBSTATUS') || '').split(',')
      .map(item => item.split('|')).filter(pair => pair.length === 2));
    if (!Array.isArray(c.queries) || !c.queries.length || c.queries.length > 12) throw Error('BILL_BATCH_QUERY_SCOPE');
    // 这些都是只读查询；每条约8秒，串行读10条要一分多钟，限4路并发。
    async function readQuery(query) {
      if (!['USER', 'PROJ'].includes(query.scope) || typeof query.status !== 'string') throw Error('BILL_BATCH_QUERY_SCOPE');
      // 账号没有的状态选项不算错误，如实标记跳过，避免把“查不了”写成“没有挂单”。
      if (query.status && !Object.hasOwn(native, query.status)) return {...query, skipped: true, rows: []};
      const at = performance.now();
      const {data: context, set} = http.contextCopy();
      for (const token of grid.tablenames.matchAll(/#99-([^#]+)#/g)) set('99-' + token[1], '');
      set('99-t.cx_type', query.scope); set('99-t.status', query.status);
      set('61-mainlist_params', 'BX_YBXALL'); set('101-COND', ''); set('101-CONDOBJ', []); set('101-CURRPAGE', 1);
      const rows = [], serials = new Set();
      let count = null, pages = null;
      for (let page = 1; page <= (pages ?? 1); page++) {
        const reply = await post(QUERY + '101&projid=WF_YBX&needcount=true', {_search: false, nd: Date.now(), page,
          rows: '100', sidx: '', sord: '', userData: JSON.stringify(context), itemArr: '', sectionArr: ''});
        const records = Number(reply?.records), total = Number(reply?.total);
        if (!Number.isSafeInteger(records) || records < 0 || records > 5000 || !Number.isSafeInteger(total) ||
            total < 0 || total > 50 || !Array.isArray(reply.rows) || count !== null && (count !== records || pages !== total))
          throw Error('BILL_BATCH_INCOMPLETE_PAGES');
        if (page === 1) {count = records; pages = total;}
        for (const item of reply.rows) {
          if (!Array.isArray(item.cell) || item.cell.length !== grid.colModel.length) throw Error('BILL_BATCH_ROW_COLUMNS');
          const row = Object.fromEntries(grid.colModel.map((col, i) => [col.name, decode(item.cell[i])]));
          if (!/^\d+$/.test(row['t.serial_no']) || serials.has(row['t.serial_no'])) throw Error('BILL_BATCH_ROW_IDENTITY');
          if (query.scope === 'USER' && !row['t.REQ_INFO'].startsWith(c.expected_userid + '-')) throw Error('BILL_BATCH_ROW_OWNER');
          serials.add(row['t.serial_no']); rows.push(row);
        }
      }
      if (rows.length !== count) throw Error('BILL_BATCH_INCOMPLETE_LIST');
      return {...query, skipped: false, records: count, ms: Math.round(performance.now() - at), rows};
    }
    const results = new Array(c.queries.length);
    let next = 0;
    await Promise.all(Array.from({length: Math.min(4, c.queries.length)}, async () => {
      while (next < c.queries.length) {const index = next++; results[index] = await readQuery(c.queries[index]);}
    }));
    return finish({native_statuses: native, results});
  }

  if (c.action === 'checklog') {
    const columns = ['t.all_info', 't.node_name', 't.appinfo', 't.operator', 't.op_name', 't.op_comment', 't.op_date', 't.signbase', 't.node_id', 't.collab_type'];
    const table = '(@{ybx_lc_get_checklog_by_spjm:#61-serialno#;#0-userinfo.userid#;#61-wf_name#}@) t,(@{ybx_lc_get_checklog_by_spjm:#61-serialno#;#0-userinfo.userid#}@) t';
    const native = (await definition('76')).funcs.find(f => String(f.funcno) === '1816');
    if (native?.tablenames !== table || JSON.stringify(native.colModel?.map(v => v.name)) !== JSON.stringify(columns))
      throw Error('BILL_BATCH_CHECKLOG_DEFINITION');
    if (!Array.isArray(c.items) || c.items.length > 300) throw Error('BILL_BATCH_CHECKLOG_SCOPE');
    const logs = {}, errors = {};
    for (const item of c.items) {
      if (!/^\d+$/.test(item.serial)) throw Error('BILL_BATCH_CHECKLOG_SERIAL');
      try {
        const {data: context, set} = http.contextCopy();
        set('61-serialno', item.serial); set('61-wf_name', item.workflow || '');
        set('1816-COND', ''); set('1816-CONDOBJ', []); set('1816-CURRPAGE', 1);
        const reply = await post(QUERY + '1816&projid=WF_YBX&needcount=true', {_search: false, nd: Date.now(), page: 1,
          rows: '100', sidx: '', sord: '', userData: JSON.stringify(context), itemArr: '', sectionArr: ''});
        if (!Array.isArray(reply?.rows) || Number(reply.records) !== reply.rows.length) throw Error('BILL_BATCH_CHECKLOG_INCOMPLETE');
        logs[item.serial] = reply.rows.map(row => Object.fromEntries(columns.map((col, i) => [col, decode(row.cell[i])])));
      } catch (error) {
        // 单张审批记录读不到不影响理由正文；身份变化必须中止整批。
        if (/IDENTITY_CHANGED/.test(String(error.message))) throw error;
        errors[item.serial] = String(error.message);
      }
    }
    return finish({logs, errors});
  }
  throw Error('BILL_BATCH_ACTION');
}
