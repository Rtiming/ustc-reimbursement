"""门户（home2.jsp）只读不导航：进入智能报销、项目查询等子系统一律在同窗口另开后台标签。

学校门户的入口本来就是WINOPEN（另开窗口）；以前工具在门户标签里location.assign，把门户本身跳走，
下一次会话恢复就没有门户可回（D0009遗留，2026-12-01按D0021修正）。这里只做一件事：
用登记的门户契约让扩展在门户页内核对入口、另开标签，回传新标签身份与“门户是否原样”。
签发的入口地址只留在浏览器里。
"""
import json
import re

ENTRY_FIELDS = ('label', 'project', 'mode', 'entry_path', 'query_keys')
RESULT_STATES = {'finance_entry_opened', 'portal_not_current', 'portal_account_mismatch',
                 'finance_entry_contract_changed'}


def entry_config(name):
    from finance_page_contracts import portal_contract
    contract = portal_contract(name)
    entry = contract.get('entry') or {}
    if entry.get('status') != 'enabled':
        raise ValueError(f'门户入口{name}未启用，不另开')
    return {key: entry[key] for key in ENTRY_FIELDS}


def parse_result(raw, *, portal_tab_id, window_id):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError('门户另开入口回执不是JSON') from None
    if not isinstance(value, dict) or value.get('state') not in RESULT_STATES:
        raise ValueError('门户另开入口回执状态未知')
    if 'href' in value or any(isinstance(v, str) and 'context=' in v for v in value.values()):
        raise ValueError('回执不应带门户签发的入口地址')
    if value.get('portal_tab_id') != str(portal_tab_id) or value.get('window_id') != str(window_id):
        raise ValueError('门户另开入口回执的标签或窗口不符')
    if value['state'] == 'finance_entry_opened':
        if (not re.fullmatch(r'[0-9]+', str(value.get('new_tab_id', ''))) or value['new_tab_id'] == str(portal_tab_id)
                or value.get('portal_navigation_requested') is not False or value.get('foreground_requested') is not False):
            raise ValueError('另开标签身份或门户保护未闭合')
    return value


def open_entry(bridge, tab_id, name, *, expected_userid, binding, timeout=15):
    """binding：Mac给tab_id_namespace与expected_window_id；Windows给expected_window_id与expected_epoch。"""
    raw = bridge.portal_open_entry(str(tab_id), entry_config(name), expected_userid=expected_userid,
                                   timeout=timeout, **binding)
    return parse_result(raw, portal_tab_id=tab_id, window_id=binding['expected_window_id'])
