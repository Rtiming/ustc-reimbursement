"""银行附言中的学校凭证观测。匹配状态只来自现有结算证据。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from .store import stable_id

VOUCHER = re.compile(
    r"(?<![\dA-Z])(?:(20\d{2})\s*)?(0?[1-9]|1[0-2])\s*([DX])\s*(\d{3,6})(?!\d)", re.I
)
SCHOOL_NAMES = ("中国科学技术大学", "中国科大")
INCOME_CLASSES = {"报销到账", "劳务稿酬", "奖助学金"}


def dedup_remark(raw):
    clean = raw.strip()
    half = len(clean) // 2
    if half >= 4 and clean[:half].strip() == clean[half:].strip():
        return clean[:half].strip()
    # CCB can truncate the second copy mid-abstract. Collapse only when
    # the entire shorter fragment repeats the longer one's prefix.
    anchors = list(
        re.finditer(r"(?<!\d)\d{5,8}[#：:,，]\s*\d{1,2}[DX]\s*\d{3,6}", clean, re.I)
    )
    if len(anchors) == 2 and anchors[0].group() == anchors[1].group():
        first = clean[anchors[0].start() : anchors[1].start()].strip()
        second = clean[anchors[1].start() :].strip()
        if first.startswith(second) or second.startswith(first):
            return clean[: anchors[0].start()] + max((first, second), key=len)
    return clean


def voucher_keys(flow):
    text = " ".join(dedup_remark(flow.get(k) or "") for k in ("note", "description"))
    occurred = re.match(r"(\d{4})-(\d{2})", flow.get("occurred_at", ""))
    keys = set()
    for year, month, series, number in VOUCHER.findall(text):
        if not year and not occurred:
            continue
        y = int(year) if year else int(occurred[1]) - (int(month) > int(occurred[2]))
        keys.add((y, int(month), series.upper(), int(number)))
    return keys


def voucher_key_of_flow(flow):
    keys = voucher_keys(flow)
    return next(iter(keys)) if len(keys) == 1 else None


def voucher_key_of_claim(voucher_no):
    m = VOUCHER.search(voucher_no or "")
    if m and m[1]:
        return int(m[1]), int(m[2]), m[3].upper(), int(m[4])
    return None


def analyze_school_inflows(
    flows, school_claims, settlements, allocations=None, *, school_names=SCHOOL_NAMES
):
    serials = defaultdict(set)
    for row in allocations if allocations is not None else settlements:
        if row.get("serial_no") and row.get("school_status") != "已撤销" and row.get("evidence_level") != "pending":
            for fid in (row.get("flow_id") or "").split(";"):
                if fid:
                    serials[fid].add(row["serial_no"])
    rows = []
    for f in sorted(flows, key=lambda r: r["flow_id"]):
        fid, cls = f["flow_id"], f.get("classification", "")
        if f.get("direction") != "收入" or f.get("dup_of"):
            continue
        if not (
            any(n and n in f.get("counterparty", "") for n in school_names)
            or fid in serials
            or (cls in INCOME_CLASSES and f.get("counterparty") in ("学校", "", None))
        ):
            continue
        raw = f.get("note") or f.get("description") or ""
        clean = dedup_remark(raw)
        keys = voucher_keys(f)
        key = next(iter(keys)) if len(keys) == 1 else None
        matched = sorted(serials.get(fid, ()))
        if matched:
            state = "matched_claim"
        elif cls in ("劳务稿酬", "奖助学金"):
            state = "non_reimbursement_income"
        elif cls == "报销到账" and len(keys) <= 1:
            state = "unmatched_reimbursement_inflow"
        else:
            state = "ambiguous"
        applicant = re.search(
            r"(?:^|[#：:,，；;])\s*申请人\s*[:：]\s*([\u3400-\u9fff·]{2,12})(?=$|[#：:,，；;])",
            clean,
        )
        abstract = re.search(
            r"(?:摘要\s*[:：]|[,，]\d+[#：:,，])\s*([^#：:,，；;]+)", clean
        )
        row = {
            k: f.get(k, "")
            for k in (
                "flow_id",
                "source_id",
                "locator",
                "occurred_at",
                "amount",
                "currency",
                "account_id",
                "classification",
            )
        }
        row.update(
            zip(
                ("voucher_year", "voucher_month", "voucher_series", "voucher_seq"),
                map(str, key or ("", "", "", "")),
            )
        )
        row.update(
            inflow_id=stable_id("SI", fid),
            voucher_key=":".join(map(str, key)) if key else "",
            raw_remark=raw,
            dedup_remark=clean,
            memo_category=cls,
            applicant_hint=applicant[1] if applicant else "",
            abstract_hint=abstract[1].strip() if abstract else "",
            parse_status="voucher_parsed"
            if key
            else ("multiple_vouchers" if keys else "no_voucher"),
            confidence="high" if key else "low",
            match_state=state,
            matched_serials=";".join(matched),
            note="",
        )
        rows.append(row)
    unmatched = [r for r in rows if r["match_state"] != "matched_claim"]
    return {
        "rows": rows,
        "summary": {
            "total_ustc_inflows": len(rows),
            "matched_claim_flows": len(rows) - len(unmatched),
            "unmatched_total": len(unmatched),
            "unmatched_by_class": dict(Counter(r["classification"] for r in unmatched)),
            "voucher_parsed_count": sum(bool(r["voucher_key"]) for r in rows),
            "unparsed_reimb_count": sum(
                not r["voucher_key"] and r["classification"] == "报销到账" for r in rows
            ),
        },
    }
