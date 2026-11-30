/* 固定财务页面定义、模板及回调的指纹。学校源码只作为数据处理。 */
const ReimbursementPageContract = (() => {
  const definitionKeys = ['wins', 'funcs', 'funcMap', 'actMap'];

  function canonical(value) {
    if (Array.isArray(value)) return value.map(canonical);
    if (value && typeof value === 'object')
      return Object.fromEntries(Object.keys(value).sort().map(key => [key, canonical(value[key])]));
    return value;
  }

  function normalize(source, names = []) {
    if (!Array.isArray(names)) throw Error('PAGE_CONTRACT_NORMALIZERS');
    for (const name of names) {
      if (name !== 'sys_abc_account_v1' || typeof source !== 'string') throw Error('PAGE_CONTRACT_NORMALIZER');
      source = ReimbursementAccount.normalizeHiddenAccount(source);
    }
    return source;
  }

  async function sha256(source) {
    const bytes = typeof source === 'string' ? new TextEncoder().encode(source) : source;
    return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)),
      byte => byte.toString(16).padStart(2, '0')).join('');
  }

  function definitionSource(value) {
    return JSON.stringify(canonical(Object.fromEntries(definitionKeys.map(key => [key, value[key]]))));
  }

  async function compare(source, expected, normalizers = []) {
    let actual;
    try {
      actual = await sha256(normalize(source, normalizers));
    } catch (error) {
      return {status:'unavailable', expected, error:String(error.message || error)};
    }
    return {status:actual === expected ? 'same' : 'changed', expected, actual};
  }

  function definition(http, winno, captureWire = false) {
    return http.post('loadDefinition.action?type=W', {winno:String(winno), projid:'WF_YBX'}, 'json', captureWire);
  }

  function printTemplate(http, name) {
    if (!['bx_frame_print.jsp', 'bx_dtl.jsp', 'bx_pdf_mx.jsp', 'pdf_print.jsp'].includes(name))
      throw Error('PAGE_CONTRACT_UNKNOWN_PRINT_TEMPLATE');
    return http.post('redirectCustomPage.action', {url:'Customize/customPrint/' + name}, 'text');
  }

  function printNormalizers(contract) {
    if (contract.normalizers) return contract.normalizers.inner_sha256;
    // 旧冻结任务和旧合成构造使用同一版本的规范化规则。
    return contract.inner_normalization === 'sys_abc_account_v1' ? ['sys_abc_account_v1'] : null;
  }

  async function checkPrintTemplates(http, contract, error) {
    const shell = await printTemplate(http, 'bx_frame_print.jsp');
    const inner = await printTemplate(http, 'bx_dtl.jsp');
    const outerResult = await compare(shell, contract.shell_sha256, contract.normalizers?.shell_sha256);
    const innerResult = await compare(inner, contract.inner_sha256, printNormalizers(contract));
    if (outerResult.status !== 'same' || innerResult.status !== 'same') throw Error(error);
  }

  return Object.freeze({canonical, normalize, sha256, definitionSource, compare, definition, printTemplate,
    printNormalizers, checkPrintTemplates});
})();

async function reimbursementPageContractInspect(config) {
  const requests = [];
  const http = createReimbursementHttp(config.expected_userid, {prefix:'PAGE_CONTRACT',
    requests, timeout:5000, allowed:['definition', 'gridDefinition', 'detailsTemplate', 'formTemplate']});
  const api = ReimbursementPageContract;
  const cached = new Map();
  function once(key, load) {
    if (!cached.has(key)) cached.set(key, Promise.resolve().then(load));
    return cached.get(key);
  }
  function nativeCallback(path) {
    const leaf = path.split('.').reduce((value, key) => value && Object.getOwnPropertyDescriptor(value, key)?.value, window);
    if (typeof leaf !== 'function') throw Error('PAGE_CONTRACT_CALLBACK_NOT_LOADED');
    return Function.prototype.toString.call(leaf);
  }
  async function staticText(path, binary = false) {
    if (!['customjs/wf_ybx.js', 'uploadFile/jquery.uploadifive.js'].includes(path))
      throw Error('PAGE_CONTRACT_STATIC_SCOPE');
    http.guard();
    const response = await fetch(path, {credentials:'same-origin', redirect:'error',
      ...(binary ? {} : {cache:'no-cache'}), signal:AbortSignal.timeout(5000)});
    if (!response.ok) throw Error('PAGE_CONTRACT_STATIC_UNAVAILABLE');
    const result = binary ? new Uint8Array(await response.arrayBuffer()) : await response.text();
    http.guard();
    return result;
  }
  async function raw(entry) {
    const value = entry.value;
    switch (entry.kind) {
      case 'definition': {
        const pair = await once('W' + value, () => api.definition(http, value, true));
        if (!pair.value || typeof pair.value !== 'object') throw Error('PAGE_CONTRACT_DEFINITION_SHAPE');
        return {source:api.definitionSource(pair.value), wire:pair.wire};
      }
      case 'grid': {
        const {value:response, wire} = await once('Q' + value, () =>
          http.post('loadDefinition.action?type=Q', {funcNo:value, projid:'WF_YBX'}, 'json', true));
        if (!Array.isArray(response) || response.length !== 1) throw Error('PAGE_CONTRACT_GRID_SHAPE');
        return {source:JSON.stringify(api.canonical(response[0])), wire};
      }
      case 'print':
      case 'print-inline': {
        const text = await once(value, () => api.printTemplate(http, value));
        if (entry.kind === 'print') return text;
        return {source:[...text.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)]
          .filter(match => !/\bsrc\s*=/i.test(match[1])).map(match => match[2]).join('\n'), wire:text};
      }
      case 'form':
        return once(value, () => http.post('common_getCustomFormFileContent.action', {filename:value}, 'text'));
      case 'callback':
        return nativeCallback(value);
      case 'static-callback': {
        const source = await once('customjs/wf_ybx.js', () => staticText('customjs/wf_ybx.js'));
        const marker = 'function ' + value + '(';
        const start = source.indexOf(marker);
        if (start < 0 || source.indexOf(marker, start+1) >= 0) throw Error('PAGE_CONTRACT_STATIC_CALLBACK');
        const end = source.indexOf('\nfunction ', start+marker.length);
        const section = source.slice(start, end < 0 ? undefined : end);
        return section.slice(0, section.lastIndexOf('}')+1);
      }
      case 'plugin':
        return staticText('uploadFile/jquery.uploadifive.js', true);
      default:
        throw Error('PAGE_CONTRACT_NEEDS_BUSINESS_CONTEXT');
    }
  }
  const items = [];
  for (const entry of config.entries) {
    try {
      const capture = await raw(entry);
      const source = capture.source ?? capture;
      const original = capture.wire ?? source;
      const comparison = await api.compare(source, entry.expected, entry.normalizers);
      const item = {module:entry.module, field:entry.field, kind:entry.kind, value:entry.value, ...comparison};
      if (comparison.status !== 'same') {
        if (typeof original === 'string') item.raw = original;
        else {
          let binary='';
          for (let i=0;i<source.length;i+=16384) binary+=String.fromCharCode(...source.subarray(i,i+16384));
          item.raw_base64=btoa(binary);
        }
        if (capture.wire !== undefined && source !== original) {
          item.fingerprint_input = source;
          item.fingerprint_input_sha256 = await api.sha256(source);
        }
        item.raw_sha256 = await api.sha256(original);
        item.status = 'changed';
      }
      items.push(item);
    } catch (error) {
      items.push({module:entry.module, field:entry.field, kind:entry.kind, value:entry.value, expected:entry.expected,
        status:'unavailable',error:String(error.message || error)});
    }
  }
  http.guard();
  return {ok:true, action:'contracts-check', expected_userid:config.expected_userid, page:location.href,
    system_write:false, business_transport:'native_http', items, requests};
}

// 门户签发的参数只留在当前浏览器。对外只返回固定路径与核对状态。
function reimbursementPortalContract(config) {
  const path = location.pathname.replace(/;jsessionid=[^/]+/ig, '');
  if (location.origin !== config.origin || path !== config.path)
    return {state:'portal_not_current'};
  const entry = config.entry;
  if (!entry || entry.status !== 'enabled') return {state:'portal_entry_unavailable'};
  if (config.expected_userid && typeof window.jQuery?.UC?.bindData === 'function') {
    const userid = window.jQuery.UC.bindData('#0-userinfo.userid#');
    if (typeof userid === 'string' && userid && userid !== config.expected_userid)
      return {state:'portal_account_mismatch'};
  }
  const links = [...document.querySelectorAll('a')].filter(link =>
    link.textContent.trim() === entry.label && link.getClientRects().length);
  const changed = reason => ({state:'finance_entry_contract_changed', reason, matches:links.length});
  if (links.length !== 1) return changed('入口数量变化');
  const href = (links[0].getAttribute('href') || '').match(/^javascript:\s*navToPrj\(\s*(['"])([A-Za-z0-9_]+)\1\s*\)\s*;?$/);
  if (!href || href[2] !== entry.project) return changed('入口链接变化');
  const raw = document.getElementById(entry.project)?.getAttribute('url') || '';
  const mode = raw.startsWith('WINOPEN') ? 'WINOPEN' : raw.startsWith('ERPURL') ? 'ERPURL' : 'frame';
  if (!raw || mode !== entry.mode) return changed('入口形态变化');
  let target;
  try {
    target = new URL(mode === 'frame' ? raw : raw.slice(mode.length), location.href);
  } catch (_) {
    return changed('目标地址变化');
  }
  const keys = [...target.searchParams.keys()].sort();
  if (target.origin !== config.origin || target.pathname !== entry.entry_path || target.username ||
      target.password || target.hash || JSON.stringify(keys) !== JSON.stringify(entry.query_keys) ||
      keys.some(key => !target.searchParams.get(key))) return changed('目标地址或参数变化');
  if (config.navigate) location.assign(target.href);
  return {state:config.navigate ? 'finance_entry_opened' : 'portal_entry_available',
    transport:'native_entry_url', ui_actions_executed:false};
}
