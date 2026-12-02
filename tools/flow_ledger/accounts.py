"""资金账户：从付款方式文字识别账户，生成和合并账户清单，按文字解析回账户。

银行、钱包的写法只在下面两张表里维护；新银行或新钱包加一行即可。
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from .schema import fields, path as table_path
from .store import FlowError, audit, mask_digits, read_csv, write_csv

BANKS = [  # (写法正则, 代码, 名称)
    (r'建设银行|建行', 'CCB', '建设银行'), (r'中国银行|中行', 'BOC', '中国银行'), (r'招商银行|招行', 'CMB', '招商银行'),
    (r'工商银行|工行', 'ICBC', '工商银行'), (r'邮政储蓄|邮储', 'PSBC', '邮储银行'), (r'农业银行|农行', 'ABC', '农业银行'),
    (r'交通银行|交行', 'BOCOM', '交通银行'), (r'网商银行', 'MYBANK', '网商银行'), (r'中信银行', 'CITIC', '中信银行'),
    (r'民生银行', 'CMBC', '民生银行'), (r'浦发银行', 'SPDB', '浦发银行'), (r'兴业银行', 'CIB', '兴业银行'),
    (r'光大银行', 'CEB', '光大银行'), (r'平安银行', 'PAB', '平安银行'), (r'广发银行', 'CGB', '广发银行'),
    (r'北京银行', 'BOB', '北京银行'), (r'微众银行', 'WEBANK', '微众银行'), (r'徽商银行', 'HSB', '徽商银行'),
]
CARD_KINDS = [  # (写法正则, 代码, 类型)
    (r'数字人民币', 'ECNY', '数字人民币'), (r'信用卡|贷记卡', 'CREDIT', '信用卡'),  # 万事达、VISA是卡组织，借记卡也有
    (r'储蓄卡|借记卡', 'DEBIT', '借记卡'),
]
WALLETS = [  # (写法正则, 代码, 机构, 类型)；顺序有意义：小荷包/零钱通排在前面
    (r'支付宝小荷包|小荷包', 'ALIPAY-XIAOHEBAO', '支付宝', '钱包余额'),
    (r'花呗', 'HUABEI', '支付宝', '消费信贷'),
    (r'余额宝', 'YUEBAO', '支付宝', '理财余额'),
    (r'零钱通', 'WECHAT-LQT', '微信支付', '理财余额'),
    (r'零钱', 'WECHAT-BALANCE', '微信支付', '钱包余额'),
    (r'白条', 'JD-BAITIAO', '京东', '消费信贷'),
    (r'账户余额|支付宝余额', 'ALIPAY-BALANCE', '支付宝', '钱包余额'),
    (r'理财通', 'WECHAT-LCT', '微信支付', '理财余额'),
    (r'单车骑行卡|哈啰骑行卡|骑行卡', 'PREPAID-BIKE', '出行骑行卡', '预付卡'),
    (r'他人代付账户|他人代付', 'THIRD-PARTY-PAY', '他人代付', '代付账户'),
]
PROMO = re.compile(r'立减|红包|优惠|券|积分|抵扣|折扣|福利金|碰一下')
SCHOOL = re.compile(r'对公')
NOT_PERSON = re.compile(r'账号|账户|待核|实名|付款|资料|学校|大学|公司')


def valid_holder(name: str) -> bool:
    """付款人像人名才当账户持有人；“当前手机支付宝账号”“实名待核”这类说明不算。"""
    return bool(re.fullmatch(r'[\u4e00-\u9fa5·]{2,6}', name or '')) and not NOT_PERSON.search(name)


def clean_label(text: str) -> str:
    """别名去掉金额、括号说明和渠道前缀，只留账户写法本身。"""
    text = re.sub(r'[（(](组合支付|以截图|平台记载|找人周转)[^）)]*[）)]', '', text)
    text = re.sub(r'\s*\d+\.\d{1,2}\s*元?', '', text)
    text = re.sub(r'\s+\d{1,3}$', '', text)
    if re.match(r'^(支付宝|微信)[（(]', text):
        text = re.sub(r'^(支付宝|微信)[（(]', '', text)
        text = text[:-1] if text.endswith(('）', ')')) and text.count('(') + text.count('（') < \
            text.count(')') + text.count('）') else text
    return mask_digits(text.strip())


def parse_funding(text: str, channel: str = '') -> list[dict]:
    """一段付款方式文字 → 资金来源列表；组合支付拆成多段，纯优惠部分丢掉。"""
    value = text or ''
    if SCHOOL.search(value):
        return [{'code': 'SCHOOL-PUBLIC', 'institution': '学校', 'kind': '学校经费卡', 'tail4': '', 'holder_scoped': False,
                 'label': '对公转账'}]
    parts = re.split(r'[；;，,／/＋+&、]|\s\+\s', value)
    found, seen = [], set()
    for part in parts:
        part = part.strip()
        if not part:
            continue
        # 骑行卡抵扣属于预付卡权益，先识别再过滤纯红包/立减
        item = _parse_part(part, channel=channel)
        if item is None and PROMO.search(part):
            continue
        if item and (item['code'], item['tail4']) not in seen:
            seen.add((item['code'], item['tail4']))
            found.append(item)
    return found


def _parse_part(part: str, channel: str = '') -> dict | None:
    for pattern, code, name in BANKS:
        if re.search(pattern, part):
            kind_code, kind = 'CARD', '银行卡'
            for kpat, kcode, kname in CARD_KINDS:
                if re.search(kpat, part):
                    kind_code, kind = kcode, kname
                    break
            digits = re.findall(r'(?<!\d)(\d{4})(?!\d)', part)
            return {'code': f'{code}-{kind_code}', 'institution': name, 'kind': kind,
                    'tail4': digits[-1] if digits else '', 'holder_scoped': not digits, 'label': clean_label(part)}
    for pattern, code, institution, kind in WALLETS:
        m = re.search(pattern, part)
        if m:
            holder_scoped = code != 'THIRD-PARTY-PAY'
            return {'code': code, 'institution': institution, 'kind': kind, 'tail4': '', 'holder_scoped': holder_scoped,
                    'label': m.group()}
    # 裸“余额”或“余额(找人周转)”只在支付宝上下文里映射到支付宝账户余额，避免跨渠道误认
    if channel == '支付宝' and re.match(r'^余额(?:[（(][^）)]*[）)])?$', part):
        return {'code': 'ALIPAY-BALANCE', 'institution': '支付宝', 'kind': '钱包余额', 'tail4': '',
                'holder_scoped': True, 'label': '余额'}
    return None


BANK_CODES = {code for _, code, _ in BANKS}


def account_id(item: dict, holder: str) -> str:
    if item['code'] in {'SCHOOL-PUBLIC', 'THIRD-PARTY-PAY'}:
        return f'ACC-{item["code"]}'
    if item['tail4']:
        return f'ACC-{item["code"]}-{item["tail4"]}'
    return f'ACC-{item["code"]}-{holder or "未知"}'


def _resolve_item(item: dict, holder: str, accounts: list[dict]) -> str:
    """单个资金腿 → 规范账户ID；同机构同尾号仅在持有人一致时合并，防止跨人串联。"""
    acc = account_id(item, holder)
    scoped = item['code'] not in {'SCHOOL-PUBLIC', 'THIRD-PARTY-PAY'}
    matches = [r for r in accounts if r['account_id'] == acc]
    if matches and (not scoped or all(r.get('holder', '') == holder for r in matches)):
        return acc
    inst = item['code'].split('-')[0]
    if item['tail4']:
        cands = [r['account_id'] for r in accounts
                 if r['account_id'].startswith(f'ACC-{inst}-') and r.get('tail4') == item['tail4']
                 and r.get('holder', '') == holder]
    elif inst in BANK_CODES:
        cands = [r['account_id'] for r in accounts
                 if r['account_id'].startswith(f'ACC-{inst}-') and r.get('tail4') and r.get('holder') == holder]
    else:
        cands = []
    if len(cands) == 1:
        return cands[0]
    if item['tail4'] and any(r.get('institution') == item['institution'] and
                             r.get('tail4') == item['tail4'] and r.get('holder') != holder for r in accounts):
        return ''
    return '' if matches or len(cands) > 1 else acc


def build_accounts(view: dict, existing: list[dict]) -> tuple[list[dict], list[dict]]:
    """从各台账付款方式和AI台账的付款账户生成账户；已有行的人工字段保留，只补别名和证据数。"""
    existing_by_id = {r['account_id']: r for r in existing}
    found: dict[str, dict] = {}
    issues = []
    holders: dict[str, Counter] = defaultdict(Counter)
    texts = [(p.get('method', ''), p.get('_payer', '')) for p in view['payments']]
    texts += [(f'{r.get("payment_account", "")} {r.get("card_last4", "")}'.strip(), r.get('_payer', ''))
              for r in view['ai_expenses'] if r.get('payment_account') or r.get('card_last4')]
    cards_of = defaultdict(set)
    for text, holder in texts:
        holder = holder if valid_holder(holder) else ''
        for item in parse_funding(text):
            if item['tail4'] and holder:
                cards_of[(holder, item['code'])].add(item['tail4'])
    for text, holder in texts:
        holder = holder if valid_holder(holder) else ''
        for item in parse_funding(text):
            if not item['tail4'] and item['code'].split('-')[0] in BANK_CODES and len(cards_of.get((holder, item['code']), ())) == 1:
                item['tail4'] = next(iter(cards_of[(holder, item['code'])]))  # 没写尾号：并到此人唯一那张同行同类卡
            acc = account_id(item, holder)
            unscoped = item['code'] in {'SCHOOL-PUBLIC', 'THIRD-PARTY-PAY'}
            current = found.get(acc) or existing_by_id.get(acc)
            if not unscoped and current and current.get('holder', '') != holder:
                issues.append({'account_id': acc, 'problem': '同尾号持有人不一致，待确认', 'holder': holder})
                continue
            row = found.setdefault(acc, {'account_id': acc, 'holder': '' if unscoped else holder,
                                         'kind': item['kind'], 'institution': item['institution'],
                                         'tail4': item['tail4'], 'currency': 'CNY', '_aliases': set(), '_n': 0})
            row['_aliases'].add(item['label'])
            row['_n'] += 1
            if holder and not unscoped:
                holders[acc][holder] += 1
    by_id = {r['account_id']: dict(r) for r in existing}
    for acc, row in sorted(found.items()):
        if len(holders[acc]) > 1:
            issues.append({'account_id': acc, 'problem': '同一张卡出现多个付款人（取笔数最多的）',
                           'holders': dict(holders[acc])})
        if holders[acc] and row['tail4']:
            row['holder'] = holders[acc].most_common(1)[0][0]
        if acc not in by_id and row['tail4']:  # 同机构同尾号、同一持有人已登记（类型写法不同）就并进去
            inst = acc.split('-')[1]
            same = [k for k, v in by_id.items() if k.split('-')[1:2] == [inst] and v.get('tail4') == row['tail4']
                    and v.get('holder', '') == row['holder']]
            if len(same) == 1:
                acc = same[0]
        current = by_id.get(acc)
        aliases = set(filter(None, (current or {}).get('aliases', '').split('；'))) | row['_aliases']
        if current:
            current['aliases'] = '；'.join(sorted(aliases))
            current['evidence'] = f'台账付款{row["_n"]}笔'
        else:
            by_id[acc] = {k: v for k, v in row.items() if not k.startswith('_')}
            by_id[acc].update({'aliases': '；'.join(sorted(aliases)), 'evidence': f'台账付款{row["_n"]}笔'})
    return sorted(by_id.values(), key=lambda r: r['account_id']), issues


def resolve(text: str, holder: str, accounts: list[dict], *, channel: str = '', direction: str = '',
            kind: str = '') -> str:
    """付款方式文字 → 已登记主账户；组合支付取第一段；微信非退款收入`/`落零钱；找不到返回空。"""
    items = parse_funding(text, channel=channel)
    if items:
        return _resolve_item(items[0], holder, accounts)
    # 微信收入（非原路退款）账单里支付方式固定写`/`，钱实际进入本人微信零钱
    if channel == '微信支付' and direction == '收入' and kind != '退款' and (text or '').strip() in {'', '/'}:
        cand = f'ACC-WECHAT-BALANCE-{holder or "未知"}'
        return '' if any(r['account_id'] == cand and r.get('holder') != holder for r in accounts) else cand
    return ''


def resolve_all(text: str, holder: str, accounts: list[dict], *, channel: str = '') -> list[str]:
    """组合支付返回所有资金账户ID，供银行扣款腿配对使用。"""
    out = []
    for item in parse_funding(text, channel=channel):
        acc = _resolve_item(item, holder, accounts)
        if acc and acc not in out:
            out.append(acc)
    return out


def owner_accounts(accounts: list[dict], owner: str) -> set[str]:
    return {r['account_id'] for r in accounts if r.get('holder') == owner}


def new_account(account_id: str, *, kind: str, institution: str, holder: str, tail4: str = '', aliases: str = '',
                evidence: str = '', note: str = '') -> dict:
    if not re.fullmatch(r'ACC-[A-Z]+(-[A-Z]+)*-[^\s]+', account_id):
        raise ValueError(f'账户ID格式应为ACC-<机构>-<类型>-<尾号或持有人>：{account_id}')
    if tail4 and not re.fullmatch(r'\d{4}', tail4):
        raise ValueError('tail4只能是4位数字')
    return {'account_id': account_id, 'holder': holder, 'kind': kind, 'institution': institution, 'tail4': tail4,
            'currency': 'CNY', 'aliases': aliases, 'evidence': evidence, 'note': note}


def auto_accounts(funding_texts: list[str], holder: str, existing: list[dict], evidence: str, *,
                  channel: str = '') -> list[dict]:
    """本人账单里出现的付款方式都是这个人的账户：逐腿识别，没登记的按识别结果补登。"""
    known = {r['account_id'] for r in existing}
    added: dict[str, dict] = {}
    for text in funding_texts:
        for item in parse_funding(text, channel=channel):
            if item['code'] == 'SCHOOL-PUBLIC':
                continue
            pool = existing + list(added.values())
            acc = _resolve_item(item, holder, pool)
            if not acc or acc in known or acc in added:
                continue
            acc_holder = '' if item['code'] == 'THIRD-PARTY-PAY' else holder
            added[acc] = new_account(acc, kind=item['kind'], institution=item['institution'], holder=acc_holder,
                                     tail4=item['tail4'], aliases=item['label'], evidence=evidence)
    return list(added.values())


def migrate_account_id(home, old_id, new_id, *, apply=False, replacement=None, device='account-migration'):
    """调用方在写锁内调用。迁移引用后最后替换账户行，中断可用原ID重试。"""
    registry = read_csv(table_path(home, 'accounts'), fields('accounts'))
    old = next((a for a in registry if a['account_id'] == old_id), None)
    if not old or old_id == new_id or any(a['account_id'] == new_id for a in registry):
        raise FlowError('旧账户不存在或新ID与现有账户冲突')
    row = {**old, **(replacement or {}), 'account_id': new_id}
    if row['holder'] != old['holder']:
        raise FlowError('替换账户ID不能更换持有人')
    new_account(new_id, kind=row['kind'], institution=row['institution'], holder=row['holder'], tail4=row['tail4'])
    updates, counts = {}, {}
    for table in ('flow_records', 'flow_links', 'flow_sources', 'accounts'):
        data = registry if table == 'accounts' else read_csv(table_path(home, table), fields(table))
        count = 0
        for entry in data:
            before = dict(entry)
            if table == 'accounts':
                if entry['account_id'] == old_id:
                    entry.update(row)
                if entry.get('repay_from') == old_id:
                    entry['repay_from'] = new_id
            elif table == 'flow_links':
                if entry.get('target_kind') == 'account' and entry.get('target_id') == old_id:
                    entry['target_id'] = new_id
                if entry.get('account_id') == old_id:
                    entry['account_id'] = new_id
            else:
                ids = entry['account_id'].split(';')
                if old_id in ids:
                    if entry.get('holder') and entry['holder'] != row['holder']:
                        raise FlowError('引用的持有人与旧账户不一致')
                    if new_id in ids:
                        raise FlowError('同一来源同时引用新旧账户')
                    entry['account_id'] = ';'.join(new_id if a == old_id else a for a in ids)
                if table == 'flow_sources' and entry.get('note') == '整份属于' + old_id:
                    entry['note'] = '整份属于' + new_id
                    entry['account_id'] = entry['account_id'] or new_id
            count += before != entry
        counts[table] = count
        if count:
            updates[table] = data
    if apply:
        for table, data in updates.items():
            columns = list(dict.fromkeys([*fields(table), *(k for r in data for k in r)]))
            write_csv(table_path(home, table), columns, data)
        audit(home, device, [dict(entity_type='account', entity_id=new_id, event='replace', note=old_id)])
    return dict(old_id=old_id, new_id=new_id, counts=counts, applied=apply, account=row)
