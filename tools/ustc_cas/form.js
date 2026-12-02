function inspectUstcCas(serviceId) {
  const path = 'https://id.ustc.edu.cn/cas/login';
  const normalPath = value => value.replace(/;jsessionid=[^/]+/ig, '');
  const url = new URL(location.href);
  const stopped = state => ({state, login_verified:false});
  if (url.origin !== 'https://id.ustc.edu.cn' || normalPath(url.pathname) !== '/cas/login' || url.username || url.password)
    return stopped('wrong_login_page');
  const finance = serviceId === 'finance';
  if (!finance && serviceId !== 'owner') return stopped('wrong_login_service');
  let service;
  if (finance) {
    const targets = url.searchParams.getAll('service');
    if (targets.length !== 1) return stopped('wrong_login_service');
    try { service = new URL(targets[0]); } catch (_) { return stopped('wrong_login_service'); }
    if (!['https://cwzh.ustc.edu.cn','http://cwzh.ustc.edu.cn'].includes(service.origin) ||
        !['/WFManager/home2.jsp','/YBX/main.jsp'].includes(normalPath(service.pathname)) || service.username || service.password)
      return stopped('wrong_login_service');
  }
  const visible = element => {
    if (!element?.getClientRects().length) return false;
    if (typeof getComputedStyle !== 'function') return true;
    const style = getComputedStyle(element);
    return style.visibility !== 'hidden' && style.visibility !== 'collapse' && style.display !== 'none';
  };
  const usable = element => visible(element) && !element.disabled && !element.readOnly;
  const base = {path, login_verified:false, service_verified:finance, ...(finance ? {service_host:'cwzh.ustc.edu.cn'} : {})};
  const inputs = [...document.querySelectorAll('input')];
  const challenge = inputs.some(e => visible(e) && (e.autocomplete === 'one-time-code' ||
    /captcha|otp|sms|verification|验证码/i.test([e.name,e.id,e.placeholder].join(' '))));
  if (challenge || [...document.querySelectorAll('.captcha,.geetest_panel,[id*=captcha],[id*=Captcha]')].some(visible))
    return {...base, state:'challenge_required'};
  if ([...document.querySelectorAll('[role=alert],.error,.error-message,.alert-danger')].some(e => visible(e) && e.textContent.trim()))
    return {...base, state:'login_error', login_error_present:true};
  const user = document.getElementById('nameInput');
  const passwords = [...document.querySelectorAll('input[type=password]')].filter(visible);
  const button = document.getElementById('submitBtn');
  const usernameControl = usable(user), passwordControl = passwords.length === 1 && usable(passwords[0]);
  const controls = usernameControl && passwordControl && visible(button);
  const modal = [...document.querySelectorAll('dialog[open],[role=dialog][aria-modal=true]')].find(visible);
  if (modal && !modal.contains(button)) return {...base,state:'owner_interaction_required'};
  const result = {...base, state:controls ? 'login_required' : 'login_controls_not_ready',
    username_control_ready:usernameControl, password_control_ready:passwordControl, controls_ready:controls,
    username_ready:usernameControl && !!user.value, password_ready:passwordControl && !!passwords[0].value,
    login_enabled:visible(button) && !button.disabled && button.getAttribute?.('aria-disabled') !== 'true'};
  if (!finance || !controls) return result;
  // The official page may use a JavaScript button or a native form. An explicit submit target must stay on this CAS request.
  const forms = new Set([user.form,passwords[0].form,button.form].filter(Boolean));
  if (forms.size > 1) return {...result,state:'login_controls_not_ready',controls_ready:false};
  const targets = [...forms].map(form => form.action).filter(Boolean);
  if (button.hasAttribute?.('formaction')) targets.push(button.formAction);
  for (const target of targets) {
    let action;
    try { action = new URL(target, url.href); } catch (_) { return {...base,state:'wrong_login_service'}; }
    const services = action.searchParams.getAll('service');
    if (action.origin !== url.origin || normalPath(action.pathname) !== '/cas/login' || action.username || action.password ||
        services.length > 1 || (services.length === 1 && services[0] !== url.searchParams.get('service')))
      return {...base,state:'wrong_login_service'};
  }
  return result;
}
