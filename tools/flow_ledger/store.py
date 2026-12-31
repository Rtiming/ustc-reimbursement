"""流水处的路径、配置、CSV读写、金额与时间、商户归一提取、审计、进程与设备写锁和回执。"""
from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import os
import re
import socket
import shutil
import uuid
from contextvars import ContextVar
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows无fcntl
    fcntl = None

REPO = Path(__file__).resolve().parents[2]
BEIJING = timezone(timedelta(hours=8))
PROFILE_SCHEMA = 'ai-ledger-profile.v1'
CONFIG_SCHEMA = 'flow-ledger-config.v1'
LOCK_HOURS = 12


class FlowError(Exception):
    pass


# ---------- 配置 ----------

def load_profile(path: Path | None = None) -> dict:
    """复用AI台账的本机配置；流水处缺省为活动报销目录下的`记账/`，可用`flow_home`覆盖。"""
    candidates = [path] if path else []
    for env in ('FLOW_LEDGER_PROFILE', 'AI_LEDGER_PROFILE'):
        if os.environ.get(env):
            candidates.append(Path(os.environ[env]))
    candidates.append(REPO / '.local' / 'ai-ledger-profile.json')
    for candidate in candidates:
        if candidate and candidate.is_file():
            raw = json.loads(candidate.read_text(encoding='utf-8'))
            if raw.get('schema') != PROFILE_SCHEMA:
                raise FlowError(f'{candidate}: schema应为{PROFILE_SCHEMA}')
            for key in ('lab_home', 'activity_home', 'projects_root'):
                if not raw.get(key):
                    raise FlowError(f'{candidate}: 缺少{key}')
            activity_home = Path(raw['activity_home'])
            profile = {
                'lab_home': Path(raw['lab_home']),
                'activity_home': activity_home,
                'projects_root': Path(raw['projects_root']),
                'aliases': {str(k): Path(v) for k, v in (raw.get('aliases') or {}).items()},
                'flow_home': Path(raw['flow_home']) if raw.get('flow_home') else activity_home.parents[1] / '记账',
                'reimbursement_root': Path(raw['reimbursement_root']) if raw.get('reimbursement_root') else activity_home.parents[1],
                'device': raw.get('device') or os.environ.get('AI_LEDGER_DEVICE') or socket.gethostname(),
                'profile_path': candidate,
            }
            return profile
    raise FlowError('找不到本机配置：用--profile指定，或先按docs/AI费用台账.md装好ai-ledger-profile.json')


def resolve_ref(profile: dict, text: str) -> Path:
    """台账里的跨工作区路径：`fts-spectrometer/…`这类第一段可经aliases映射，其余以Projects为起点。"""
    path = Path(text)
    if path.is_absolute():
        return path
    head = path.parts[0] if path.parts else ''
    if head in profile['aliases']:
        return profile['aliases'][head].joinpath(*path.parts[1:])
    return profile['projects_root'] / path


def load_config(home: Path) -> dict:
    path = home / 'config.json'
    if not path.is_file():
        return {'schema': CONFIG_SCHEMA, 'owner': '', 'owner_aliases': ['本人'], 'school_accounts': {},
                'members': [], 'bank_wallet_counterparties': ['财付通', '支付宝', '京东支付', '网银在线', '银联']}
    data = json.loads(path.read_text(encoding='utf-8'))
    if data.get('schema') != CONFIG_SCHEMA:
        raise FlowError(f'{path}: schema应为{CONFIG_SCHEMA}')
    return data


def local_cache_dir(home: Path) -> Path:
    """本机私有缓存（SQLite索引、进程锁等）；不作为业务正本。"""
    cache = home / '.local'
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def owner_names(config: dict) -> set[str]:
    names = {n for n in [config.get('owner', ''), *config.get('owner_aliases', [])] if n}
    return names


def person_name(text: str, config: dict) -> str:
    """付款人、收款人统一成姓名：去学号和括号说明，“本人*”/“当前手机*”换成owner。"""
    value = (text or '').strip()
    if not value:
        return ''
    value = re.split(r'[\s（(]', value, maxsplit=1)[0]
    owner = config.get('owner', '')
    if owner and (value in set(config.get('owner_aliases', [])) or value.startswith('本人') or value.startswith('当前手机')):
        return owner
    return value


# ---------- CSV ----------

def read_csv(path: Path, expected_fields: list[str] | None = None) -> list[dict]:
    """读CSV；如果提供expected_fields，旧表缺的列按空字符串补齐，保留未知列避免丢失。"""
    path = snapshot_path(path)
    if not path.is_file():
        return []
    with path.open(encoding='utf-8-sig', newline='') as handle:
        rows = [dict(row) for row in csv.DictReader(handle)]
    if expected_fields:
        for row in rows:
            for col in expected_fields:
                row.setdefault(col, '')
    return rows


def write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fields, lineterminator='\n', extrasaction='ignore')
    writer.writeheader()
    for row in rows:
        writer.writerow({k: '' if row.get(k) is None else row.get(k) for k in fields})
    write_text(path, buffer.getvalue(), bom=True)


def write_text(path: Path, text: str, bom: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as handle:
            handle.write(('\ufeff' if bom else '') + text)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def write_json(path: Path, data) -> None:
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2, default=str) + '\n')


# ---------- 金额、时间、编号 ----------

def money(value) -> Decimal | None:
    """'¥1,299.00'、'1299'、'-1.00' → 有限Decimal；空值、NaN/Inf和无法识别返回None，不当0。"""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    text = str(value).strip().replace(',', '').replace('，', '').replace('¥', '').replace('￥', '').replace('元', '')
    if not text or text in {'/', '-', '—'}:
        return None
    try:
        d = Decimal(text)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def fmt_money(value: Decimal | None) -> str:
    return '' if value is None else f'{value.quantize(Decimal("0.01"))}'


TIME_FORMATS = ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y/%m/%d %H:%M:%S', '%Y/%m/%d %H:%M',
                '%Y-%m-%dT%H:%M:%S', '%Y%m%d %H:%M:%S', '%Y-%m-%d', '%Y/%m/%d', '%Y%m%d')


def parse_time(text: str, tz: timezone | None = BEIJING) -> datetime | None:
    value = (text or '').strip()
    if not value:
        return None
    value = re.sub(r'\s+', ' ', value.replace('T', ' ').split('+')[0]).strip()
    if len(value) in (10, 16, 19) and re.fullmatch(r'\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}(?::\d{2})?)?', value):
        try:
            return datetime.fromisoformat(value).replace(tzinfo=tz)
        except ValueError:
            return None
    for fmt in TIME_FORMATS:
        try:
            parsed = datetime.strptime(value, fmt.replace('T', ' '))
        except ValueError:
            continue
        return parsed.replace(tzinfo=tz) if tz else parsed
    return None


def iso(value: datetime | None) -> str:
    return value.isoformat() if value else ''


def day(text: str) -> str:
    return (text or '')[:10]


def norm_ref(text: str) -> str:
    """编号按文本比较：去空白、去制表符和Excel加的前导单引号，大小写保留。"""
    return re.sub(r'\s+', '', (text or '').strip().lstrip("'").strip('\t'))


def stable_id(prefix: str, *parts) -> str:
    digest = hashlib.sha1('|'.join(str(p) for p in parts).encode('utf-8')).hexdigest()[:16]
    return f'{prefix}-{digest}'


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def tail4(text: str) -> str:
    digits = re.findall(r'\d{4,}', text or '')
    return digits[-1][-4:] if digits else ''


def mask_digits(text: str) -> str:
    """长于4位的数字串只留末四位，避免卡号、账号全号进入流水处。"""
    return re.sub(r'\d[\d ]{6,}\d', lambda m: '…' + re.sub(r'\D', '', m.group())[-4:], text or '')


def now() -> str:
    return datetime.now(BEIJING).isoformat(timespec='seconds')


# ---------- 银行掩码对手拆解 ----------

MASKED_CP = re.compile(r'^(?:[A-Z0-9]?\*{3,}\d{0,4}\s*.*|\*+.{0,4}|[（(]特约[）)].*)$')
BANK_NOTE_PREFIX = re.compile(
    r'^(?:(?:财付通|支付宝|京东支付|网银在线|拼多多支付|美团支付|易宝支付|银联|微信支付)-)+'
)
BANK_NOTE_SUFFIX = re.compile(r'[（(](?:云闪付APP|网银平台|特约)[）)]\s*$')


def extract_effective_merchant(flow: dict) -> str:
    """从流水的counterparty/note/description里还原真实商户或交易对手。

    建行等银行PDF常把对手户名打码成`Z******0010 ***公司`或`4******9202 ***商户`，
    真正的业务商户/基金公司/还款平台写在`note`（附言）里，如`财付通-微信支付-零钱通`、
    `支付宝-支付宝-蚂蚁（杭州）基金销售有限公司`、`（特约）滴滴出行科技有限公司`。
    """
    cp = (flow.get('counterparty') or '').strip()
    note = (flow.get('note') or '').strip()
    desc = (flow.get('description') or '').strip()
    # 淘宝闪购在description里带具体门店名（如“卡旺卡(合肥立基大厦店)外卖订单”）
    if cp == '淘宝闪购' and desc:
        return desc
    if cp and not MASKED_CP.match(cp) and cp != '/':
        return cp
    # 对手被银行打码或为空时，优先从附言剥离通道前缀
    if note and note not in {'/', '系统自动', '银联前置', '手机银行', '跨行转出', '跨行汇出', 'POS'}:
        cleaned = BANK_NOTE_PREFIX.sub('', note).strip()
        cleaned = BANK_NOTE_SUFFIX.sub('', cleaned).strip()
        cleaned = re.sub(r'^[（(]特约[）)]', '', cleaned).strip()
        if cleaned:
            return cleaned
    if cp and cp != '/':
        return re.sub(r'^[（(]特约[）)]', '', cp).strip()
    return desc if desc and desc != '/' else ''


# ---------- 审计、写入锁、回执 ----------

AUDIT_FIELDS = ['event_id', 'event_time', 'entity_type', 'entity_id', 'event', 'actor', 'evidence', 'note']


def audit(home: Path, device: str, events: list[dict]) -> None:
    if not events:
        return
    path = home / 'audit_events.csv'
    rows = read_csv(path)
    stamp = now()
    for event in events:
        rows.append({'event_id': stable_id('EV', stamp, len(rows), event.get('entity_id', '')), 'event_time': stamp,
                     'actor': device, **event})
    write_csv(path, AUDIT_FIELDS, rows)


def recover_settlement(home):
    # 三张CSV各自原子替换，恢复时沿用同一决策号和事件号，防止重试重复记账。
    from .schema import fields, path as table_path

    journal = home / '.local' / 'pending_settlement.json'
    if not journal.is_file():
        return
    change = json.loads(journal.read_bytes())
    new = change.get('row')
    removed = set(change['remove'])
    decisions = change['decision']
    event = change['event']
    with staging(home) as stage:
        changed = []
        for table, key, entry, columns in [
            ('decisions', 'decision_id', decisions, fields('decisions')),
            ('audit_events', 'event_id', event, AUDIT_FIELDS),
        ]:
            rel = f'{table}.csv'
            rows = read_csv(home / rel)
            if not any(r[key] == entry[key] for r in rows):
                write_csv(stage / rel, columns, [*rows, entry])
                changed.append(rel)
        previous = read_csv(table_path(home, 'settlements'))
        replaced = removed | ({new['settlement_id']} if new else set())
        old_allocs = {aid for r in previous if r['settlement_id'] in replaced
                      for aid in r.get('allocation_ids', '').split(';') if aid}
        rows = [r for r in previous if r['settlement_id'] not in replaced]
        allocs = [a for a in read_csv(table_path(home, 'settlement_allocations')) if a['allocation_id'] not in old_allocs]
        if new:
            fid = new.get('flow_id', '')
            aid = stable_id('AL', new['settlement_id'], fid)
            new['allocation_ids'] = aid
            allocs = [a for a in allocs if a['allocation_id'] != aid]
            allocs.append(dict(allocation_id=aid, flow_id=fid, serial_no=new['serial_no'], payee=new['payee'],
                               allocated_amount=new['received_amount'], deduction_amount=new.get('deduction_amount', ''),
                               currency='CNY', evidence_basis='manual_confirmed', source=new['basis'],
                               at=new.get('received_at', ''), note=new.get('note', '')))
            rows.append(new)
        for table, entries in [('settlements', rows), ('settlement_allocations', allocs)]:
            path = table_path(stage, table)
            write_csv(path, fields(table), entries)
            changed.append(path.name)
        commit_staged(home, stage, changed)
    journal.unlink()


def acquire_lock(home: Path, device: str, take: bool = False) -> None:
    """流水处只在一台设备写；另一台设备的锁未过期时拒绝，除非明确`--take-lock`。"""
    path = home / '.writer-lock.json'
    if path.is_file():
        lock = json.loads(path.read_text(encoding='utf-8'))
        until = datetime.fromisoformat(lock.get('until', '1970-01-01T00:00:00+08:00'))
        if lock.get('device') == device and until > datetime.now(BEIJING) + timedelta(hours=1):
            return
        if lock.get('device') != device and until > datetime.now(BEIJING) and not take:
            raise FlowError(f'流水处正由{lock.get("device")}写入（到{lock.get("until")}）；确认对方已停再加--take-lock')
    until = datetime.now(BEIJING) + timedelta(hours=LOCK_HOURS)
    write_json(path, {'device': device, 'since': now(), 'until': until.isoformat(timespec='seconds')})


_held = ContextVar('flow_writer', default=None)
_reading = ContextVar('flow_reader', default=None)


def generation(home):
    try:
        doc = json.loads((home / '.local/generation.json').read_bytes())
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _journal(home):
    return home / '.local/generation-journal.json'


def _pending(home):
    journal = _journal(home)
    if journal.is_file():
        data = json.loads(journal.read_bytes())
        stage = Path(data['stage'])
        files = [Path(rel) for rel in data['files']]
        if (len(stage.parts) != 1 or stage.name in ('.', '..') or stage.is_absolute()
                or any(p.is_absolute() or '..' in p.parts or not p.name for p in files)
                or not (home / '.local' / stage).is_dir()):
            raise FlowError('代次恢复记录无效，请核对临时目录和回执')
        return data
    return {}


def _manifest_digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _committed(home, pending):
    if pending.get('commit_marker'):
        return (home / pending['commit_marker']).is_file()
    manifest = generation(home)
    if 'manifest_digest' in pending:
        return _manifest_digest(manifest) == pending['manifest_digest']
    return manifest.get('generation_id') == pending['id']


def safe_child_path(root: Path, name: str, label: str = '名称') -> Path:
    """严格约束命名为单个目录分量，且解析后不逃逸约定根目录（防路径穿越与符号链接越界）。"""
    raw = str(name or '')
    if (not raw or raw != raw.strip() or '\x00' in raw or '/' in raw or '\\' in raw
            or raw in {'.', '..'} or raw.rstrip('. ') != raw):
        raise FlowError(f'非法{label}（仅允许单个普通名称，禁止路径分隔符或..）：{raw!r}')
    part = Path(raw)
    if part.is_absolute() or len(part.parts) != 1 or part.name != raw:
        raise FlowError(f'非法{label}：{raw!r}')
    if root.is_symlink():
        raise FlowError(f'禁止通过符号链接选择{label}目录')
    base = root.resolve()
    target = root / raw
    if target.is_symlink():
        raise FlowError(f'{label}禁止指向符号链接：{raw!r}')
    resolved = target.resolve()
    if resolved == base or not resolved.is_relative_to(base):
        raise FlowError(f'{label}越出允许目录：{raw!r}')
    return target


@contextlib.contextmanager
def staging(home):
    folder = Path(tempfile.mkdtemp(dir=local_cache_dir(home), prefix='generation-'))
    try:
        yield folder
    finally:
        if not _journal(home).exists():
            shutil.rmtree(folder, ignore_errors=True)


def publish_readonly(stage: Path, dest: Path) -> None:
    """只发布同卷临时副本，目标已存在时绝不替换。"""
    stage.chmod(0o444)
    if os.name == 'nt':
        # Windows只读属性由所有硬链接共享，unlink临时名会失败。rename在这里拒绝覆盖。
        try:
            os.rename(stage, dest)
        except OSError:
            if stage.exists():
                stage.chmod(0o600)
            raise
    else:
        os.link(stage, dest)


def snapshot_path(path):
    # Interrupted publication retains the old inode for every replaced file.
    snapshot = _reading.get()
    return snapshot.get(path, path) if snapshot else path


def _lock(handle, *, exclusive, blocking):
    if fcntl is not None:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(handle.fileno(), mode if blocking else mode | fcntl.LOCK_NB)
    else:
        import msvcrt
        handle.seek(0)
        mode = ((msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK) if exclusive
                else (msvcrt.LK_RLCK if blocking else msvcrt.LK_NBRLCK))
        msvcrt.locking(handle.fileno(), mode, 1)


@contextlib.contextmanager
def read_snapshot(home):
    if _held.get() == (os.getpid(), home) or _reading.get() is not None:
        yield
        return
    try:
        handle = (home / '.local/.process.lock').open('rb')
    except FileNotFoundError:
        yield
        return
    with handle:
        _lock(handle, exclusive=False, blocking=True)
        pending = _pending(home)
        overlay = {}
        if pending and not _committed(home, pending):
            backup = home / '.local' / pending['stage'] / 'previous'
            overlay = {home / rel: backup / rel for rel in pending['files']}
        token = _reading.set(overlay)
        try:
            yield
        finally:
            _reading.reset(token)


def link_copy(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def recover_generation(home):
    pending = _pending(home)
    if not pending:
        return
    stage = home / '.local' / pending['stage']
    if not _committed(home, pending):
        for rel in pending['files']:
            target = home / rel
            old = stage / 'previous' / rel
            if old.is_file():
                # Keep backups intact if recovery itself is interrupted.
                tmp = stage / 'restore'
                tmp.unlink(missing_ok=True)
                link_copy(old, tmp)
                os.replace(tmp, target)
            else:
                target.unlink(missing_ok=True)
    _journal(home).unlink(missing_ok=True)
    if pending.get('commit_marker'):
        (home / pending['commit_marker']).unlink(missing_ok=True)
    shutil.rmtree(stage, ignore_errors=True)


def commit_staged(home, stage, changed, *, manifest=None, tx_id=''):
    """原子发布多文件事务（带generation清单或纯多表事务）；中断时读者与下次写者均回退至上一完整快照。"""
    changed = list(dict.fromkeys(changed))
    for rel in changed:
        if (home / rel).exists():
            link_copy(home / rel, stage / 'previous' / rel)
    if manifest is not None:
        entry = dict(id=manifest['generation_id'], stage=stage.name, files=changed,
                     manifest_digest=_manifest_digest(manifest))
        marker = None
    else:
        marker = f'.local/{stage.name}.committed'
        entry = dict(id=tx_id or f'tx-{uuid.uuid4().hex[:12]}', stage=stage.name, files=changed,
                     commit_marker=marker)
    write_json(_journal(home), entry)
    try:
        for rel in changed:
            target = home / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(stage / rel, target)
        if manifest is not None:
            write_json(home / '.local/generation.json', manifest)
        else:
            write_text(home / marker, entry['id'] + '\n')
    except BaseException:
        recover_generation(home)
        raise
    _journal(home).unlink(missing_ok=True)
    if marker:
        (home / marker).unlink(missing_ok=True)


def publish_generation(home, stage, manifest, changed):
    commit_staged(home, stage, changed, manifest=manifest)


@contextlib.contextmanager
def write_lock(home: Path, device: str, take: bool = False):
    if _held.get() == (os.getpid(), home):
        yield
        return
    home.mkdir(parents=True, exist_ok=True)
    lock_file = local_cache_dir(home) / '.process.lock'
    with lock_file.open('a+b') as handle:
        try:
            _lock(handle, exclusive=True, blocking=False)
        except OSError as exc:
            raise FlowError(f'本机另有进程正在写入流水处（{lock_file}）；稍后重试') from exc
        acquire_lock(home, device, take)
        recover_generation(home)
        recover_settlement(home)
        token = _held.set((os.getpid(), home))
        try:
            yield
        finally:
            _held.reset(token)


def receipt(home: Path, command: str, data: dict) -> Path:
    folder = home / '回执'
    folder.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps({'command': command, 'at': now(), **data}, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    tmp = folder / f'.tmp-{uuid.uuid4().hex}.part'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(payload)
            fh.flush()
        while True:
            dt = datetime.now(BEIJING)
            stamp = dt.strftime('%Y%m%d_%H%M%S') + f'_{dt.microsecond // 1000:03}'
            path = folder / f'{stamp}_{uuid.uuid4().hex[:6]}_{command}.json'
            try:
                os.link(tmp, path)
                return path
            except FileExistsError:
                continue
            except OSError:
                if not path.exists():
                    os.replace(tmp, path)
                    return path
                continue
    finally:
        tmp.unlink(missing_ok=True)
