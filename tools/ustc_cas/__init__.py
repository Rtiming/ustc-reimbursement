"""科大统一身份认证的页面检查和本人登录等待。浏览器、凭据与站点回读由调用方提供。"""
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

MODULE = Path(__file__).resolve().parent
OWNER_SITES = {'publicity': 'service.ustc.edu.cn', 'classroom': 'young.ustc.edu.cn'}


@lru_cache(maxsize=1)
def form_function():
    return (MODULE / 'form.js').read_text(encoding='utf-8').strip()


@lru_cache(maxsize=1)
def native_function():
    template = (MODULE / 'native.js').read_text(encoding='utf-8').strip()
    marker = '/* USTC_CAS_READ_FORM */ inspectUstcCas'
    if template.count(marker) != 1:
        raise ValueError('invalid_cas_template')
    return template.replace(marker, form_function())


def inspection_expression(service='owner'):
    """Evaluate in the CAS page to obtain a redacted object. Owner mode cannot submit credentials."""
    if service not in {'finance', 'owner'}:
        raise ValueError('unregistered_cas_service')
    return '(' + form_function() + ')(' + json.dumps(service) + ')'


def autofill_source(expected_username):
    """Promise of a JSON receipt for the native bridge. Never embed the account or password."""
    if not isinstance(expected_username, str) or not re.fullmatch(r'[A-Za-z0-9_@.+-]{2,128}', expected_username):
        raise ValueError('invalid_expected_username')
    digest = sha256(expected_username.encode('utf-8')).hexdigest()
    return 'Promise.resolve((' + native_function() + ')("autofill",' + json.dumps(digest) + ')).then(JSON.stringify)'


def observe(evaluate, *, service='owner'):
    """Read only the current CAS form. No navigation, focus change or credential access."""
    value = evaluate(inspection_expression(service))
    states = {'login_required','login_controls_not_ready','challenge_required','login_error','wrong_login_page','wrong_login_service','owner_interaction_required'}
    if not isinstance(value, dict) or value.get('state') not in states:
        return {'state':'observation_unavailable', 'login_verified':False}
    flags = ('service_verified','controls_ready','username_control_ready','password_control_ready','username_ready',
             'password_ready','login_enabled','login_error_present')
    return {'state':value['state'], 'login_verified':False,
            **{key:value[key] for key in flags if type(value.get(key)) is bool}}


def wait_for_owner_login(page, *, site, site_ready, timeout=180, settle=2):
    """Wait on an owner's existing visible Playwright page and confirm the registered application's marker."""
    host = OWNER_SITES[site]
    end = time.monotonic() + timeout
    since = None
    last = 'waiting_for_site'
    while time.monotonic() < end:
        url = urlsplit(page.url)
        origin = (url.scheme, url.netloc)
        ready = False
        if origin == ('https', host):
            last = 'site_identity_pending'
            try:
                ready = bool(site_ready())
                checked = urlsplit(page.url)
                ready = ready and (checked.scheme, checked.netloc) == ('https', host)
            except Exception:
                # A redirect can destroy the old document between reading the URL and evaluating the marker.
                pass
        elif origin == ('https', 'id.ustc.edu.cn'):
            try:
                observed = observe(page.evaluate)
                last = observed['state']
            except Exception:
                last = 'waiting_for_site'
        else:
            last = 'waiting_for_site'
        if ready:
            if since is None:
                since = time.monotonic()
            if time.monotonic() - since >= settle:
                return {'state':'site_ready', 'site':site, 'login_verified':True}
        else:
            since = None
        page.wait_for_timeout(400)
    return {'state':'login_timeout', 'last_observation':last, 'site':site, 'login_verified':False}
