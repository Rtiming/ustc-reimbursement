"""本机派生检索库。CSV、案件和凭证只读，查询只打开已发布的快照。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

from . import ledgers, schema, store

# 每类实体单独列出可搜索的业务字段，避免把备注、私聊、付款账号等整行复制进索引。
# 表名、主键、日期、金额、标题、副标题、状态、分类、业务编号
SPECS = {
    "flow": (
        "flow_records",
        "flow_id",
        "occurred_at",
        "amount",
        "merchant_norm counterparty",
        "description",
        "status",
        "spend_category classification",
        "source_id txn_ref merchant_order_ref platform_order_ref bank_ref",
    ),
    "order": (
        "orders",
        "order_id",
        "ordered_at",
        "payable_amount",
        "merchant_norm platform",
        "platform",
        "status",
        "spend_category",
        "platform_order_ref parent_order_ref payment_ref source_id",
    ),
    "order_item": (
        "order_items",
        "item_id",
        "",
        "net_amount",
        "title",
        "",
        "status",
        "spend_category",
        "order_id sku_ref expense_ref",
    ),
    "school_inflow": ("school_inflows", "inflow_id", "occurred_at", "amount", "memo_category",
                      "dedup_remark", "match_state", "classification", "flow_id matched_serials voucher_key"),
    "settlement_allocation": ("settlement_allocations", "allocation_id", "at", "allocated_amount",
                              "payee", "note", "evidence_basis", "", "serial_no flow_id"),
    "payment": (
        "payments",
        "payment_id",
        "date",
        "amount",
        "payee",
        "method",
        "status",
        "",
        "transaction_ref",
    ),
    "invoice": (
        "invoices",
        "invoice_id",
        "date",
        "amount",
        "seller item",
        "item",
        "current_status",
        "category",
        "invoice_no current_claim_id previous_claim_id",
    ),
    "claim": (
        "claims",
        "claim_id",
        "application_date",
        "amount",
        "summary",
        "",
        "status",
        "",
        "form_no",
    ),
    "school_claim": (
        "school_claims",
        "serial_no",
        "req_date",
        "total_amount",
        "abstract",
        "bill_type",
        "status_name",
        "bill_type",
        "case_ids",
    ),
    "ai_expense": (
        "ai_expenses",
        "expense_id",
        "pay_date",
        "paid estimate",
        "service vendor",
        "vendor",
        "progress",
        "category",
        "txn_ref order_ref invoice_ids payment_ids",
    ),
    "draft_expense": (
        "draft_expenses",
        "expense_id",
        "date",
        "amount",
        "description",
        "",
        "status",
        "",
        "payment_id draft_claim_id",
    ),
    "case": (
        "cases",
        "case_id",
        "",
        "amount",
        "title",
        "",
        "workflow_status",
        "",
        "serial cancelled_serials",
    ),
}
EXT = {".pdf", ".png", ".jpg", ".jpeg", ".ofd", ".csv", ".xlsx", ".zip", ".eml"}
PRIVATE = re.compile(
    r"私聊|聊天记录|聊天正文|密码|口令|解压码|提取码|password|passcode|chat[_ -]?(?:export|history|log)",
    re.I,
)
SKIP = {".git", ".local", "__pycache__", ".stversions"}
INVOICE = re.compile(r"(?<!\d)\d{20}(?!\d)")
SERIAL = re.compile(r"(?<!\d)\d{9}(?!\d)")
DATE = re.compile(r"(?<!\d)(20\d{2})[-_.年/]?(0[1-9]|1[0-2])[-_.月/]?([0-2]\d|3[01])(?!\d)")
PATH_FIELDS = (
    "source",
    "file",
    "path",
    "source_file",
    "original_path",
    "order_evidence",
    "invoice_source",
    "evidence",
    "evidence_source",
    "claim_pdf",
    "fx_evidence",
    "unqualified_materials",
    "materials",
)
DDL = """
CREATE TABLE entities(entity_type TEXT,entity_id TEXT,home TEXT,event_date TEXT,amount_cents INTEGER,
 title TEXT,subtitle TEXT,status TEXT,category TEXT,ref_keys TEXT,source_path TEXT,extra_json TEXT,
 UNIQUE(entity_type,entity_id,home));
CREATE TABLE entity_refs(ref_norm TEXT,ref_kind TEXT,entity_type TEXT,entity_id TEXT,node INTEGER);
CREATE UNIQUE INDEX idx_refs_norm ON entity_refs(ref_norm,ref_kind,node);
CREATE TABLE evidence_files(file_id TEXT PRIMARY KEY,rel_path TEXT,abs_path TEXT,root_scope TEXT,
 ext TEXT,size_bytes INTEGER,mtime_ns INTEGER,sha256 TEXT,extracted_invoices TEXT,extracted_serials TEXT,
 extracted_dates TEXT,referenced_in_ledger INTEGER);
CREATE INDEX idx_sha ON evidence_files(sha256);
CREATE TABLE graph_edges(src INTEGER,dst INTEGER,src_type TEXT,src_id TEXT,dst_type TEXT,dst_id TEXT,
 edge_kind TEXT,note TEXT,PRIMARY KEY(src,dst,edge_kind));
CREATE INDEX idx_dst ON graph_edges(dst,src);
CREATE TABLE broken_references(home TEXT,entity_type TEXT,entity_id TEXT,field TEXT,path TEXT,
 UNIQUE(home,entity_type,entity_id,field,path));
"""


def _values(value):
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if v]
    return [v.strip() for v in re.split(r"[;；,，|\n]", str(value or "")) if v.strip()]


def _first(row, keys):
    return next((str(row[k]) for k in keys.split() if row.get(k) not in (None, "")), "")


def _clean(value):
    return "" if PRIVATE.search(value) else store.mask_digits(value)


def _norm(value):
    return store.norm_ref(value).casefold()


def _date(value):
    parsed = store.parse_time(value)
    return parsed.date().isoformat() if parsed else ""


def _setup(db):
    db.executescript(DDL)
    for tokenizer in ("trigram", "unicode61"):
        try:
            db.execute(
                "CREATE VIRTUAL TABLE unified_fts USING fts5(entity_type,entity_id,title,subtitle,"
                f"ref_keys,category,tokenize='{tokenizer}')"
            )
            return tokenizer
        except sqlite3.OperationalError as exc:
            if tokenizer != "trigram" or "tokenizer" not in str(exc):
                raise


class _Builder:
    def __init__(self, db, flow, profile):
        self.db, self.flow, self.profile = db, flow, profile
        self.nodes = {}
        self.identity = {}
        self.matches = {}
        self.paths = []
        self.by_source = {}
        self.invoice_numbers = {}
        self.homes = dict(ledgers.ledger_homes(profile))

    def entity(
        self,
        kind,
        eid,
        scope,
        path,
        date,
        amount,
        title,
        subtitle,
        status,
        category,
        refs,
    ):
        refs = {
            (k, _norm(v)) for k, v in refs if v and not PRIVATE.search(v) and _norm(v) not in ("", "/", "-")
        }
        keys = " ".join(sorted({v for _, v in refs}))
        text = [_clean(v) for v in (title, subtitle, status, category)]
        values = (kind, eid, scope, date, amount, *text, keys, str(path), "{}")
        node = self.db.execute("INSERT INTO entities VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", values).lastrowid
        self.nodes[scope, kind, eid] = node
        self.identity[node] = (kind, eid)
        self.db.executemany(
            "INSERT INTO entity_refs VALUES(?,?,?,?,?)",
            ((v, k, kind, eid, node) for k, v in refs),
        )
        self.db.execute(
            "INSERT INTO unified_fts(rowid,entity_type,entity_id,title,subtitle,ref_keys,category) VALUES(?,?,?,?,?,?,?)",
            (node, kind, eid, text[0], text[1], keys, text[3]),
        )
        return node

    def add_row(self, kind, scope, path, row):
        _, pk, date, amount, title, subtitle, status, cat, ref_fields = SPECS[kind]
        eid = store.norm_ref(row.get(pk) or (row.get("invoice_no") if kind == "invoice" else ""))
        if not eid or PRIVATE.search(eid):
            return
        refs = [(k, v) for k in (pk + " " + ref_fields).split() for v in _values(row.get(k))]
        if kind == "ai_expense":
            refs.extend(("serial_no", v) for v in row["_claims"] if SERIAL.fullmatch(v))
            refs.extend(("invoice_no", v) for v in INVOICE.findall(row.get("invoice_ref") or ""))
        amt = store.money(_first(row, amount))
        node = self.entity(
            kind,
            eid,
            scope,
            path,
            _date(_first(row, date)),
            None if amt is None else int(amt * 100),
            _first(row, title),
            _first(row, subtitle),
            _first(row, status),
            _first(row, cat),
            refs,
        )
        if kind == "invoice" and row.get("invoice_no"):
            self.invoice_numbers[scope, _norm(row.get("invoice_no"))] = node
        if kind in ("flow", "order"):
            self.by_source.setdefault(row.get("source_id"), []).append(node)
        for k, v in refs:
            if k in (
                "invoice_no",
                "serial_no",
                "serial",
                "form_no",
                "cancelled_serials",
            ):
                self.matches.setdefault(_norm(v), set()).add(node)
        self.remember_paths(scope, path.parent, kind, eid, row, [node])

    def edge(self, a, b, kind):
        if a and b and a != b:
            self.db.execute(
                "INSERT OR IGNORE INTO graph_edges VALUES(?,?,?,?,?,?,?,?)",
                (a, b, *self.identity[a], *self.identity[b], kind, ""),
            )

    def remember_paths(self, scope, base, kind, eid, row, nodes):
        for field in PATH_FIELDS:
            # 文件名允许含逗号；路径列表沿用费用台账的分号和换行约定。
            for part in re.split(r"[;；\n]+", row.get(field) or ""):
                val = part.strip()
                if (
                    PRIVATE.search(val)
                    or "\x00" in val
                    or "://" in val
                    or not Path(val).suffix
                    or len(val) > 2048
                ):
                    continue
                self.paths.append((scope, base, kind, eid, field, val, nodes))
        for number in INVOICE.findall(row.get("invoice_no") or ""):
            self.matches.setdefault(number, set()).update(nodes)
        sha = row.get("sha256", "").lower()
        if re.fullmatch("[0-9a-f]{64}", sha):
            self.matches.setdefault(sha, set()).update(nodes)

    def collect(self, config, state=None):
        tables = ('flow_records', 'flow_sources', 'flow_links', 'orders', 'order_items', 'order_links',
                  'school_claims', 'settlements', 'school_inflows', 'settlement_allocations')
        if state is None:
            flow_data = {t: store.read_csv(schema.path(self.flow, t)) for t in tables}
            data = {name: ledgers.read_ledger_home(name, path, config) for name, path in self.homes.items()}
        else:
            keys = dict(flow_records='flows', flow_sources='sources', flow_links='links', school_claims='school_rows')
            flow_data = {t: state[keys.get(t, t)] for t in tables}
            data = {name: {t: [r for r in state['view'][t] if r['_home'] == name] for t in ledgers.LAB_TABLES}
                    for name in self.homes}
        # 同一学校单据可由多个账号重复观测，展示最新状态。
        school = {}
        for row in sorted(flow_data["school_claims"], key=lambda r: r.get("observed_at", "")):
            school[row["serial_no"]] = row
        flow_data["school_claims"] = list(school.values())
        for kind, spec in SPECS.items():
            table = spec[0]
            if table in flow_data:
                for row in flow_data[table]:
                    self.add_row(kind, "flow", schema.path(self.flow, table), row)
            elif kind == "case":
                bases = {
                    "case": self.profile["reimbursement_root"],
                    **{k: p.parent for k, p in self.homes.items()},
                }
                visited = set()
                for scope, base in bases.items():
                    if base.resolve() in visited:
                        continue
                    visited.add(base.resolve())
                    rows = {
                        r["case_id"]: r
                        for r in (state['view']['cases'] if state is not None and scope == 'case'
                                  else ledgers.read_cases({**self.profile, "reimbursement_root": base}))
                    }
                    for folder in sorted((base / "cases").glob("*")):
                        if (
                            folder.is_dir()
                            and not folder.is_symlink()
                            and not folder.name.startswith(".")
                            and not PRIVATE.search(folder.name)
                        ):
                            self.add_row(
                                kind,
                                scope,
                                folder,
                                rows.get(folder.name, {"case_id": folder.name}),
                            )
            else:
                for scope, tables in data.items():
                    for row in tables[table]:
                        self.add_row(kind, scope, self.homes[scope] / (table + ".csv"), row)

        def get(scope, kind, eid):
            return self.nodes.get((scope, kind, store.norm_ref(eid)))

        for r in flow_data["flow_sources"]:
            self.remember_paths(
                "flow",
                self.flow,
                "flow_source",
                r["source_id"],
                r,
                self.by_source.get(r["source_id"], []),
            )
        for r in flow_data["flow_links"]:
            self.edge(
                get("flow", "flow", r["flow_id"]),
                get(r["target_home"], r["target_kind"], r["target_id"]),
                "flow_link",
            )
        for r in flow_data["order_links"]:
            for key, kind in [("order_id", "order"), ("item_id", "order_item")]:
                self.edge(
                    get("flow", "flow", r["flow_id"]),
                    get("flow", kind, r.get(key)),
                    "order_link",
                )
        for r in flow_data["order_items"]:
            self.edge(
                get("flow", "order", r["order_id"]),
                get("flow", "order_item", r["item_id"]),
                "order_item",
            )
        for r in flow_data["school_claims"]:
            for case in _values(r.get("case_ids")):
                self.edge(
                    get("flow", "school_claim", r["serial_no"]),
                    get("case", "case", case),
                    "case",
                )
        for kind in ("school_inflow", "settlement_allocation"):
            table, key = SPECS[kind][:2]
            for row in flow_data[table]:
                node = get("flow", kind, row[key])
                self.edge(node, get("flow", "flow", row.get("flow_id")), kind)
                for serial in _values(row.get("serial_no") or row.get("matched_serials")):
                    self.edge(node, get("flow", "school_claim", serial), kind)
        for r in flow_data["settlements"]:
            self.edge(
                get("flow", "school_claim", r.get("serial_no")),
                get("flow", "flow", r.get("flow_id")),
                "settlement",
            )
        for serial, nodes in self.matches.items():
            if not SERIAL.fullmatch(serial):
                continue
            school = get("flow", "school_claim", serial)
            for node in nodes:
                self.edge(node, school, "serial")
                if self.identity[node][0] == "claim":
                    for case in nodes:
                        if self.identity[case][0] == "case":
                            self.edge(node, case, "form_no")
        for scope, t in data.items():

            def invoice(no):
                return self.invoice_numbers.get((scope, _norm(no)))

            for table, kind, key in [
                ("invoice_payments", "payment", "payment_id"),
                ("claim_items", "claim", "claim_id"),
            ]:
                for r in t[table]:
                    nodes = [get(scope, kind, r.get(key)), invoice(r.get("invoice_no"))]
                    self.edge(*nodes, table)
                    self.remember_paths(
                        scope,
                        self.homes[scope],
                        kind,
                        r.get(key, ""),
                        r,
                        [n for n in nodes if n],
                    )
            for r in t["invoices"]:
                for field in ("current_claim_id", "previous_claim_id"):
                    self.edge(
                        invoice(r.get("invoice_no")),
                        get(scope, "claim", r.get(field)),
                        field,
                    )
            for r in t["draft_expenses"]:
                self.edge(
                    get(scope, "draft_expense", r["expense_id"]),
                    get(scope, "payment", r.get("payment_id")),
                    "payment",
                )
            for r in t["ai_expenses"]:
                project = r.get("id_ledger_project") or r.get("project") or scope
                dest = next((h for h in self.homes if h.casefold() == project.casefold()), scope)
                for field, kind in [
                    ("payment_ids", "payment"),
                    ("invoice_ids", "invoice"),
                ]:
                    for val in _values(r.get(field)):
                        target = get(dest, kind, val)
                        self.edge(get(scope, "ai_expense", r["expense_id"]), target, field)
            base = self.homes[scope]
            linked = {}
            for r in store.read_csv(base / "attachment_links.csv"):
                node = get(scope, r.get("entity_type"), r.get("entity_id"))
                if node:
                    linked.setdefault(r.get("attachment_id"), set()).add(node)
            for r in store.read_csv(base / "attachments.csv"):
                nodes = linked.get(r.get("attachment_id"), set()) | {
                    invoice(r.get("invoice_no")),
                    get(scope, "claim", r.get("claim_id")),
                }
                self.remember_paths(
                    scope,
                    base,
                    "attachment",
                    r.get("attachment_id", ""),
                    r,
                    nodes - {None},
                )
            for table in (
                "ai_recharges",
                "ai_merchant_lists",
                "funds",
                "people",
                "audit_events",
            ):
                for r in t[table] if table in t else store.read_csv(base / (table + ".csv")):
                    eid = _first(r, "seq list_id fund_id person_id event_id")
                    nodes = [invoice(r.get("invoice_no"))] if r.get("invoice_no") else []
                    self.remember_paths(scope, base, table, eid, r, [n for n in nodes if n])

    def roots(self):
        yield "flow", self.flow / "原件"
        yield "flow", self.flow / "收件"
        configured = {
            "lab": self.profile["lab_home"],
            "activity": self.profile["activity_home"],
            **self.homes,
        }
        for scope, base in configured.items():
            if scope == "activity":
                names = ("材料",)
            elif scope == "lab":
                names = ("00_inbox", "cases")
            else:
                names = ("00_inbox", "cases", "材料")
            for name in names:
                yield scope, base.parent / name

    def match_paths(self, files):
        by_name = {}
        for path in files:
            by_name.setdefault(Path(path).name, []).append(path)
        for scope, base, kind, eid, field, val, nodes in self.paths:
            portable = val.replace(chr(92), "/")
            prefixed = re.match(r"^projects?:", portable, re.I)
            ref = Path(portable[prefixed.end() :] if prefixed else portable)
            resolved = store.resolve_ref(self.profile, str(ref))
            candidates = [resolved] if prefixed else [base / ref, base.parent / ref, resolved]
            if field == "source_file" and len(ref.parts) == 1:
                named = [p for p in by_name.get(ref.name, []) if files[p]["scope"] == scope]
                if len(named) == 1:
                    candidates.append(Path(named[0]))
            found = False
            for candidate in dict.fromkeys(candidates):
                key = os.path.abspath(candidate)
                if key in files:
                    self.matches.setdefault(key, set()).update(nodes)
                    found = True
                elif len(os.fsencode(candidate.name)) <= 255 and candidate.is_file():
                    found = True
            if not found:
                self.db.execute(
                    "INSERT OR IGNORE INTO broken_references VALUES(?,?,?,?,?)",
                    (scope, kind, eid, field, val),
                )

    def evidence(self, cache):
        files, hits = {}, 0
        new = {}
        for scope, root in self.roots():
            if not root.is_dir() or root.is_symlink():
                continue
            for folder, dirs, names in os.walk(root, onerror=_raise):
                dirs[:] = [d for d in dirs if d not in SKIP and not PRIVATE.search(d)]
                for name in names:
                    path = Path(folder) / name
                    key = str(path.absolute())
                    if (
                        path.suffix.lower() not in EXT
                        or PRIVATE.search(name)
                        or key in files
                        or path.is_symlink()
                        or not path.is_file()
                    ):
                        continue
                    st = path.stat()
                    stamp = [st.st_mtime_ns, st.st_size]
                    info = cache.get(key)
                    rel = str(path.relative_to(root))
                    if (
                        isinstance(info, dict)
                        and info.get("stamp") == stamp
                        and re.fullmatch("[a-f0-9]{64}", str(info.get("sha", "")))
                        and all(isinstance(info.get(k), list) for k in ("inv", "serial", "dates"))
                    ):
                        hits += 1
                    else:
                        digest = store.sha256_file(path)
                        after = path.stat()
                        if stamp != [after.st_mtime_ns, after.st_size]:
                            raise store.FlowError("扫描期间凭证发生变更，请重新构建")
                        info = dict(
                            stamp=stamp,
                            sha=digest,
                            inv=sorted(set(INVOICE.findall(rel))),
                            serial=sorted(set(SERIAL.findall(rel))),
                            dates=sorted({v for m in DATE.findall(rel) if (v := _date("-".join(m)))}),
                        )
                    new[key] = info
                    files[key] = dict(scope=scope, rel=rel, root=root.name)
        self.match_paths(files)
        for key, f in files.items():
            info = new[key]
            sha = info["sha"]
            refs = [
                ("sha256", sha),
                *(("invoice_no", v) for v in info["inv"]),
                *(("serial_no", v) for v in info["serial"]),
            ]
            case_node = None
            if f["root"] == "cases":
                case_node = self.nodes.get((f["scope"], "case", Path(f["rel"]).parts[0]))
            targets = [self.matches[v] for v in (key, *(v for _, v in refs)) if v in self.matches]
            eid = "FILE-" + hashlib.sha256(os.fsencode(key)).hexdigest()[:24]
            stamp = info["stamp"]
            path = Path(key)
            node = self.entity(
                "evidence_file",
                eid,
                f["scope"],
                path,
                next(iter(info["dates"]), ""),
                None,
                path.name,
                f["rel"],
                "",
                path.suffix.lower(),
                refs,
            )
            self.db.execute(
                "INSERT INTO evidence_files VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    eid,
                    f["rel"],
                    key,
                    f["scope"] + "/" + f["root"],
                    path.suffix.lower(),
                    stamp[1],
                    stamp[0],
                    sha,
                    *(json.dumps(info[k]) for k in ("inv", "serial", "dates")),
                    int(bool(targets)),
                ),
            )
            self.edge(case_node, node, "case_directory")
            for target in set().union(*targets):
                self.edge(target, node, "evidence")
        return new, hits


def _raise(error):
    raise error


def build_index(
    home: Path,
    profile: dict,
    config: dict,
    *,
    scan_evidence: bool = True,
    incremental: bool = True,
    state=None,
) -> dict:
    """home持有派生库；profile.flow_home指定流水正本，可独立选择临时输出位置。"""
    with store.write_lock(home, profile.get('device') or 'indexer'):
        return _build_locked(home, profile, config, scan_evidence, incremental, state)


def _build_locked(home, profile, config, scan_evidence, incremental, state):
    manifest = store.generation(home)
    start = time.perf_counter()
    directory = store.local_cache_dir(home)
    cache_path = directory / "evidence_stat_cache.json"
    old = {}
    if incremental and scan_evidence and cache_path.is_file():
        try:
            old = json.loads(cache_path.read_bytes())
        except ValueError:
            pass
    tmp = directory / ("search_index." + os.urandom(12).hex() + ".tmp")
    tmp.touch(mode=0o600, exist_ok=False)
    try:
        db = sqlite3.connect(tmp)
        try:
            tokenizer = _setup(db)
            builder = _Builder(db, Path(profile.get("flow_home") or home), profile)
            builder.collect(config, state)
            if scan_evidence:
                new, hits = builder.evidence(old if isinstance(old, dict) else {})
            else:
                hits = 0
                builder.match_paths({})
            counts = dict(db.execute("SELECT entity_type,count(*) FROM entities GROUP BY entity_type"))
            stats = dict(
                entity_counts={k: counts.get(k, 0) for k in (*SPECS, "evidence_file")},
                entity_count=sum(counts.values()),
                evidence_files=counts.get("evidence_file", 0),
                edge_count=db.execute("SELECT count(*) FROM graph_edges").fetchone()[0],
                duplicate_sha_groups=db.execute(
                    "SELECT count(*) FROM (SELECT sha256 FROM evidence_files "
                    "GROUP BY sha256 HAVING count(*)>1)"
                ).fetchone()[0],
                orphan_files=db.execute(
                    "SELECT count(*) FROM evidence_files WHERE referenced_in_ledger=0"
                ).fetchone()[0],
                cache_hits=hits,
                tokenizer=tokenizer,
            )
            stats.update(broken_references=db.execute("SELECT count(*) FROM broken_references").fetchone()[0],
                         generation_id=manifest.get('generation_id', ''), as_of=manifest.get('as_of', store.now()[:10]),
                         built_at=store.now())
            db.execute('CREATE TABLE index_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.executemany('INSERT INTO index_meta VALUES (?,?)',
                           [(key, str(value)) for key, value in stats.items() if key != 'entity_counts'])
            db.commit()
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise store.FlowError("完整性检查未通过")
        finally:
            db.close()
        if manifest.get('input_digest'):
            from .api import _digest, _inputs
            inputs = _inputs(dict(home=home, profile=profile), manifest['as_of'])
            if _digest(inputs) != manifest['input_digest']:
                raise store.FlowError('正本已改变，请先刷新主代次')
        if scan_evidence:
            store.write_json(cache_path, new)
        if manifest:
            manifest['outputs']['search_index_db'] = dict(path='.local/search_index.db',
                generation_id=stats['generation_id'], sha256=store.sha256_file(tmp))
            with store.staging(home) as stage:
                (stage / '.local').mkdir()
                os.replace(tmp, stage / '.local/search_index.db')
                changed = ['.local/search_index.db']
                dashboard = manifest['outputs'].get('个人财务与报销看板.html')
                if dashboard and (home / dashboard['path']).is_file():
                    from . import analytics
                    rel = dashboard['path']
                    if rel != '报告/个人财务与报销看板.html' or store.sha256_file(home / rel) != dashboard['sha256']:
                        raise store.FlowError('看板与代次不一致，请先刷新')
                    analytics.update_index_section(home / rel, stage / rel,
                                                   analytics._index_status(stage, manifest['generation_id']))
                    dashboard['sha256'] = store.sha256_file(stage / rel)
                    changed.append(rel)
                store.publish_generation(home, stage, manifest, changed)
        else:
            os.replace(tmp, directory / 'search_index.db')
    finally:
        tmp.unlink(missing_ok=True)
    return {**stats, "elapsed_ms": round((time.perf_counter() - start) * 1000, 3)}


def _open(home):
    path = store.snapshot_path(home / ".local" / "search_index.db")
    if not path.is_file():
        raise store.FlowError("检索库尚未构建")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def _bound(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name}须在{low}至{high}之间")


def omni_search(
    home: Path,
    query: str = "",
    *,
    entity_types: tuple[str, ...] = (),
    date_from: str = "",
    date_to: str = "",
    min_amount: Decimal | None = None,
    max_amount: Decimal | None = None,
    limit: int = 50,
) -> dict:
    _bound(limit, 1, 10000, "limit")
    if any(k not in (*SPECS, "evidence_file") for k in entity_types):
        raise ValueError("无效实体类型")
    parts, args = [], []
    if entity_types:
        parts.append("entity_type IN (" + ",".join("?" for _ in entity_types) + ")")
        args.extend(entity_types)
    for value, op in ((date_from, ">="), (date_to, "<=")):
        if value:
            if _date(value) != value:
                raise ValueError("日期应为YYYY-MM-DD")
            parts.append("event_date " + op + " ? AND event_date != ''")
            args.append(value)
    for value, op in ((min_amount, ">="), (max_amount, "<=")):
        if value is not None:
            d = store.money(value)
            if d is None:
                raise ValueError("金额无效")
            parts.append("amount_cents " + op + " CAST(? AS NUMERIC)")
            args.append(str(d * 100))
    if (
        date_from
        and date_to
        and date_from > date_to
        or (
            min_amount is not None
            and max_amount is not None
            and store.money(min_amount) > store.money(max_amount)
        )
    ):
        raise ValueError("起止范围倒置")
    if not isinstance(query, str) or "\x00" in query or len(query) > 4096:
        raise ValueError("检索词无效")
    q = query.strip()
    db = _open(home)
    try:
        if q:
            trigram = (
                "trigram"
                in db.execute("SELECT sql FROM sqlite_master WHERE name='unified_fts'").fetchone()[0]
            )
            if trigram and len(q) >= 3:
                parts.append("rowid IN (SELECT rowid FROM unified_fts WHERE unified_fts MATCH ?)")
                args.append('"' + q.replace('"', '""') + '"')
            else:
                like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                fields = (
                    "entity_type",
                    "entity_id",
                    "title",
                    "subtitle",
                    "ref_keys",
                    "category",
                )
                parts.append("(" + " OR ".join(f"{k} LIKE ? ESCAPE '\\'" for k in fields) + ")")
                args.extend([like] * len(fields))
        where = " WHERE " + " AND ".join(parts) if parts else ""
        rows = db.execute(
            "SELECT * FROM entities" + where + " ORDER BY event_date DESC,entity_type,entity_id,home LIMIT ?",
            (*args, limit),
        )
        return {"results": [dict(row) for row in rows]}
    finally:
        db.close()


def _chunks(values):
    values = sorted(values)
    for start in range(0, len(values), 400):
        chunk = values[start : start + 400]
        yield ",".join("?" for _ in chunk), chunk


def find_by_ref(home: Path, ref_key: str, *, max_depth: int = 2) -> dict:
    _bound(max_depth, 0, 20, "max_depth")
    if not isinstance(ref_key, str) or not (key := _norm(ref_key)) or len(key) > 4096 or "\x00" in key:
        raise ValueError("编号无效")
    db = _open(home)
    try:
        anchors = {r[0] for r in db.execute("SELECT node FROM entity_refs WHERE ref_norm=?", (key,))}
        if re.fullmatch("[0-9a-f]{8,16}", key):
            anchors.update(
                r[0]
                for r in db.execute(
                    "SELECT node FROM entity_refs WHERE ref_kind='sha256' AND ref_norm>=? AND ref_norm<?",
                    (key, key + "g"),
                )
            )
        seen, frontier = set(anchors), anchors

        def adjacent(nodes):
            for qs, ids in _chunks(nodes):
                yield from db.execute(
                    f"SELECT * FROM graph_edges WHERE src IN ({qs}) OR dst IN ({qs})",
                    ids + ids,
                )

        for _ in range(max_depth):
            frontier = {n for edge in adjacent(frontier) for n in (edge["src"], edge["dst"])} - seen
            if not frontier:
                break
            seen.update(frontier)
        edges = {
            (e["src"], e["dst"], e["edge_kind"]): dict(e)
            for e in adjacent(seen)
            if e["src"] in seen and e["dst"] in seen
        }
        nodes, files = [], []
        for qs, ids in _chunks(seen):
            nodes.extend(
                dict(r)
                for r in db.execute(f"SELECT rowid AS node,* FROM entities WHERE rowid IN ({qs})", ids)
            )
            files.extend(
                dict(r)
                for r in db.execute(
                    "SELECT f.* FROM evidence_files f JOIN entities e ON "
                    f"e.entity_type='evidence_file' AND e.entity_id=f.file_id WHERE e.rowid IN ({qs})",
                    ids,
                )
            )
        return dict(
            anchors=[r for r in nodes if r["node"] in anchors],
            nodes=nodes,
            edges=list(edges.values()),
            evidence_files=files,
        )
    finally:
        db.close()


def audit_evidence_gaps(home: Path, *, limit: int = 100) -> dict:
    _bound(limit, 1, 10000, "limit")
    db = _open(home)
    try:
        groups = [
            dict(r)
            for r in db.execute(
                "SELECT sha256,count(*) AS file_count,(count(*)-1)*max(size_bytes) "
                "AS reclaimable_bytes FROM evidence_files GROUP BY sha256 HAVING count(*)>1 "
                "ORDER BY reclaimable_bytes DESC,sha256 LIMIT ?",
                (limit,),
            )
        ]
        for group in groups:
            group["files"] = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM evidence_files WHERE sha256=? ORDER BY abs_path",
                    (group["sha256"],),
                )
            ]
        orphan = db.execute(
            "SELECT * FROM evidence_files WHERE referenced_in_ledger=0 AND "
            "(extracted_invoices!='[]' OR root_scope LIKE '%/材料' OR rel_path LIKE '%材料/%') "
            "ORDER BY abs_path LIMIT ?",
            (limit,),
        )
        broken = db.execute(
            "SELECT * FROM broken_references ORDER BY home,entity_type,entity_id,field,path LIMIT ?",
            (limit,),
        )
        return dict(
            duplicate_files=groups,
            orphan_invoices=[dict(r) for r in orphan],
            broken_references=[dict(r) for r in broken],
        )
    finally:
        db.close()
