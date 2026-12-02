/* Fixed first-stage international travel draft. Payment and funding are later stages. */
async function legacyOverseasCreate(plan, execute, amend = null) {
  const $ = window.jQuery;
  const folder = '/WF_YB4_6/';
  const project = 'WF_YB4';
  const result = (state, extra = {}) => JSON.stringify({
    state, ok: ['legacy_draft_prepared', 'legacy_draft_order_returned'].includes(state), ...extra,
  });
  const identity = () => location.origin === 'https://cwzh.ustc.edu.cn' &&
    location.pathname === folder + 'main.jsp' && $?.getProjID?.() === project &&
    $.UC?.bindData?.('#0-userinfo.userid#') === plan.expected_userid;
  if (!identity()) return result('legacy_identity_mismatch');
  if ($.page?.options?.pageParamURL !== 'loadDefinition.action?type=W' ||
      $.page?.options?.btnEventURL !== 'commonUpdate_responseButtonEvent.action' ||
      $.F?.options?.formParamURL !== 'loadDefinition.action?type=F' ||
      $.grid?.options?.gridParamURL !== 'loadDefinition.action?type=Q' ||
      $.grid?.options?.doQueryURL !== 'commonQuery_doQuery.action')
    return result('legacy_definition_route_changed');

  const post = (path, data, dataType = 'json') => new Promise((resolve, reject) =>
    $.ajax({url: folder + path, type: 'POST', data, dataType, async: true, timeout: 6000})
      .done(resolve).fail(xhr => reject(Number(xhr?.status) || 0)));
  const definition = (kind, number) => post('loadDefinition.action?type=' + kind,
    {projid: project, [kind === 'W' ? 'winno' : 'funcNo']: number});
  const single = value => Array.isArray(value) && value.length === 1 ? value[0] : value;
  const context = $.UC.userData;
  const page = (number, rows, data, count) => post(
    'commonQuery_doQuery.action?funcno=' + number + '&projid=' + project + (count ? '&needcount=true' : ''),
    {_search: false, nd: Date.now(), page: 1, rows: String(rows), sidx: '', sord: '',
      userData: JSON.stringify(data), itemArr: '', sectionArr: ''});
  const rowsOf = (table, response, expected) => {
    const fields = table?.colModel?.map(field => field.name);
    if (!Array.isArray(fields) || !expected.every(field => fields.indexOf(field) >= 0) ||
        !Array.isArray(response?.rows) || response.rows.some(row => !Array.isArray(row.cell) ||
          row.cell.length !== fields.length)) throw Error('legacy_grid_shape_changed');
    return response.rows.map(row => Object.fromEntries(
      expected.map(field => [field, String(row.cell[fields.indexOf(field)] ?? '')])));
  };
  const cents = text => /^\d{1,9}\.\d{2}$/.test(text) ? BigInt(text.replace('.', '')) : null;
  let stage = 'office_status';
  let dispatched = false;
  try {
    let prior = null;
    if (amend) {
      prior = JSON.parse(await legacyOverseasReadBoundOrder(amend.plan, amend.order_id));
      if (!prior.ok || !prior.expense_record_id || prior.expense_record_id !== amend.expense_record_id ||
          !prior.expense_group_known || !identity()) return result('legacy_existing_expense_not_verified',{dispatched});
    }
    const close = await post('YB4_getCloseTime.action', {});
    if (!close || typeof close !== 'object' || close.closeFlag === 'T')
      return result('legacy_filing_closed', {dispatched});
    stage = 'definition';
    const shell = await definition('W', '11338');
    const button = shell?.wins?.find(win => String(win.winno) === '11361')?.func_btns?.find(b => b.caption === '下一步');
    if (!button || button.check_func !== '@' || button.call_proc !== true || button.pre_check !== false ||
        button.post_check !== true || button.sign_enabled !== false || button.wf_enabled ||
        JSON.stringify(button.procs) !== JSON.stringify([plan.procedure]) ||
        !button.acts?.includes("中国科学技术大学支付方式':11520")) return result('legacy_draft_definition_changed', {dispatched});
    if ($.UC.bindData('#0-jk#') === 'T' || $.INIT?.bindData?.('PAYMENT_STYLE') !== '1')
      return result('legacy_draft_mode_changed', {dispatched});
    const idx = single(await definition('Q', '10161'));
    const old = await page('10161', 100, context, true);
    const oldRows = rowsOf(idx, old, ['bxo.order_id', 'bxo.order_sabstract', 'bxo.serial_no', 'bxo.order_amt']);
    if (String(idx?.funcno) !== '10161' || oldRows.length !== Number(old.records) || oldRows.length >= 100 ||
        oldRows.some(row => !/^\d+$/.test(row['bxo.order_id'])) ||
        new Set(oldRows.map(row => row['bxo.order_id'])).size !== oldRows.length)
      return result('legacy_order_index_incomplete', {dispatched});
    const duplicate = oldRows.filter(row => row['bxo.order_sabstract'].includes(plan.duplicate_term) ||
      plan.reference_serial && row['bxo.serial_no'] === plan.reference_serial ||
      amend && row['bxo.order_id'] === amend.order_id);
    if (duplicate.length) return result('legacy_draft_already_present', {dispatched,
      order_ids: duplicate.map(row => row['bxo.order_id'])});

    stage = 'traveler_directory';
    const peopleGrid = single(await definition('Q', '11641'));
    if (String(peopleGrid?.funcno) !== '11641') throw Error('legacy_people_definition_changed');
    const listed = await Promise.all(plan.travelers.map(async person => {
      const search = {...context, [project + '$10005-COMMONPARAM']:
        'USTC!PARAM!国外差旅人员名单!PARAM!' + person.person_id};
      const response = await page('11641', 50, search, true);
      const matched = rowsOf(peopleGrid, response, ['a.attr1', 'a.attr2', 'a.attr3'])
        .filter(row => row['a.attr1'] === person.person_id && row['a.attr2'] === person.name);
      if (matched.length !== 1 || /[\/#;!\r\n]/.test(matched[0]['a.attr3'])) return null;
      return [person.person_id, person.name, matched[0]['a.attr3']].join('/');
    }));
    if (listed.some(person => person === null)) return result('legacy_travelers_incomplete', {dispatched,
      matched_count: listed.filter(Boolean).length, expected_count: listed.length});

    stage = 'country_directory';
    const countryGrid = single(await definition('Q', '11860'));
    if (String(countryGrid?.funcno) !== '11860' || countryGrid.multifields !== 'yys.cc')
      throw Error('legacy_country_definition_changed');
    const countries = rowsOf(countryGrid, await page('11860', 500, context, true), ['yys.cc']);
    if (!plan.cities.every(city => countries.filter(r => r['yys.cc'] === city).length === 1))
      return result('legacy_countries_incomplete', {dispatched});

    stage = 'fields';
    const forms = {};
    for (const no of ['11242', '11244', '11245', '11246', '11247', '11249', '11261']) {
      const f = single(await definition('F', no));
      if (String(f?.funcno) !== no || !Array.isArray(f?.formFields)) throw Error('legacy_form_definition_changed');
      forms[no] = f;
    }
    const feeForm = forms['11249'].formFields.find(f => f.fieldname === 'ygcgdtl.money_type');
    const currency = /^@\$([0-9a-f]{32})\|$/.exec(feeForm?.binding_data ?? '');
    if (!currency || !/common_bindSQLDataBackend\.action/.test(String($.getDataBySqlBE)))
      throw Error('legacy_currency_definition_changed');
    const choices = await post('common_bindSQLDataBackend.action', {
      projid: project, sqlid: currency[1], cvstr: '',
    }, 'text');
    if ((choices.match(/"人民币:100"/g) ?? []).length !== 1) throw Error('legacy_currency_changed');
    const euros = [...choices.matchAll(/"(欧元:\d{1,9}(?:\.\d{1,8})?)"/g)];
    if (plan.items.some(item => item.currency === 'EUR') && euros.length !== 1)
      throw Error('legacy_euro_currency_changed');
    const split = $.global?.DATA_SPLIT_STR;
    if (typeof split !== 'string' || !split || split.length > 30 || /["\\\r\n]/.test(split))
      throw Error('legacy_multiform_encoding_changed');
    const seq = $.UC.bindData('#10005-seq_id#');
    const user = $.UC.bindData('#0-userinfo.username#');
    if (typeof user !== 'string' || !user || !/^[A-Za-z0-9_.-]{1,80}$/.test(seq))
      throw Error('legacy_base_context_incomplete');
    const args = {
      '11261-YGCGDTL.CHR_SUM': plan.amount,
      '11261-YGCGDTL.BX_GROUP_ID': prior?.expense_group_id || '',
      '10005-ORDER_ID': amend?.order_id || '-1',
      '11242-YYB.YGCG_STARTDATE': plan.start,
      '11242-YYB.YGCG_PZWH': plan.approval,
      '11242-YYB.YGCG_FJ': plan.attachments,
      '11242-YYB.YGCG_ENDDATE': plan.end,
      '11242-YYB.YGCG_DAYS': plan.days,
      '11242-YYB.YGCG_CHR_DESCRIBE': plan.description,
      '11242-YYB.YGCG_CHAGER_NAME': listed.join(';'),
      '11242-YYB.YGCG_CCGJ': plan.cities.join(';'),
      '11242-YYB.YGCG_BXSY': plan.summary,
      '11242-YYB.INVOICE_REMARK': '',
      '11242-YYB.INVOICE_AUTHED': '',
      '11242-YYB.BX_ID': prior?.expense_record_id || '',
      '0-USERINFO.USERNAME': user,
      '0-USERINFO.USERID': plan.expected_userid,
    };
    const base = ['#0-JK_XMLCONTRACTNO#', '#0-JK_XMLPAYNO#', '#0-JK_XMLPAYAMT#',
      '#0-WFSERVICETOKEN#', '#0-JK_XMLBUSINESSCODE#'].map(ref => $.UC.bindData(ref));
    if (base.some(value => typeof value !== 'string' || value !== ''))
      return result('legacy_unexpected_existing_context', {dispatched});
    args['10005-ORDER_BXL_PAGA'] = ['', '', plan.description, plan.summary, '', seq, '',
      '!HTINFO!!HTINFO!', '', '', ''].join('!!!;!!!');
    if (plan.items.some(item => cents(item.amount) === null) ||
        plan.items.reduce((total, item) => total + cents(item.amount), 0n) !== cents(plan.amount))
      return result('legacy_draft_amount_mismatch', {dispatched});
    const types = {};
    for (const [no, f] of Object.entries(forms)) {
      for (const field of f.formFields) types[no + '-' + field.fieldname.toUpperCase()] = field.datatype;
    }
    const groups = {'11244': 1, '11245': 2, '11246': 3, '11247': 4, '11249': 5};
    for (const [no, slot] of Object.entries(groups)) {
      const items = plan.items.filter(item => item.form === no);
      args[no + '-YGCGDTL.YGCG_FEE_' + slot + '_WH'] = items.map(item =>
        item.currency === 'EUR' ? item.foreign_amount : item.amount).join(split);
      args[no + '-YGCGDTL.YGCG_FEE_' + slot] = items.map(item => item.amount).join(split);
      args[no + '-YGCGDTL.MONEY_TYPE'] = items.map(item => item.currency === 'EUR' ? euros[0][1] : '人民币:100').join(split);
      // The option value advertises a quote per 100. The actual form multiplies by its per-unit input.
      args[no + '-YGCGDTL.MONEY_RATE'] = items.map(item => item.currency === 'EUR' ? item.rate_cny_per_unit : '1.00').join(split);
      args[no + '-MULTICOUNT'] = String(items.length || 1);
    }
    const parseParamsToData = refs => !refs ? '[]' : '[' + refs.split(';').map(ref => {
      const match = /^#(\d+)-([A-Za-z0-9_.-]+)#$/.exec(ref);
      const key = match?.[1] + '-' + match?.[2]?.toUpperCase();
      if (!match || typeof args[key] !== 'string') throw Error('legacy_draft_parameter_missing');
      const type = types[key] || 'CHAR';
      if (!['CHAR', 'NUMBER', 'VARCHAR2', 'DATE'].includes(type)) throw Error('legacy_draft_parameter_type');
      return '{name:' + JSON.stringify(match[2]) + ',value:' + JSON.stringify(args[key]) + ',type:' + JSON.stringify(type) + '}';
    }).join(',') + ']';
    const command = $.page.btn.generateCmd.call({parseParamsToData}, button.check_func, button.procs, null);
    if (typeof command !== 'string' || !command.startsWith('{check_func:"escape",proc0:"yb4_zgkjdx_ygcg_save",') ||
        !command.includes('wfAct:""')) throw Error('legacy_draft_command_changed');
    const fingerprint = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',
      new TextEncoder().encode(command))), byte => byte.toString(16).padStart(2, '0')).join('');
    if (!identity()) return result('legacy_identity_mismatch', {dispatched});
    if (!execute) return result('legacy_draft_prepared', {fingerprint, dispatched,
      amount: plan.amount, travelers: listed.length, existing_orders: oldRows.length});
    if (plan.prepared_fingerprint !== fingerprint) return result('legacy_draft_preflight_changed', {dispatched});
    if (!/^[a-f0-9]{32}$/.test(plan.marker ?? '')) throw Error('legacy_draft_marker_missing');
    const marker = 'reimbursement-legacy-draft:' + plan.marker;
    if (sessionStorage.getItem(marker) !== null) return result('legacy_draft_original_pending', {dispatched});
    sessionStorage.setItem(marker, JSON.stringify({phase: 'dispatching'}));
    stage = 'create_order';
    dispatched = true;
    const reply = await post('commonUpdate_responseButtonEvent.action', {cmd: command, projid: project}, 'text');
    const received = legacyDraftResponse(reply);
    const retained = typeof reply === 'string' && reply.length <= 50000 ? reply : null;
    sessionStorage.setItem(marker, JSON.stringify({phase: 'received', response: received, raw_first_stage_reply: retained}));
    return result(received.order_id && received.accepted ? 'legacy_draft_order_returned' : 'legacy_draft_write_requires_lookup',
      {dispatched, ...received, raw_first_stage_reply: retained});
  } catch (failure) {
    return result('legacy_draft_operation_failed', {dispatched, stage,
      reason: Number.isInteger(failure) ? 'http_' + failure :
        /^legacy_[a-z_]+$/.test(failure?.message) ? failure.message : 'native_failure'});
  }
}

function legacyBoundRows(text, maxRows = 1) {
  if (typeof text !== 'string' || text.length > 50000) throw Error('legacy_bound_rows_shape');
  // The legacy framework returns an object literal. Quote plain keys without executing the response.
  const strict = text.replace(/"(?:[^"\\]|\\.)*"|([,{]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)/g,
    (match, prefix, key, colon) => prefix ? prefix + JSON.stringify(key) + colon : match);
  const rows = JSON.parse(strict);
  if (!Array.isArray(rows) || rows.length > maxRows ||
      rows.some(row => !row || typeof row !== 'object' || Array.isArray(row)))
    throw Error('legacy_bound_rows_shape');
  return rows;
}

async function legacyOverseasReadBoundOrder(plan, orderId) {
  const $ = window.jQuery, project = 'WF_YB4', base = '/WF_YB4_6/';
  const state = (name, observed = {}) => JSON.stringify({state: name, ok: name === 'legacy_bound_order_verified', ...observed});
  const identity = () => location.origin === 'https://cwzh.ustc.edu.cn' &&
    location.pathname === base + 'main.jsp' && $?.getProjID?.() === project &&
    $.UC?.bindData?.('#0-userinfo.userid#') === plan.expected_userid;
  if (!identity()) return state('legacy_identity_mismatch');
  if (!/^[1-9]\d{0,31}$/.test(orderId) || $.F?.options?.formParamURL !== 'loadDefinition.action?type=F' ||
      !/common_bindSQLDataBackend\.action/.test(String($.getDataBySqlBE))) return state('legacy_bound_order_contract_missing');
  const post = (path, data, dataType) => new Promise((resolve, reject) =>
    $.ajax({url: base + path, type: 'POST', data: {projid: project, ...data}, dataType, async: true, timeout: 5500})
      .done(resolve).fail(xhr => reject(Number(xhr?.status) || 0)));
  const userName = $.UC.bindData('#0-USERINFO.USERNAME#');
  const nativeParams = {
    '#10005-BX_YGCG_PAGA#': '',
    '#0-USERINFO.USERID#': plan.expected_userid,
    '#0-USERINFO.USERNAME#': userName,
    '#10005-ORDER_ID#': orderId,
  };
  if (typeof userName !== 'string' || !userName || /\$\$|::/.test(userName)) return state('legacy_identity_mismatch');
  const bindings = {
    '11242': '$0ead1da0a8f24ab1c0ee270a5bb9d851|#10005-BX_YGCG_PAGA#,#0-USERINFO.USERID#,#0-USERINFO.USERNAME#,#10005-ORDER_ID#',
    '11261': '$bbd6c906cff515ba2e12e6a5ce895e51|#10005-ORDER_ID#',
  };
  const received = {};
  let emptyGroupDefault = false;
  try {
    for (const [funcNo, binding] of Object.entries(bindings)) {
      const native = await post('loadDefinition.action?type=F', {funcNo}, 'json');
      const form = Array.isArray(native) && native.length === 1 ? native[0] : native;
      if (String(form?.funcno) !== funcNo || form.bindSql !== binding || !identity())
        return state('legacy_bound_order_contract_changed');
      if (funcNo === '11261') emptyGroupDefault = form.formFields?.some(f =>
        f.fieldname === 'ygcgdtl.bx_group_id' && f.initdata === '' && f.datatype === 'NUMBER') === true;
      const [sql, refs] = binding.split('|');
      const cvstr = refs.split(',').map(ref => ref + '::' + nativeParams[ref]).join('$$');
      received[funcNo] = legacyBoundRows(await post('common_bindSQLDataBackend.action', {
        sqlid: sql.slice(1), cvstr,
      }, 'text'))[0];
    }
  } catch (error) {
    return state('legacy_bound_order_read_failed', {http_status: Number.isInteger(error) ? error : null});
  }
  if (!identity()) return state('legacy_identity_mismatch');
  const basic = received['11242'], amount = received['11261'];
  if (!basic || !amount) return state('legacy_bound_order_not_readable');
  const names = typeof basic.YGCG_CHAGER_NAME === 'string' ? basic.YGCG_CHAGER_NAME.split(';').filter(Boolean) : [];
  const travelersMatch = names.length === plan.travelers.length && plan.travelers.every(person =>
    names.filter(entry => {
      const [id, name] = entry.split('/');
      return id === person.person_id && name === person.name;
    }).length === 1);
  const expected = /^\d{1,9}\.\d{2}$/.test(plan.amount) ? Number(plan.amount) : NaN;
  const money = String(amount.CHR_SUM ?? '').replace(/,/g, '');
  if (basic.YGCG_BXSY !== plan.summary || !travelersMatch || !/^\d+(?:\.\d{1,2})?$/.test(money) ||
      Number(money) !== expected)
    return state('legacy_bound_order_identity_unverified', {summary_matches: basic.YGCG_BXSY === plan.summary,
      travelers_match: travelersMatch, amount_matches: Number(money) === expected});
  return state('legacy_bound_order_verified', {order_id: orderId, summary: plan.summary, amount: plan.amount,
    remark_matches_plan: Object.hasOwn(basic, 'YGCG_CHR_DESCRIBE') &&
      String(basic.YGCG_CHR_DESCRIBE ?? '').trim() === plan.description,
    travelers: plan.travelers.length, read_sources: ['11242', '11261'],
    expense_record_id: /^[1-9]\d{0,31}$/.test(String(basic.BX_ID || '').trim()) ? String(basic.BX_ID).trim() : null,
    expense_group_known: (Object.hasOwn(amount,'BX_GROUP_ID') || emptyGroupDefault) &&
      /^(?:[0-9]{1,32})?$/.test(String(amount.BX_GROUP_ID ?? '').trim()),
    expense_group_id: /^[0-9]{1,32}$/.test(String(amount.BX_GROUP_ID ?? '').trim()) ? String(amount.BX_GROUP_ID).trim() : null});
}

// The order list's own Modify Order check. Do not confirm a prompt, dispatch the
// expense save, or try a different route if the school's check declines the edit.
async function legacyOpenRemarkCorrection(plan, orderId, categoryEdit = false) {
  const bound = JSON.parse(await legacyOverseasReadBoundOrder(plan, orderId));
  const result = (state, rest = {}) => JSON.stringify({state, order_id: orderId, ...rest});
  if (!bound.ok || !bound.remark_matches_plan || (!plan.description && !categoryEdit))
    return result('legacy_original_remark_unverified');
  const $ = window.jQuery;
  const page = await new Promise(resolve => $.ajax({url:'loadDefinition.action?type=W',
    type:'POST', data:{projid:'WF_YB4',winno:'10161'}, dataType:'json', timeout:6000})
    .done(resolve).fail(() => resolve(null)));
  const buttons = page?.wins?.find(w => String(w.winno) === '10161')?.func_btns || [];
  const edit = buttons.filter(b => b.caption === '修改订单');
  const button = edit[0];
  if (edit.length !== 1 || !button.pre_check || !button.post_check || !button.call_proc ||
      button.wf_enabled || button.sign_enabled || button.procs?.length !== 0 ||
      button.check_func !== 'yb4_order_init_xiugai:#10005-seq_id#;#10005-order_id#;#0-userinfo.username#;#0-userinfo.userid#' ||
      !String(button.acts).includes("'ygcg':11338") || typeof window.yb4_wc_order?.update_new_before !== 'function' ||
      String(window.yb4_wc_order.listFuncno) !== '10161' || $.UC.bindData('#0-userinfo.userid#') !== plan.expected_userid)
    return result('legacy_modify_action_unavailable');
  // Set the same selected-order context consumed by the public list action.
  $.C.setValue('10161', 'BXO.ORDER_ID', orderId);
  window.yb4_wc_order.update_new_before();
  if ($.UC.bindData('#10005-order_id#') !== orderId || $.UC.bindData('#0-userinfo.userid#') !== plan.expected_userid)
    return result('legacy_modify_selection_unverified');
  const cmd = $.page.btn.generateCmd(button.check_func, button.procs);
  if (typeof cmd !== 'string' || !cmd.includes('yb4_order_init_xiugai'))
    return result('legacy_modify_action_unavailable');
  const reply = await new Promise(resolve => $.page.btn.call_proc(cmd, resolve, () => resolve(null)));
  return result('legacy_modify_open_reply', {reply: typeof reply === 'string' ? reply.slice(0,12000) : null});
}

async function legacyResumeRemarkEditor(plan, originalId, editId, reply) {
  const $ = window.jQuery;
  const status = state => JSON.stringify({state});
  if (!/^[1-9]\d{0,31}$/.test(originalId) || !/^[1-9]\d{0,31}$/.test(editId) || originalId === editId ||
      location.pathname !== '/WF_YB4_6/main.jsp' || $.getProjID() !== 'WF_YB4' ||
      $.UC.bindData('#0-userinfo.userid#') !== plan.expected_userid ||
      typeof reply !== 'string' || !reply.startsWith('passlocal(xmfp_jump_flag:true;o_bx_ord:13;') ||
      !reply.includes(';c_order_id:'+originalId+';c_serial_no:'+originalId+';o_serial_no:'+editId+';o_order_id:'+editId+';') ||
      !JSON.parse(await legacyOverseasReadBoundOrder(plan, editId)).remark_matches_plan)
    return status('legacy_edit_receipt_not_bound');
  if (!$.page.handleMsg(reply)) return status('legacy_edit_entry_declined');
  window.yb4_wc_order.update_new_after();
  if (window.yb4_js_var.globalData.order_update_jump_flag !== 'ygcg' ||
      String($.UC.bindData('#10005-order_id#')).trim() !== editId ||
      String($.UC.bindData('#10005-c_order_id#')).trim() !== originalId)
    return status('legacy_edit_context_unverified');
  $.page.openExternal('WF_YB4', '11338');
  return status('legacy_edit_form_opening');
}

async function legacySaveBlankRemark(plan, originalId, editId, originalText, previewHash = null) {
  if (!originalText || plan.description !== '')
    return JSON.stringify({state:'legacy_original_remark_unverified'});
  return legacySaveExpenseEditor(plan, originalId, editId, originalText, previewHash);
}

function legacyStudentReferenceRemark(plan) {
  return plan.schema === 'ustc-legacy-overseas-initial-v1' &&
    /^\d{8,16}$/.test(plan.reference_serial) &&
    plan.description === '原智能报销单：' + plan.reference_serial;
}

async function legacySaveStudentReferenceRemark(plan, originalId, editId, originalText, previewHash = null) {
  if (!legacyStudentReferenceRemark(plan) || !originalText || originalText === plan.description)
    return JSON.stringify({state:'legacy_original_remark_unverified'});
  return legacySaveExpenseEditor(plan, originalId, editId, originalText, previewHash);
}

async function legacySaveExpenseEditor(plan, originalId, editId, originalText, previewHash) {
  const $ = window.jQuery;
  const result = (state, fields = {}) => JSON.stringify({state, order_id:editId, ...fields});
  const ctx = key => String($.UC.bindData('#' + key + '#') ?? '').trim();
  if (location.origin !== 'https://cwzh.ustc.edu.cn' || location.pathname !== '/WF_YB4_6/main.jsp' || $.getProjID() !== 'WF_YB4' ||
      ctx('0-userinfo.userid') !== plan.expected_userid || !editId || !originalId || editId === originalId ||
      ctx('10005-order_id') !== editId || ctx('10005-c_order_id') !== originalId ||
      ctx('10005-o_serial_no') !== editId || ctx('0-jk') === 'T' ||
      (plan.description !== '' && !legacyStudentReferenceRemark(plan)))
    return result('legacy_edit_context_unverified');
  const remark = document.getElementById('formWF_YB4_11242_yyb-ygcg_chr_describe');
  if (!remark?.getClientRects().length || remark.disabled || remark.readOnly ||
      ![originalText,plan.description].includes(remark.value) ||
      ctx('11242-yyb.ygcg_bxsy') !== plan.summary || Number(ctx('11261-ygcgdtl.chr_sum')) !== Number(plan.amount))
    return result('legacy_edit_form_changed');
  const slots = ['11244','11245','11246','11247','11249'];
  for (const [i, form] of slots.entries()) {
    const prefix = 'formWF_YB4_' + form + '_ygcgdtl-ygcg_fee_' + (i+1);
    const lines = [...document.querySelectorAll('input[id^="' + prefix + '_"]')]
      .filter(n => /^\d+$/.test(n.id.slice(prefix.length+1)) && n.value.trim() !== '');
    const original = plan.items.filter(row=>row.form === form);
    const actual = lines.map(n => {
      const idx = n.id.slice(prefix.length+1);
      const foreign = document.getElementById(prefix + '_wh_' + idx)?.value;
      const rate = document.getElementById('formWF_YB4_'+form+'_ygcgdtl-money_rate_'+idx)?.value;
      const currency = document.getElementById('formWF_YB4_'+form+'_ygcgdtl-money_type_'+idx)?.value?.split(':')[0];
      return [Number(n.value.replace(/,/g,'')),Number(foreign?.replace(/,/g,'')),Number(rate),currency].join('/');
    }).sort();
    const expected = original.map(row => [Number(row.amount),Number(row.foreign_amount || row.amount),
      Number(row.rate_cny_per_unit || 1),row.currency === 'EUR' ? '欧元':'人民币'].join('/')).sort();
    if (JSON.stringify(actual)!==JSON.stringify(expected)) return result('legacy_edit_fees_changed',{form});
  }
  const editDef = await new Promise(resolve=>$.ajax({url:'loadDefinition.action?type=W',type:'POST',
    data:{winno:'11338',projid:'WF_YB4'},dataType:'json',timeout:6000}).done(resolve).fail(()=>resolve(null)));
  const next = editDef?.wins?.find(w=>String(w.winno)==='11361')?.func_btns?.find(b=>b.caption==='下一步');
  if (!next || next.check_func !== '@' || next.pre_check || !next.post_check || !next.call_proc ||
      next.sign_enabled || next.wf_enabled || JSON.stringify(next.procs)!==JSON.stringify([plan.procedure]) ||
      !String(next.acts).includes("中国科学技术大学支付方式':11520")) return result('legacy_edit_save_route_changed');
  if (originalText) remark.value = plan.description;
  for (const no of ['11242',...slots,'11261']) $.F.getDataToContext(no);
  window.yb4_ygcg_zgkjdx.buttonSubmitBefore();
  const base = ctx('10005-order_bxl_paga').split('!!!;!!!');
  if (base[2] !== plan.description || base[3] !== plan.summary || base[4] !== editId ||
      ctx('11242-yyb.ygcg_chr_describe') !== plan.description)
    return result('legacy_edit_remark_not_bound');
  const cmd = $.page.btn.generateCmd(next.check_func, next.procs);
  const fingerprint = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(cmd))),
    b=>b.toString(16).padStart(2,'0')).join('');
  if (!previewHash) return result('legacy_edit_ready',{fingerprint, count:plan.items.length});
  if (previewHash !== fingerprint) return result('legacy_edit_preview_changed');
  const response = await new Promise(resolve=>$.page.btn.call_proc(cmd,resolve,()=>resolve(null)));
  return result('legacy_edit_expenses_reply',{raw:typeof response==='string'?response:null});
}

async function legacyReclassifyExpenses(prior, plan, originalId, editId, phase, hash = null) {
  const result = state => JSON.stringify({state, order_id:editId});
  const canonical = value => JSON.stringify(value, (_key, item) =>
    item && typeof item==='object' && !Array.isArray(item)
      ? Object.fromEntries(Object.keys(item).sort().map(k=>[k,item[k]])) : item);
  if (!['stage','preview','save'].includes(phase) || (phase === 'save') !== /^[0-9a-f]{64}$/.test(hash ?? '') ||
      prior.schema !== 'ustc-legacy-overseas-staff-first-v1' || prior.description !== '' ||
      canonical({...prior,items:null}) !== canonical({...plan,items:null}) ||
      prior.items.length !== plan.items.length) return result('legacy_category_edit_plan_changed');
  const slots = ['11244','11245','11246','11247','11249'];
  const changed = new Set(), comparable = ({form,category,...fields}) => canonical(fields);
  for (const [i, row] of plan.items.entries()) {
    const old = prior.items[i];
    if (comparable(row) !== comparable(old) || !slots.includes(old.form) || !slots.includes(row.form))
      return result('legacy_category_edit_plan_changed');
    if (old.form !== row.form) {
      const def = window.jQuery.F?.list?.[row.form];
      const template = document.createElement('template');
      template.innerHTML = def?.formhtml ?? '';
      template.content.querySelectorAll('style,script,select,textarea').forEach(n=>n.remove());
      const caption = /^([\u3400-\u9fff]{2,16})币种#ygcgdtl\.money_type#/.exec(template.content.textContent.replace(/\s+/g,''))?.[1];
      if (caption !== row.category || !['国际旅费','境外住宿费','其他费用'].includes(caption))
        return result('legacy_category_heading_changed');
      changed.add(old.form);
      changed.add(row.form);
    } else if (row.category !== old.category) return result('legacy_category_edit_plan_changed');
  }
  if (!changed.size) return result('legacy_category_edit_empty');
  if (phase !== 'stage') return legacySaveExpenseEditor(plan, originalId, editId, '', hash);
  const before = JSON.parse(await legacySaveExpenseEditor(prior, originalId, editId, '', null));
  if (before.state !== 'legacy_edit_ready') return JSON.stringify(before);
  return legacyFillExpenseGroups(plan,originalId,editId,changed);
}

async function legacyAppendApprovedAllowances(prior, plan, originalId, editId, phase, hash = null) {
  const status = state => JSON.stringify({state, order_id:editId});
  const slots = {'伙食补助':'11246','公杂补助':'11247'};
  const extra = plan.items.slice(prior.items.length);
  if (!['stage','preview','save'].includes(phase) || (phase==='save') !== /^[0-9a-f]{64}$/.test(hash ?? '') ||
      !plan.allowance_approval || prior.case_id!==plan.case_id || prior.expected_userid!==plan.expected_userid ||
      plan.description!=='' || prior.description!=='' || JSON.stringify(prior.travelers)!==JSON.stringify(plan.travelers) ||
      JSON.stringify(prior.items)!==JSON.stringify(plan.items.slice(0,prior.items.length)) || !extra.length ||
      new Set(extra.map(r=>r.form)).size!==extra.length ||
      extra.some(r=>slots[r.category]!==r.form || r.source.sha256!==plan.allowance_approval.source_sha256 ||
        r.amount!==plan.allowance_approval.rates[r.category]?.approved_cny ||
        prior.items.some(p=>p.form===r.form))) return status('legacy_allowance_plan_changed');
  if (phase!=='stage') return legacySaveExpenseEditor(plan,originalId,editId,'',hash);
  const before=JSON.parse(await legacySaveExpenseEditor(prior,originalId,editId,'',null));
  if (before.state!=='legacy_edit_ready') return JSON.stringify(before);
  const summary=document.getElementById('formWF_YB4_11242_yyb-ygcg_bxsy');
  if (!summary?.getClientRects().length || summary.disabled || summary.readOnly || summary.value!==prior.summary)
    return status('legacy_summary_field_unavailable');
  for (const row of extra) {
    const template=document.createElement('template');
    template.innerHTML=window.jQuery.F.list[row.form]?.formhtml ?? '';
    template.content.querySelectorAll('style,script,select,textarea').forEach(n=>n.remove());
    if (!template.content.textContent.replace(/\s+/g,'').startsWith(row.category+'币种#ygcgdtl.money_type#'))
      return status('legacy_allowance_heading_changed');
  }
  summary.value=plan.summary;
  summary.dispatchEvent(new Event('change',{bubbles:true}));
  window.jQuery.F.getDataToContext('11242');
  return legacyFillExpenseGroups(plan,originalId,editId,extra.map(row=>row.form));
}

async function legacyFillExpenseGroups(plan, originalId, editId, changed) {
  const result=state=>JSON.stringify({state,order_id:editId});
  const slots=['11244','11245','11246','11247','11249'];
  const $ = window.jQuery, formApi = $.F, travel = window.yb4_ygcg_zgkjdx;
  for (const form of changed) {
    const rows = plan.items.filter(r=>r.form === form);
    const def = formApi.list[form], slot = String(slots.indexOf(form)+1);
    if (!def?.multiRec || !Number.isInteger(Number(def.multiCount)) || Number(def.multiCount)<1)
      return result('legacy_category_row_unavailable');
    while (Number(def.multiCount) > Math.max(1, rows.length)) {
      const count = Number(def.multiCount);
      formApi.removeMultiNth(def,count-1);
      if (Number(def.multiCount)!==count-1) return result('legacy_category_row_unavailable');
    }
    if (!rows.length) { formApi.removeMultiNth(def,0); continue; }
    formApi.setFormMultiCount(def,rows.length);
    if (Number(def.multiCount)!==rows.length) return result('legacy_category_row_unavailable');
    for (const [idx,row] of rows.entries()) {
      const field = name => document.getElementById('formWF_YB4_'+form+'_ygcgdtl-'+name+'_'+idx);
      const currency=field('money_type'), rate=field('money_rate'), foreign=field('ygcg_fee_'+slot+'_wh');
      if ([currency,rate,foreign].some(e=>!e?.getClientRects().length || e.disabled || e.readOnly))
        return result('legacy_category_row_unavailable');
      const currencyName = row.currency === 'EUR' ? '欧元' : '人民币';
      const options = Array.from(currency.options).filter(o=>o.value.split(':')[0]===currencyName);
      if (options.length!==1) return result('legacy_currency_option_unverified');
      currency.value=options[0].value;
      travel.funcPro3872_fromBzToHl(currency,form);
      rate.value=row.rate_cny_per_unit ?? '1.00';
      foreign.value=row.foreign_amount ?? row.amount;
      travel.funcPro3872_fromWbToRmb(foreign,form,slot);
    }
  }
  travel.funcPro3872_sum();
  return legacySaveExpenseEditor(plan, originalId, editId, '', null);
}

async function legacyContinueRemarkEdit(plan, originalId, editId, step, selection, fingerprint = null) {
  const $ = window.jQuery, bind = k => String($.UC.bindData('#'+k+'#') ?? '').trim();
  const report = (state, extra={})=>JSON.stringify({state,order_id:editId,step,...extra});
  const pay = step === 'payment';
  if ((!pay && step !== 'funding') || $.getProjID() !== 'WF_YB4' || location.pathname !== '/WF_YB4_6/main.jsp' ||
      bind('0-userinfo.userid') !== plan.expected_userid || editId===originalId ||
      bind('10005-c_order_id')!==originalId || bind('10005-order_id')!==editId ||
      bind('10005-o_serial_no')!==editId ||
      bind('10005-order_serial_no')!==(pay ? editId : selection.stage_serial) ||
      (!pay && !['',editId].includes(selection.stage_serial)) ||
      Number(bind('10005-order_bx_amt'))!==Number(plan.amount))
    return report('legacy_edit_context_unverified');
  const win = pay ? '11520':'11681';
  const page = await new Promise(resolve=>$.ajax({url:'loadDefinition.action?type=W',type:'POST',
    data:{winno:win,projid:'WF_YB4'},dataType:'json',timeout:6000}).done(resolve).fail(()=>resolve(null)));
  const buttonWindow = pay ? win : '11682';
  const next = page?.wins?.find(w=>String(w.winno)===buttonWindow)?.func_btns?.find(b=>b.caption==='下一步');
  const proc = pay ? 'yb4_zgkjdx_zffs_save:' : 'yb4_zgkjdx_save_projcode:';
  if (!next || !next.call_proc || next.pre_check || !next.post_check || next.check_func!=='@' ||
      next.wf_enabled || next.sign_enabled || next.procs?.length!==1 || !next.procs[0].startsWith(proc) ||
      !document.querySelector('#foot_winWF_YB4_'+buttonWindow+' button')?.getClientRects().length)
    return report('legacy_edit_next_unavailable');
  if (pay) {
    if (selection.previous_amount !== undefined) {
      const approval = plan.allowance_approval;
      const cents = n => Math.round(Number(n) * 100);
      const fields = document.querySelectorAll('input[id^="formWF_YB4_11421_t-pay_card_amt_"]');
      const amount = fields[0];
      const panel = document.getElementById('winWF_YB4_11521');
      const nameOf = key => document.getElementById('formWF_YB4_11421_t-'+key+'_0')?.value.trim();
      const change = plan.items.filter(r=>['伙食补助','公杂补助'].includes(r.category))
        .reduce((total,r)=>total+cents(r.amount),0);
      if (!approval || !change || cents(selection.previous_amount)+change!==cents(plan.amount) ||
          !panel?.querySelector('.title-span')?.getClientRects().length ||
          panel.querySelector('.title-span').textContent.trim()!=='实时转卡' ||
          fields.length!==1 || !panel.contains(amount) || amount.type!=='text' || amount.readOnly || amount.disabled ||
          nameOf('pay_sno')!==selection.person_id || nameOf('pay_sname')!==selection.name ||
          ![cents(selection.previous_amount),cents(plan.amount)].includes(cents(amount.value)))
        return report('legacy_copied_transfer_unverified');
      if (cents(amount.value)!==cents(plan.amount)) {
        amount.value=plan.amount;
        amount.dispatchEvent(new Event('change',{bubbles:true}));
        amount.dispatchEvent(new FocusEvent('blur'));
      }
      const total = id => document.getElementById('formWF_YB4_11420_t-'+id)?.value.replace(/,/g,'');
      if (cents(total('yt_amt'))!==cents(plan.amount) || cents(total('wt_amt'))!==0)
        return report('legacy_transfer_total_unverified');
    }
    const callback=window.yb4_zffs_ZGKJDX.buttonNextClickBefore();
    if (callback===false) return report('legacy_edit_payment_declined');
    const parts=bind('10005-order_zffs_card').split('!ZF!');
    if (legacyStudentReferenceRemark(plan)) {
      const matching = legacyPaymentRows([{PAY_SNO:parts[0], PAY_SNAME:parts[1], PAY_CARD_AMT:parts[3]}],
        $.global?.DATA_SPLIT_STR);
      const recipients = selection.recipients;
      if (!Array.isArray(recipients) || recipients.length !== plan.travelers.length ||
          matching.length !== recipients.length || recipients.some((p, i) =>
            p.person_id !== plan.travelers[i].person_id || p.name !== plan.travelers[i].name ||
            matching.filter(r => r.PAY_SNO === p.person_id && r.PAY_SNAME === p.name &&
              Number(r.PAY_CARD_AMT) === Number(p.amount)).length !== 1))
        return report('legacy_edit_payment_mismatch');
    } else if (parts[0]!==selection.person_id || parts[1]!==selection.name || Number(parts[3])!==Number(plan.amount)) {
      return report('legacy_edit_payment_mismatch');
    }
  } else {
    if (!String(next.beforeclick).includes('xyb_kbx_before'))
      return report('legacy_edit_funding_method_unavailable');
    const picker=window.yb4_xzxm_ZGKJDX;
    if (legacyStudentReferenceRemark(plan) && !Object.keys(picker.selectedProjInfo || {}).length) {
      if (!/^[A-Z0-9]{5,40}$/.test(selection.funding_code) ||
          !/^[\w.-]{0,80}$/.test(selection.selection_id) ||
          !/^[\u3400-\u9fffA-Za-z0-9（）()· -]{1,80}$/.test(selection.project_name) ||
          !/^(?:非授权项目-|已授权项目-|授权项目-)?允许报销且预算足够$/.test(selection.notice))
        return report('legacy_edit_funding_selection_unverified');
      picker.selectedProjInfo = {[selection.funding_code]: {
        name: selection.project_name, grant_id: selection.selection_id, balance: ''
      }};
    }
    if (Object.keys(picker.selectedProjInfo || {}).join()!==selection.funding_code)
      return report('legacy_edit_funding_selection_unverified');
    picker.handleProjInfoJson();
    if (picker.xyb_kbx_before()===false || bind('10005-order_proj_count')!=='1' ||
        bind('10005-order_proj_datas')!==selection.funding_code+'|'+selection.selection_id)
      return report('legacy_edit_funding_selection_unverified');
  }
  const base=bind('10005-order_bxl_paga').split('!!!;!!!');
  if (base[2]!==plan.description || base[3]!==plan.summary || base[4]!==editId || Number(bind('10005-order_wl_amt'))!==0)
    return report('legacy_edit_header_unverified');
  const cmd=$.page.btn.generateCmd(next.check_func,next.procs);
  const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(cmd))),
    b=>b.toString(16).padStart(2,'0')).join('');
  if (!fingerprint) return report('legacy_edit_step_prepared',{fingerprint:hash});
  if (fingerprint!==hash) return report('legacy_edit_preview_changed');
  const raw=await new Promise(resolve=>$.page.btn.call_proc(cmd,resolve,()=>resolve(null)));
  return report('legacy_edit_step_reply',{raw:typeof raw==='string'?raw:null});
}

async function legacyAdvanceCorrectedOrder(plan, originalId, editId, step, reply) {
  const $=window.jQuery, ctx=k=>String($.UC.bindData('#'+k+'#')??'').trim();
  const report=(state, extra={})=>JSON.stringify({state, order_id:editId, ...extra});
  if (location.origin!=='https://cwzh.ustc.edu.cn' || location.pathname!=='/WF_YB4_6/main.jsp' ||
      $.getProjID()!=='WF_YB4' || ctx('0-userinfo.userid')!==plan.expected_userid ||
      ctx('10005-order_id')!==editId || ctx('10005-c_order_id')!==originalId || originalId===editId ||
      !['expenses','payment','funding'].includes(step) || typeof reply!=='string' ||
      !reply.startsWith('passlocal(') || reply.length>20000 ||
      legacyDraftResponse(reply).order_id!==editId) return report('legacy_edit_reply_not_bound');
  if (!$.page.handleMsg(reply)) return report('legacy_edit_reply_declined');
  if (step==='expenses') {
    window.yb4_ygcg_zgkjdx.buttonSubmitAfter();
    if (ctx('0-bx_jump')!=='中国科学技术大学支付方式' || Number(ctx('10005-order_bx_amt'))!==Number(plan.amount))
      return report('legacy_edit_payment_route_unverified');
    $.page.openExternal('WF_YB4','11520');
  } else if (step==='payment') {
    window.yb4_zffs_ZGKJDX.buttonNextClickAfter();
    if (window.yb4_js_var.globalData.zffs_jump_flag!=='中国科学技术大学选项目')
      return report('legacy_edit_funding_route_unverified');
    $.page.openExternal('WF_YB4','11681');
  } else {
    if (!reply.startsWith('passlocal(prj_jump_flag:wc;') ||
        /(?:^|;)order_serial_no:([^;)]*)/.exec(reply)?.[1].trim()!==editId)
      return report('legacy_edit_funding_reply_unverified');
    window.yb4_xzxm_ZGKJDX.xyb_kbx_after();
  }
  return report('legacy_edit_step_advanced',{step,serial:ctx('10005-order_serial_no')});
}

function legacyDraftResponse(reply) {
  const text = typeof reply === 'string' ? reply.trim() : '';
  const starts = /^(pass|success|error|judge)(?=$|[:;]|local\()/i.exec(text);
  const values = [...text.matchAll(/(?:local\(|[;])\s*([A-Za-z0-9_$-]{1,70}):([^;)]*)/gi)];
  const ids = [...new Set(values.filter(entry => /^(?:(?:WF_YB4\$)?10005-|0-)?(?:BX_ORDER_ID|ORDER_ID)$/i.test(entry[1]))
    .map(entry => entry[2].trim()).filter(value => /^[1-9]\d{0,31}$/.test(value)))];
  return {
    response_status: starts?.[1]?.toLowerCase() ?? 'unknown',
    accepted: /^(pass|success)$/i.test(starts?.[1] ?? ''),
    order_id: ids.length === 1 ? ids[0] : null,
    response_field_names: [...new Set(values.map(entry => entry[1]))].slice(0, 35),
  };
}

function legacyOverseasRestoreReply(expectedUserid, marker) {
  const $ = window.jQuery;
  if (location.origin !== 'https://cwzh.ustc.edu.cn' || location.pathname !== '/WF_YB4_6/main.jsp' ||
      $?.getProjID?.() !== 'WF_YB4' || $.UC?.bindData?.('#0-userinfo.userid#') !== expectedUserid)
    return JSON.stringify({state: 'legacy_identity_mismatch'});
  try {
    const retained = JSON.parse(sessionStorage.getItem('reimbursement-legacy-draft:' + marker));
    if (retained?.phase === 'received' && typeof retained.raw_first_stage_reply === 'string' &&
        retained.raw_first_stage_reply.length <= 50000) {
      const raw = retained.raw_first_stage_reply;
      return JSON.stringify({state: 'legacy_draft_receipt_restored', response: legacyDraftResponse(raw), raw_first_stage_reply: raw});
    }
    if (retained?.phase === 'received' && retained.response && typeof retained.response === 'object')
      return JSON.stringify({state: 'legacy_draft_only_parsed_receipt', response: retained.response});
  } catch {}
  return JSON.stringify({state: 'legacy_draft_receipt_not_found'});
}

async function legacyOverseasPrintReadiness(plan, orderId, settlementSerial) {
  const $ = window.jQuery, project = 'WF_YB4', prefix = '/WF_YB4_6/';
  const identity = () => location.origin === 'https://cwzh.ustc.edu.cn' && location.pathname === prefix + 'main.jsp' &&
    $?.getProjID?.() === project && $.UC?.bindData?.('#0-userinfo.userid#') === plan.expected_userid;
  const report = (state, evidence = {}) => JSON.stringify({state, order_id: orderId,
    pdf_generated: false, ...evidence});
  if (!identity()) return report('legacy_identity_mismatch');
  const bound = JSON.parse(await legacyOverseasReadBoundOrder(plan, orderId));
  if (!bound.ok || !identity()) return report('legacy_print_bound_order_required', {bound_state: bound.state});
  if ($.page?.options?.pageParamURL !== 'loadDefinition.action?type=W') return report('legacy_print_route_changed');
  const definition = winno => new Promise((resolve, reject) =>
    $.ajax({url: prefix + 'loadDefinition.action?type=W', type: 'POST', data: {winno, projid: project},
      dataType: 'text', async: true, timeout: 6000}).done(resolve).fail(xhr => reject(Number(xhr?.status) || 0)));
  try {
    const funding = await definition('11681');
    if (!identity()) return report('legacy_identity_mismatch');
    const print = await definition('10260');
    if (!identity()) return report('legacy_identity_mismatch');
    if (!funding.startsWith('{mainWinno:11681,') || !funding.includes('yb4_zgkjdx_save_projcode:') ||
        !/xzxm_jump_flag.{0,40}打印.{0,12}:10260/.test(funding) || !print.startsWith('{mainWinno:10260,') ||
        !print.includes('c_url:"Customize/customPrint/bx_frame_print.jsp"')) return report('legacy_print_definition_changed');
    const hasSerial = typeof settlementSerial === 'string' && /^[1-9]\d{0,31}$/.test(settlementSerial);
    return report('legacy_print_route_checked', {
      expected_stage_order: ['settlement', 'funding', 'print'], settlement_serial_present: hasSerial,
      funding_write_verified: false, printable_verified: false,
    });
  } catch (status) {
    return report('legacy_print_check_failed', {http_status: Number.isInteger(status) ? status : null});
  }
}

async function legacyOverseasPrintContent(plan, orderId, packageForPrint = false) {
  const $ = window.jQuery;
  const identity = () => location.origin === 'https://cwzh.ustc.edu.cn' && location.pathname === '/WF_YB4_6/main.jsp' &&
    $?.getProjID?.() === 'WF_YB4' && $.UC?.bindData?.('#0-userinfo.userid#') === plan.expected_userid;
  const state = (name, fields = {}) => JSON.stringify({state: name, order_id: orderId, ...fields});
  if (!identity()) return state('legacy_identity_mismatch');
  const bound = JSON.parse(await legacyOverseasReadBoundOrder(plan, orderId));
  if (!bound.ok || !identity()) return state('legacy_print_bound_order_required');
  const definition = await new Promise(resolve => $.ajax({url: 'loadDefinition.action?type=C', type: 'POST',
    data: {funcNo: '10240', projid: 'WF_YB4'}, dataType: 'json', timeout: 6000}).done(resolve).fail(() => resolve(null)));
  const framePath = 'Customize/customPrint/bx_frame_print.jsp';
  if (Number(definition?.[0]?.funcno) !== 10240 || definition[0].url !== framePath ||
      !String($.customWin?.loadWin).includes('redirectCustomPage.action')) return state('legacy_print_definition_changed');
  const frame = await new Promise(resolve => $.ajax({url:'redirectCustomPage.action', type:'POST',
    data:{url:framePath}, dataType:'text', timeout:6000}).done(resolve).fail(() => resolve('')));
  const detailsPath = 'redirectCustomPage.action?url=Customize/customPrint/bx_dtl.jsp';
  if (!frame.includes('var printType = "B"') || !frame.includes('#10005-ORDER_ID#') || !frame.includes(detailsPath))
    return state('legacy_print_definition_changed');
  const details = await new Promise(resolve => $.ajax({url:detailsPath, type:'GET', dataType:'text', timeout:6000})
    .done(resolve).fail(() => resolve('')));
  if (!details.includes("'mo_yb4PrintHtml.action'") || !details.includes('bxOrderid:bxOrderid') || !identity())
    return state('legacy_print_definition_changed');
  // The school's PC order view explicitly passes an empty reservation number.
  let response;
  try {
    response = await fetch('mo_yb4PrintHtml.action', {method:'POST', credentials:'same-origin',
      signal:AbortSignal.timeout(6000), headers:{'X-Requested-With':'XMLHttpRequest', Accept:'text/plain, */*'},
      body:new URLSearchParams({printModel:'P',printType:'B',serialno:'',byear:'',dbserver:'',bxId:'',
        appName:location.pathname.split('/')[1],bxOrderid:orderId,sign:''})});
  } catch {
    return state('legacy_print_read_failed');
  }
  if (!response.ok || response.redirected || !identity()) return state('legacy_print_read_failed',{http:response.status});
  const html = await response.text();
  if (html.length > 1000000) return state('legacy_print_response_size');
  const doc = new DOMParser().parseFromString(html,'text/html');
  const content = Array.from(doc.querySelectorAll('td,th'), cell => cell.textContent.trim()).join(' ') ||
    doc.body.textContent.trim();
  const compact = content.replace(/\s+/g,'');
  const amounts = content.replace(/,/g,'').match(/\d+\.\d{2}(?!\d)/g) || [];
  const checks = {matching_summary:compact.includes(plan.summary.replace(/\s+/g,'')),
    matching_id:new RegExp('(?:^|\\D)' + orderId + '(?:$|\\D)').test(content),
    matching_amount:amounts.includes(plan.amount), tables:doc.querySelectorAll('table').length};
  if (!checks.tables || !checks.matching_amount || !(checks.matching_summary || checks.matching_id))
    return state('legacy_print_content_unverified',{...checks, response_length:html.length,
      notice:content.length<130?content:undefined});
  if (packageForPrint) {
    const schoolPage = new DOMParser().parseFromString(details,'text/html');
    const links = Array.from(schoolPage.querySelectorAll('link[rel=stylesheet]'),x=>x.getAttribute('href'));
    const styles = [];
    for (const link of links) {
      if (!['customjs/bxres/fontall.css','customjs/bxres/style.css'].includes(link)) return state('legacy_print_css_changed');
      const css = await fetch(link,{credentials:'same-origin'});
      if (!css.ok || css.redirected) return state('legacy_print_css_unavailable');
      styles.push(await css.text());
    }
    styles.push(...Array.from(schoolPage.querySelectorAll('style'),x=>x.textContent));
    const images = Array.from(doc.querySelectorAll('img'));
    if (!identity() || !images.length || images.length > 10) return state('legacy_print_images_changed');
    let barcode = false;
    for (const img of images) {
      const url = new URL(img.getAttribute('src'),location.href);
      const logo = url.pathname === '/WF_YB4_6/Customize/customImg/ZGKJDX/login_logo.png' && !url.search;
      const code = url.pathname === '/WF_YB4_6/barcode' && url.searchParams.get('msg') === orderId &&
        url.searchParams.get('fmt') === 'image/jpeg' && [...url.searchParams].length === 2;
      if (url.origin !== location.origin || !(code || logo)) return state('legacy_print_images_changed');
      const response = await fetch(url,{credentials:'same-origin',redirect:'error'});
      if (!response.ok) return state('legacy_print_image_unavailable');
      const blob = await response.blob();
      if (!['image/png','image/jpeg','image/jpg','image/gif'].includes(blob.type) || !blob.size || blob.size>350000)
        return state('legacy_print_image_unavailable');
      img.src=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result);
        reader.onerror=reject;reader.readAsDataURL(blob);});
      barcode ||= code;
    }
    if (!barcode || !identity()) return state('legacy_print_barcode_unverified');
    const tables=doc.querySelectorAll('table');
    for (const i of [1,2]) tables[i]?.setAttribute('border','1');
    Array.from(doc.querySelectorAll('p')).at(-1)?.classList.remove('PageNext');
    // 学校正文可将首个 style 解析进 head，归档时同时保留。
    const embedded=Array.from(doc.head.querySelectorAll('style'),x=>x.outerHTML).join('');
    return state('legacy_print_content_returned',{...checks,html:embedded+doc.body.innerHTML,
      school_print_styles:styles.join('\n'),school_barcode_verified:true});
  }
  return state('legacy_print_content_returned',{...checks, html});
}

function legacyPaymentRows(rows, split) {
  if (typeof split !== 'string' || !split) throw Error('legacy_card_stage_row_separator_changed');
  return rows.flatMap(row => {
    const columns = ['PAY_SNO','PAY_SNAME','PAY_CARD_AMT'].map(k => String(row[k] ?? '').split(split));
    if (columns[0].length > 20 || !columns.every(c => c.length === columns[0].length))
      throw Error('legacy_card_stage_readback_shape');
    return columns[0].map((id,i) => ({PAY_SNO:id.trim(),PAY_SNAME:columns[1][i].trim(),PAY_CARD_AMT:columns[2][i].trim()}));
  });
}

async function legacyOverseasCardStage(plan, stage, execute) {
  const $ = window.jQuery, project = 'WF_YB4', prefix = '/WF_YB4_6/';
  const report = (state, data = {}) => JSON.stringify({state,
    ok: ['legacy_card_stage_prepared', 'legacy_card_stage_verified'].includes(state), ...data});
  const identity = () => location.origin === 'https://cwzh.ustc.edu.cn' && location.pathname === prefix + 'main.jsp' &&
    $?.getProjID?.() === project && $.UC?.bindData?.('#0-userinfo.userid#') === plan.expected_userid;
  let dispatched = false, phase = 'order';
  if (!identity()) return report('legacy_identity_mismatch', {dispatched});
  const orderId = stage.order_id;
  const bound = JSON.parse(await legacyOverseasReadBoundOrder(plan, orderId));
  if (!bound.ok) return report('legacy_card_stage_bound_order_required', {dispatched, bound_state: bound.state});
  if ($.page?.options?.btnEventURL !== 'commonUpdate_responseButtonEvent.action' ||
      $.page?.options?.pageParamURL !== 'loadDefinition.action?type=W')
    return report('legacy_card_stage_route_changed', {dispatched});
  const post = (path, data, dataType = 'json') => new Promise((resolve, reject) =>
    $.ajax({url: prefix + path, type: 'POST', data, dataType, async: true, timeout: 6000})
      .done(resolve).fail(xhr => reject(Number(xhr?.status) || 0)));
  const safeToken = value => typeof value === 'string' && !/[!\r\n]/.test(value);
  const sameAmount = (a, b) => /^\d+(?:\.\d{1,2})?$/.test(String(a)) && Number(a) === Number(b);
  const people = stage.recipients ?? [{...stage.recipient, amount:plan.amount}];
  if (!people.length || people.length > 20 || new Set(people.map(p => p.person_id)).size !== people.length ||
      people.some(p => !/^\d{1,9}\.\d{2}$/.test(p.amount) || !safeToken(p.name)) ||
      people.reduce((sum,p) => sum + Number(p.amount.replace('.','')),0) !== Number(plan.amount.replace('.','')))
    return report('legacy_card_amount_mismatch', {dispatched});
  const names = people.map(p => p.name);
  const userName = $.UC.bindData('#0-USERINFO.USERNAME#');
  const readCardRows = async () => {
    const native = await post('loadDefinition.action?type=F', {funcNo: '11421', projid: project});
    const form = Array.isArray(native) && native.length === 1 ? native[0] : native;
    const binding = '$477e42dc9237eea8493701a3c1229c8a|#0-USERINFO.USERNAME#,#0-USERINFO.USERID#,#10005-order_id#';
    if (String(form?.funcno) !== '11421' || form.bindSql !== binding || /\$\$|::/.test(userName))
      throw Error('legacy_card_stage_binding_changed');
    const cvstr = '#0-USERINFO.USERNAME#::' + userName + '$$#0-USERINFO.USERID#::' +
      plan.expected_userid + '$$#10005-order_id#::' + orderId;
    return legacyBoundRows(await post('common_bindSQLDataBackend.action', {
      projid: project, sqlid: binding.split('|')[0].slice(1), cvstr,
    }, 'text'), 20).filter(row => ['PAY_SNO', 'PAY_SNAME', 'PAY_CARD_AMT', 'PAY_ACCOUNT'].some(k => row[k]));
  };
  const expectedCard = raw => {
    const rows = legacyPaymentRows(raw, $.global?.DATA_SPLIT_STR);
    return rows.length === people.length && people.every(p => rows.filter(row =>
      row.PAY_SNO === p.person_id && row.PAY_SNAME === p.name && sameAmount(row.PAY_CARD_AMT,p.amount)).length === 1);
  };
  try {
    phase = 'native_settlement_definition';
    const def = await post('loadDefinition.action?type=W', {projid: project, winno: '11520'}, 'text');
    const procedure = 'yb4_zgkjdx_zffs_save:#10005-order_zffs_zbj#;#10005-order_zffs_transfer#;#10005-order_zffs_other#;' +
      '#10005-order_zffs_card#;#10005-order_wl_Datas#;#10005-order_id#;#10005-ORDER_WL_DATACOUNT#;' +
      '#10005-ORDER_WL_CONDITION#;#10005-ORDER_WL_AMT#;#10005-ORDER_PROJ_DATAS#;#10005-ORDER_PAY_SNO#;' +
      '#10005-ORDER_DTL_DATAS#;#10005-ORDER_DTL_BS_DATAS#;#10005-ORDER_BX_DATAS#;#10005-ORDER_BX_DATACOUNT#;' +
      '#10005-ORDER_BX_AMT#;#10005-ORDER_BXL_PAGA#;#0-userinfo.username#;#0-userinfo.userid#';
    if (typeof def !== 'string' || !def.startsWith('{mainWinno:11520,') ||
        !def.includes(JSON.stringify(procedure)) || !def.includes("中国科学技术大学选项目':11681"))
      return report('legacy_card_stage_definition_changed', {dispatched});
    phase = 'current_card_selection';
    const existing = await readCardRows();
    if (existing.length) {
      if (expectedCard(existing)) return report('legacy_card_stage_verified',
        {dispatched, verified:true, order_id:orderId, verified_payee_count:people.length});
      const old = legacyPaymentRows(existing, $.global?.DATA_SPLIT_STR);
      if (!stage.previous_card_amount || old.length !== 1 || people.length !== 1 ||
          old[0].PAY_SNO !== people[0].person_id || old[0].PAY_SNAME !== people[0].name ||
          !sameAmount(old[0].PAY_CARD_AMT,stage.previous_card_amount))
        return report('legacy_existing_card_selection', {dispatched,verified:false,order_id:orderId});
    }
    const vars = typeof yb4_js_var === 'object' ? yb4_js_var : window.yb4_js_var;
    const sqlno = vars?.sqlId?.['支付方式']?.['转卡支付']?.['工号取卡2'];
    if (!/^[$A-Za-z0-9_.-]{1,80}$/.test(sqlno ?? '') ||
        !String(window.yb4_zffs_ZGKJDX?.getCardInfoByUnion).includes('YB4_getDataBySql.action'))
      throw Error('legacy_card_stage_account_route_changed');
    const split = $.global?.DATA_SPLIT_STR;
    if (typeof split !== 'string' || !split || split.length > 30 || split.includes('!'))
      return report('legacy_card_stage_row_separator_changed', {dispatched});
    const cardRows = await Promise.all(people.map(async payer => {
      const candidates = await post('YB4_getDataBySql.action', {sqlno, conStr: payer.person_id});
      const cards = Array.isArray(candidates) ? candidates.filter(row => row.accname === payer.name &&
        /^\d{12,30}$/.test(row.account ?? '') && safeToken(row.branch) && row.branch.includes('/')) : [];
      if (cards.length !== 1) return null;
      const card = cards[0], branch = card.branch.slice(card.branch.indexOf('/') + 1);
      const display = $.INIT.bindData('YB_pay_AccountHideFlag') === 'T'
        ? card.account.slice(0, 5) + '****' + card.account.slice(-4) : card.account;
      const fields = [payer.person_id, payer.name, display, payer.amount, '', card.account, branch];
      return fields.some(v => v.includes(split)) ? null : fields;
    }));
    if (cardRows.includes(null)) return report('legacy_card_stage_unique_account_required', {dispatched});
    const cardData = cardRows[0].map((_,i) => cardRows.map(row => row[i]).join(split)).join('!ZF!');
    const before = stage.previous;
    const assigned = existing.length && stage.previous_card_amount ? stage.previous_card_amount : '0.00';
    const unassigned = ((Math.round(Number(plan.amount)*100)-Math.round(Number(assigned)*100))/100).toFixed(2);
    if (!/^[1-9]\d{0,4}$/.test(before.bx_count) || !/^[0-9, ]{1,2000}$/.test(before.bx_datas) ||
        !sameAmount(before.bx_amt, plan.amount) || !sameAmount(before.bx_wtamt, unassigned) ||
        !sameAmount(before.bx_ytamt, assigned))
      return report('legacy_card_stage_first_response_changed', {dispatched});
    const seq = $.UC.bindData('#10005-seq_id#');
    if (!/^[A-Za-z0-9_.-]{1,80}$/.test(seq)) throw Error('legacy_card_stage_sequence_missing');
    const priorBase = ['', '', plan.description, plan.summary, '', seq, '',
      '!HTINFO!!HTINFO!', '', '', ''].join('!!!;!!!');
    const values = {
      '10005-ORDER_ZFFS_ZBJ': '!ZF!', '10005-ORDER_ZFFS_TRANSFER': '!ZF!'.repeat(4),
      '10005-ORDER_ZFFS_OTHER': '!ZF!'.repeat(6),
      '10005-ORDER_ZFFS_CARD': cardData,
      '10005-ORDER_WL_DATAS': '', '10005-ORDER_ID': orderId, '10005-ORDER_WL_DATACOUNT': '',
      '10005-ORDER_WL_CONDITION': '', '10005-ORDER_WL_AMT': '0', '10005-ORDER_PROJ_DATAS': '',
      '10005-ORDER_PAY_SNO': '', '10005-ORDER_DTL_DATAS': '', '10005-ORDER_DTL_BS_DATAS': '',
      '10005-ORDER_BX_DATAS': before.bx_datas.replace(/,/g, ';'), '10005-ORDER_BX_DATACOUNT': before.bx_count,
      '10005-ORDER_BX_AMT': plan.amount, '10005-ORDER_BXL_PAGA': priorBase,
      '0-USERINFO.USERNAME': userName, '0-USERINFO.USERID': plan.expected_userid,
    };
    const parseParamsToData = refs => '[' + refs.split(';').map(ref => {
      const m = /^#\d+-([A-Za-z_.]+)#$/i.exec(ref);
      const value = values[ref.slice(1, -1).toUpperCase()];
      if (!m || typeof value !== 'string') throw Error('legacy_card_stage_parameter_missing');
      const type = $.UC.getDataType(m[1]);
      if (!['CHAR', 'NUMBER', 'VARCHAR2', 'DATE'].includes(type)) throw Error('legacy_card_stage_parameter_type');
      return '{name:' + JSON.stringify(m[1]) + ',value:' + JSON.stringify(value) + ',type:' + JSON.stringify(type) + '}';
    }).join(',') + ']';
    phase = 'draft_payment_command';
    const cmd = $.page.btn.generateCmd.call({parseParamsToData}, '@', [procedure], null);
    if (!cmd.startsWith('{check_func:"escape",proc0:"yb4_zgkjdx_zffs_save",') || !cmd.includes('wfAct:""') ||
        !identity()) throw Error('legacy_card_stage_command_changed');
    const fingerprint = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',
      new TextEncoder().encode(cmd))), x => x.toString(16).padStart(2, '0')).join('');
    if (!execute) return report('legacy_card_stage_prepared', {dispatched, fingerprint, order_id: orderId,
      payee: names.length === 1 ? names[0] : undefined, payees: names, amount: plan.amount});
    if (fingerprint !== stage.prepared || !/^[a-f0-9]{32}$/.test(stage.marker ?? ''))
      return report('legacy_card_stage_preflight_changed', {dispatched});
    const marker = 'reimbursement-legacy-card:' + stage.marker;
    if (sessionStorage.getItem(marker) !== null) return report('legacy_card_stage_original_pending', {dispatched});
    sessionStorage.setItem(marker, JSON.stringify({phase: 'dispatching'}));
    phase = 'save_card_draft';
    dispatched = true;
    const raw = await post('commonUpdate_responseButtonEvent.action', {cmd, projid: project}, 'text');
    const accepted = /^(pass|success)(?=$|[:;]|local\()/i.test(raw);
    const flag = /(?:local\(|;)\s*(?:0-)?zffsFlag:\s*true(?=;|\))/i.test(raw);
    const fields = [...raw.matchAll(/(?:local\(|;)\s*([a-z0-9_-]+):([^;)]*)/gi)];
    const identifier = key => {
      const result = fields.filter(value => value[1].toLowerCase() === key)
        .map(value => value[2].trim()).filter(value => /^[1-9]\d{0,31}$/.test(value));
      return result.length === 1 ? result[0] : null;
    };
    const status = {accepted, flag, next_stage_serial: identifier('order_serial_no'),
      response_order_id: identifier('order_id'), response_field_names: fields.map(value => value[1])};
    const retained = typeof raw === 'string' && raw.length <= 50000 ? raw : null;
    sessionStorage.setItem(marker, JSON.stringify({phase:'received', status, raw_reply:retained}));
    phase = 'verify_saved_card';
    const verified = expectedCard(await readCardRows());
    return report(verified ? 'legacy_card_stage_verified' : 'legacy_card_stage_result_unknown',
      {dispatched, verified, order_id: orderId, amount: plan.amount,
        payee: names.length === 1 ? names[0] : undefined, payees: names, raw_card_reply:retained, ...status});
  } catch (error) {
    return report('legacy_card_stage_failed', {dispatched, phase,
      reason: Number.isInteger(error) ? 'http_' + error :
        /^legacy_[a-z_]+$/.test(error?.message) ? error.message : 'native_failure'});
  }
}

async function legacyOverseasFundingStage(plan, stage, execute) {
  const $ = window.jQuery, project = 'WF_YB4', id = stage.order_id;
  let dispatched = false;
  const done = (state, details={}) => JSON.stringify({state, order_id:id, dispatched, ...details});
  const sameUser = () => location.origin === 'https://cwzh.ustc.edu.cn' && location.pathname === '/WF_YB4_6/main.jsp' &&
    $?.getProjID?.() === project && $.UC?.bindData?.('#0-userinfo.userid#') === plan.expected_userid;
  if (!sameUser() || !/^[1-9]\d{0,31}$/.test(id)) return done('legacy_identity_mismatch');
  const paid = JSON.parse(await legacyOverseasCardStage(plan,stage,false));
  if (paid.state !== 'legacy_card_stage_verified' || paid.order_id !== id || paid.dispatched !== false)
    return done('legacy_funding_verified_settlement_required');
  const p = stage.project;
  if (!/^[A-Z0-9]{4,24}$/.test(p.funding_code) || !/^[\w.-]{0,80}$/.test(p.selection_id) ||
      !/^(?:非授权项目-|已授权项目-|授权项目-)?允许报销且预算足够$/.test(p.notice))
    return done('legacy_funding_selection_unavailable');
  const post = (url,data,type) => new Promise((resolve,reject) => $.ajax({url,type:'POST',data,
    dataType:type,timeout:7000}).done(resolve).fail(x => reject(Number(x?.status)||0)));
  try {
    const page = await post($.page.options.pageParamURL,{projid:project,winno:'11681'},'json');
    const btn = page.wins?.flatMap(w=>w.func_btns||[]).find(b=>b.caption==='下一步');
    const refs = ['10005-order_wl_amt','10005-order_wl_Datas','10005-order_wl_DataCount','10005-order_serial_no',
      '10005-order_proj_datas','10005-order_proj_count','10005-order_pay_sno','10005-order_id','10005-order_bxl_paga',
      '10005-order_bx_amt','10005-order_bx_Datas','10005-order_bx_DataCount','0-userinfo.username',
      '0-userinfo.userid','0-currentyear'];
    const proc = 'yb4_zgkjdx_save_projcode:'+refs.map(k=>'#'+k+'#').join(';');
    if (!sameUser() || Number(page.mainWinno)!==11681 || !btn?.call_proc || btn.check_func!=='@' ||
        btn.pre_check!==false || !btn.post_check || btn.sign_enabled || btn.wf_enabled ||
        JSON.stringify(btn.procs)!==JSON.stringify([proc]) || !btn.acts.includes("'打印':10260") ||
        $.page.options.btnEventURL!=='commonUpdate_responseButtonEvent.action')
      return done('legacy_funding_definition_changed');
    const seq=$.UC.bindData('#10005-seq_id#'), year=$.UC.bindData('#0-currentyear#');
    if (!/^[A-Za-z0-9_.-]{1,80}$/.test(seq) || !/^20\d{2}$/.test(year))
      return done('legacy_funding_current_context_missing');
    const first=stage.previous;
    if (!/^[1-9]\d{0,31}$/.test(first.bx_datas.trim()) || first.bx_count!=='1' ||
        Number(first.bx_amt)!==Number(plan.amount) || !/^(?:[1-9]\d{0,31})?$/.test(stage.serial))
      return done('legacy_funding_prior_data_changed');
    const base=['','',plan.description,plan.summary,'',seq,'','!HTINFO!!HTINFO!','','',''].join('!!!;!!!');
    const values=['0','','',stage.serial,p.funding_code+'|'+p.selection_id,'1',plan.expected_userid,id,base,
      plan.amount,first.bx_datas.trim(),first.bx_count,$.UC.bindData('#0-userinfo.username#'),plan.expected_userid,year];
    const parseParamsToData = source => {
      if (source!==refs.map(k=>'#'+k+'#').join(';')) throw Error('wrong_params');
      return '['+refs.map((ref,i)=>{
        const key=ref.slice(ref.indexOf('-')+1),type=$.UC.getDataType(key);
        if (!['CHAR','NUMBER','VARCHAR2','DATE'].includes(type)) throw Error('wrong_type');
        return '{name:'+JSON.stringify(key)+',value:'+JSON.stringify(values[i])+',type:'+JSON.stringify(type)+'}';
      }).join(',')+']';
    };
    const cmd=$.page.btn.generateCmd.call({parseParamsToData},btn.check_func,btn.procs,null);
    const fingerprint=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',
      new TextEncoder().encode(cmd))),b=>b.toString(16).padStart(2,'0')).join('');
    if (!execute) return done('legacy_funding_prepared',{fingerprint,funding_code:p.funding_code,amount:plan.amount});
    if (!sameUser() || stage.prepared!==fingerprint || !/^[0-9a-f]{32}$/.test(stage.marker))
      return done('legacy_funding_preflight_changed');
    const marker='reimbursement-legacy-funding:'+stage.marker;
    if (sessionStorage.getItem(marker)!==null) return done('legacy_funding_already_dispatched');
    sessionStorage.setItem(marker,JSON.stringify({phase:'dispatching'}));
    dispatched=true;
    const raw=await post($.page.options.btnEventURL,{projid:project,cmd},'text');
    const retained=typeof raw==='string' && raw.length<=50000 ? raw : null;
    sessionStorage.setItem(marker,JSON.stringify({phase:'received',raw:retained}));
    return done('legacy_funding_reply_received',{accepted:/^(pass|success)local\(/i.test(raw?.trim()||''),raw_funding_reply:retained});
  } catch(e) {
    return done('legacy_funding_call_failed',{http:Number.isInteger(e)?e:null});
  }
}

async function legacyOverseasCheckPayees(plan) {
  const $=window.jQuery;
  const identity=()=>location.origin==='https://cwzh.ustc.edu.cn' &&
    location.pathname==='/WF_YB4_6/main.jsp' && $?.getProjID?.()==='WF_YB4' &&
    $.UC?.bindData?.('#0-userinfo.userid#')===plan.expected_userid;
  const reply=(state,data={})=>JSON.stringify({state,ok:state==='legacy_payees_checked',...data});
  if(!identity()) return reply('legacy_identity_mismatch');
  const handler=window.yb4_zffs_ZGKJDX?.getCardInfoByUnion;
  const vars=typeof yb4_js_var==='object'?yb4_js_var:window.yb4_js_var;
  const sqlno=vars?.sqlId?.['支付方式']?.['转卡支付']?.['工号取卡2'];
  if(typeof handler!=='function'||!String(handler).includes('YB4_getDataBySql.action')||
     typeof sqlno!=='string'||!/^[$A-Za-z0-9_.-]{1,80}$/.test(sqlno))
    return reply('legacy_payee_definition_changed');
  const checks=[];
  for(const person of plan.travelers) {
    if(!identity()) return reply('legacy_identity_mismatch');
    try {
      const data=await new Promise((resolve,reject)=>$.ajax({type:'POST',
        url:'/WF_YB4_6/YB4_getDataBySql.action',data:{sqlno,conStr:person.person_id},
        dataType:'json',async:true,timeout:4000}).done(resolve).fail(reject));
      const matches=Array.isArray(data)?data.filter(row=>row?.accname===person.name&&
        typeof row.account==='string'&&/^\d{12,30}$/.test(row.account)&&typeof row.branch==='string'&&row.branch.trim()):[];
      checks.push({name:person.name,eligible:matches.length===1,candidates:matches.length});
    } catch {
      checks.push({name:person.name,eligible:false,query_failed:true});
    }
  }
  return identity()?reply('legacy_payees_checked',{checks,matched:checks.filter(row=>row.eligible).length}):
    reply('legacy_identity_mismatch');
}
