/* 只读取当前财务/CAS页的账号和页面类型，从不读取密码或凭据引用。 */
const ReimbursementAccount = (() => {
  function session() {
    const origin = location.origin;
    const pathname = location.pathname.replace(/;jsessionid=[^/]+/ig, '');
    const path = origin + pathname;
    const observation = (page_type, fields = {}) =>
      ({path, page_type, userid:null, identity_verified:false, ...fields});
    if (origin === 'https://id.ustc.edu.cn')
      return observation(pathname === '/cas/login' ? 'cas' : 'other');
    if (!['https://cwzh.ustc.edu.cn','http://cwzh.ustc.edu.cn'].includes(origin))
      return observation('other');
    if (pathname === '/YBX/login.html') return observation('finance-login');
    const $ = window.jQuery;
    const boundUser = () => $.UC.bindData('#0-userinfo.userid#');
    if (pathname === '/WFManager/home2.jsp') {
      // 首页的 userid 输入框可以填入他人账号，不能作为登录身份证据。
      const userid = typeof $?.UC?.bindData === 'function' ? boundUser() : null;
      return observation('finance-portal', {userid, identity_verified:typeof userid === 'string' && !!userid});
    }
    const project = pathname === '/YBX/main.jsp' ? 'WF_YBX' :
      pathname === '/WF_CWQ/main2.jsp' ? 'WF_CWQ' : null;
    if (!project) return observation('other');
    const userid = $?.getProjID?.() === project && typeof $.UC?.bindData === 'function' ? boundUser() : null;
    return observation(project === 'WF_YBX' ? 'finance' : 'project-query', {
      userid, identity_verified:typeof userid === 'string' && !!userid,
      serial:userid && project === 'WF_YBX' ? String($.UC.bindData('#61-serialno#') || '') || null : null});
  }

  function normalizeHiddenAccount(source) {
    const account = /^(    <div id="sys_abc" style="display: none">\r?\n      )[A-Za-z0-9]{3,32}(\r?\n    <\/div>\r?$)/gm;
    if ([...source.matchAll(account)].length !== 1) throw Error('PAGE_CONTRACT_SYS_ABC');
    return source.replace(account, '$1{{YBX_ACCOUNT}}$2');
  }

  return Object.freeze({session, normalizeHiddenAccount});
})();
