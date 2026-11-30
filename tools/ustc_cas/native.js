async function submitUstcCas(mode, identity, memoryUser, memoryPassword) {
  const inspect = /* USTC_CAS_READ_FORM */ inspectUstcCas;
  const stopped = state => ({state, login_submitted:false});
  const first = inspect('finance');
  if (first.state !== 'login_required') return stopped(first.state);
  const url = location.href, originalDocument = document;
  const user = document.getElementById('nameInput'), button = document.getElementById('submitBtn');
  const visiblePasswords = () => [...document.querySelectorAll('input[type=password]')].filter(e => e.getClientRects().length &&
    (typeof getComputedStyle !== 'function' || !['hidden','collapse'].includes(getComputedStyle(e).visibility)));
  const passwordBox = visiblePasswords()[0];
  const form = button.form, formAction = form?.action;
  const submitted = () => ({state:'login_submitted',login_submitted:true});
  if (globalThis.__ustcCasLoginClicked || globalThis.__ustcCasHttpSubmitted) return submitted();
  let username, password;
  if (mode === 'memory') {
    if (!identity || memoryUser !== identity || (user.value && user.value !== identity)) return stopped('identity_mismatch');
    if (passwordBox.value && passwordBox.value !== memoryPassword) return stopped('credential_required');
    username = memoryUser; password = memoryPassword;
  } else if (mode === 'autofill' && /^[a-f0-9]{64}$/.test(identity)) {
    username = user.value; password = passwordBox.value;
    if (!username || !password) return stopped('credential_required');
    if (!globalThis.crypto?.subtle) return stopped('native_error');
    const bytes = await globalThis.crypto.subtle.digest('SHA-256',new TextEncoder().encode(username));
    const digest = Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2,'0')).join('');
    if (digest !== identity) return stopped('identity_mismatch');
  } else {
    return stopped('identity_mismatch');
  }
  if (!password || password.length > 8192) return stopped('credential_required');

  // Re-read the trusted service and the exact controls after each event: site code can replace either field or ask for MFA.
  function verify(requireUser, requirePassword) {
    if (document !== originalDocument || location.href !== url) return 'wrong_login_page';
    const now = inspect('finance');
    if (now.state !== 'login_required') return now.state;
    if (document.getElementById('nameInput') !== user || document.getElementById('submitBtn') !== button ||
        visiblePasswords()[0] !== passwordBox ||
        button.form !== form || form?.action !== formAction) return 'login_controls_not_ready';
    if ((requireUser || user.value) && user.value !== username) return 'identity_mismatch';
    if ((requirePassword || passwordBox.value) && passwordBox.value !== password) return 'credential_required';
    return null;
  }
  const hydrated = mode === 'autofill';
  let issue = verify(hydrated, hydrated);
  if (issue) return stopped(issue);
  const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value')?.set;
  if (!setValue) return stopped('login_controls_not_ready');
  // Let the school's own form handle validation, encryption, challenges and the final navigation.
  for (const [field,value] of [[user,username],[passwordBox,password]]) {
    setValue.call(field,value);
    for (const kind of ['input','change']) {
      field.dispatchEvent(new Event(kind,{bubbles:true,composed:true}));
      await Promise.resolve();
      issue = verify(true, field === passwordBox || hydrated);
      if (issue) return stopped(issue);
    }
  }
  for (let turn = 0; turn < 32; turn++) {
    issue = verify(true,true);
    if (issue) return stopped(issue);
    if (!button.disabled && button.getAttribute?.('aria-disabled') !== 'true') {
      if (globalThis.__ustcCasLoginClicked) return submitted();
      globalThis.__ustcCasLoginClicked = true;
      button.click();
      return submitted();
    }
    await new Promise(resolve => setTimeout(resolve,50));
  }
  return stopped('login_controls_not_ready');
}
