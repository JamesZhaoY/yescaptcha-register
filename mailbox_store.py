"""本地邮箱与取件地址清单：导入、状态绑定与账号导出。

邮箱来源不再是 iCloud 管理台同步，而是用户导入的 CSV / JSON：
每行至少包含 ``email``，注册时还需要 ``pickup_url``（取件地址）。
注册、登录、体验点等状态都写回同一条邮箱记录。
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable


ROOT = Path(__file__).resolve().parent
JSON_PATH = ROOT / "mailboxes.json"
CSV_PATH = ROOT / "mailboxes.csv"

MAILBOX_FIELDS = (
    "email",
    "pickup_url",
    "label",
    "active",
    "status",
    "password",
    "username",
    "client_key",
    "error",
    "trial_status",
    "trial_first",
    "trial_second",
    "trial_points",
    "trial_balance",
    "trial_error",
    "updated_at",
)
ACCOUNT_STATUSES = {"registering", "registered", "registered_with_key", "failed"}
CLAIMABLE_STATUSES = {"", "available"}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() not in {"", "0", "false", "no", "off", "none", "否", "停用"}


def _normalize(row: dict[str, Any]) -> dict[str, str]:
    email = str(row.get("email") or "").strip().lower()
    picked = str(row.get("pickup_url") or "").strip()
    data = {
        "email": email,
        "pickup_url": picked,
        "label": str(row.get("label") or row.get("name") or "").strip(),
        "active": "True" if _truthy(row.get("active", True)) else "False",
        "status": str(row.get("status") or "").strip(),
        "password": str(row.get("password") or "").strip(),
        "username": str(row.get("username") or "").strip(),
        "client_key": str(row.get("client_key") or "").strip(),
        "error": str(row.get("error") or "").strip(),
        "trial_status": str(row.get("trial_status") or "").strip(),
        "trial_first": "1" if _truthy(row.get("trial_first")) else "",
        "trial_second": "1" if _truthy(row.get("trial_second")) else "",
        "trial_points": str(row.get("trial_points") or "").strip(),
        "trial_balance": str(row.get("trial_balance") or "").strip(),
        "trial_error": str(row.get("trial_error") or "").strip(),
        "updated_at": str(row.get("updated_at") or row.get("time") or "").strip(),
    }
    # 兼容旧清单：根据已领取点数推断 500 / 1000 两段的完成状态。
    try:
        points = int(float(data["trial_points"] or 0))
    except ValueError:
        points = 0
    if points >= 500:
        data["trial_first"] = "1"
    if points >= 1500:
        data["trial_second"] = "1"
    return data


def _decode(content: str) -> str:
    return content.lstrip("\ufeff").strip()


def _parse_csv(content: str) -> list[dict[str, str]]:
    text = _decode(content)
    if not text:
        return []
    reader = csv.DictReader(io.StringIO(text))
    fields = [str(name or "").strip().lower() for name in (reader.fieldnames or [])]
    if "email" in fields:
        return [dict(row) for row in reader]
    # 无表头：按 email,pickup_url[,label] 解析。
    rows: list[dict[str, str]] = []
    for parts in csv.reader(io.StringIO(text)):
        cells = [cell.strip() for cell in parts]
        if not cells or "@" not in cells[0]:
            continue
        rows.append(
            {
                "email": cells[0],
                "pickup_url": cells[1] if len(cells) > 1 else "",
                "label": cells[2] if len(cells) > 2 else "",
            }
        )
    return rows


def _parse_json(content: str) -> list[dict[str, str]]:
    data = json.loads(_decode(content))
    if isinstance(data, dict):
        data = data.get("mailboxes") or data.get("aliases") or []
    if not isinstance(data, list):
        raise ValueError("JSON 顶层需要是数组，或包含 mailboxes 字段")
    return [row for row in data if isinstance(row, dict)]


def _parse_import(content: str) -> list[dict[str, str]]:
    text = _decode(content)
    if text.startswith("[") or text.startswith("{"):
        return _parse_json(text)
    return _parse_csv(text)


def _read_json() -> list[dict[str, str]] | None:
    if not JSON_PATH.exists():
        return None
    data = json.loads(JSON_PATH.read_text(encoding="utf-8-sig"))
    if isinstance(data, dict):
        data = data.get("mailboxes") or data.get("aliases") or []
    return [_normalize(row) for row in data if isinstance(row, dict)]


def _read_csv() -> list[dict[str, str]] | None:
    if not CSV_PATH.exists():
        return None
    with CSV_PATH.open("r", newline="", encoding="utf-8-sig") as file:
        return [_normalize(row) for row in csv.DictReader(file)]


def load_rows() -> list[dict[str, str]]:
    """读取本地清单；JSON / CSV 同时存在时使用较新的一个。"""
    json_rows = _read_json()
    csv_rows = _read_csv()
    if json_rows is None and csv_rows is None:
        return []
    if json_rows is None:
        return csv_rows or []
    if csv_rows is None:
        return json_rows
    json_time = JSON_PATH.stat().st_mtime
    csv_time = CSV_PATH.stat().st_mtime
    return csv_rows if csv_time > json_time else json_rows


def save_rows(rows: Iterable[dict[str, Any]]) -> None:
    normalized = [_normalize(row) for row in rows if str(row.get("email") or "").strip()]
    payload = {"imported_at": now_iso(), "mailboxes": normalized}
    tmp = JSON_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(JSON_PATH)
    with CSV_PATH.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=MAILBOX_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in normalized:
            writer.writerow({field: row.get(field, "") for field in MAILBOX_FIELDS})


def import_mailboxes(content: str) -> dict[str, Any]:
    """导入邮箱与取件地址；同邮箱保留原有注册状态，只补充空字段。"""
    parsed = _parse_import(content)
    if not parsed:
        raise ValueError("没有解析到邮箱记录，请检查 CSV 表头是否包含 email")

    existing = {row["email"]: row for row in load_rows()}
    added = 0
    updated = 0
    skipped = 0
    for raw in parsed:
        row = _normalize(raw)
        email = row["email"]
        if "@" not in email:
            skipped += 1
            continue
        current = existing.get(email)
        if current is None:
            existing[email] = row
            added += 1
            continue
        changed = False
        if row["pickup_url"] and row["pickup_url"] != current["pickup_url"]:
            current["pickup_url"] = row["pickup_url"]
            changed = True
        if row["label"] and row["label"] != current["label"]:
            current["label"] = row["label"]
            changed = True
        if raw.get("active") not in (None, "") and row["active"] != current["active"]:
            current["active"] = row["active"]
            changed = True
        # 导入文件里若带有账号字段（导出后重新导入），在不覆盖本地状态的前提下补齐。
        for field in ("status", "password", "username", "client_key", "error", "trial_status", "trial_first", "trial_second", "trial_points", "trial_balance", "trial_error"):
            if row[field] and not current[field]:
                current[field] = row[field]
                changed = True
        if changed:
            current["updated_at"] = now_iso()
            updated += 1

    save_rows(existing.values())
    return {
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "total": len(existing),
        "mailboxes": list(existing.values()),
    }


def get_mailbox(email: str) -> dict[str, str] | None:
    target = str(email or "").strip().lower()
    return next((row for row in load_rows() if row["email"] == target), None)


def update_mailbox(email: str, **fields: Any) -> dict[str, str] | None:
    target = str(email or "").strip().lower()
    rows = load_rows()
    row = next((item for item in rows if item["email"] == target), None)
    if row is None:
        return None
    for key, value in fields.items():
        if key in MAILBOX_FIELDS and key != "email":
            row[key] = str(value)
    row["updated_at"] = now_iso()
    save_rows(rows)
    return row


def reset_mailbox(email: str) -> dict[str, str] | None:
    """把失败/已注册账号恢复为未注册，保留邮箱与取件地址。"""
    return update_mailbox(
        email,
        status="",
        password="",
        username="",
        client_key="",
        error="",
        trial_status="",
        trial_first="",
        trial_second="",
        trial_points="",
        trial_balance="",
        trial_error="",
    )


def release_registering(emails: Iterable[str]) -> None:
    """任务异常结束时，把尚未完成的“注册中”邮箱恢复为未注册。"""
    targets = {str(email or "").strip().lower() for email in emails}
    rows = load_rows()
    changed = False
    for row in rows:
        if row["email"] in targets and row["status"] == "registering":
            row.update({"status": "", "password": "", "username": "", "error": "", "updated_at": now_iso()})
            changed = True
    if changed:
        save_rows(rows)


def available_mailboxes(limit: int = 0) -> list[dict[str, str]]:
    """按清单顺序取出未注册、启用且有取件地址的邮箱，并标记为注册中。"""
    rows = load_rows()
    selected: list[dict[str, str]] = []
    for row in rows:
        if limit and len(selected) >= limit:
            break
        if row["status"] in CLAIMABLE_STATUSES and row["pickup_url"] and _truthy(row["active"]):
            row["status"] = "registering"
            row["updated_at"] = now_iso()
            selected.append(row)
    if selected:
        save_rows(rows)
    return selected


def bind_result(result: Any) -> dict[str, str] | None:
    """把一次注册结果绑定到对应邮箱记录。"""
    if isinstance(result, dict):
        data = result
    else:
        data = {
            "email": getattr(result, "email", ""),
            "status": getattr(result, "status", ""),
            "password": getattr(result, "password", ""),
            "username": getattr(result, "username", ""),
            "client_key": getattr(result, "client_key", ""),
            "error": getattr(result, "error", ""),
            "trial_status": getattr(result, "trial_status", ""),
            "trial_points": getattr(result, "trial_points", ""),
            "trial_balance": getattr(result, "trial_balance", ""),
            "trial_error": getattr(result, "trial_error", ""),
        }
    try:
        points = int(float(data.get("trial_points") or 0))
    except (TypeError, ValueError):
        points = 0
    first = "1" if _truthy(data.get("trial_first")) or points >= 500 else ""
    second = "1" if _truthy(data.get("trial_second")) or points >= 1500 else ""
    return update_mailbox(
        str(data.get("email") or ""),
        status=data.get("status", ""),
        password=data.get("password", ""),
        username=data.get("username", ""),
        client_key=data.get("client_key", ""),
        error=data.get("error", ""),
        trial_status=data.get("trial_status", ""),
        trial_first=first,
        trial_second=second,
        trial_points=data.get("trial_points", ""),
        trial_balance=data.get("trial_balance", ""),
        trial_error=data.get("trial_error", ""),
    )


def results_rows() -> list[dict[str, Any]]:
    """把已注册/失败的邮箱转换成控制台结果表与 accounts.csv 的行。"""
    results: list[dict[str, Any]] = []
    for row in load_rows():
        if row["status"] not in ACCOUNT_STATUSES and not row["client_key"] and not row["trial_status"]:
            continue
        try:
            points = int(float(row["trial_points"] or 0))
        except ValueError:
            points = 0
        try:
            balance = int(float(row["trial_balance"] or 0))
        except ValueError:
            balance = 0
        results.append(
            {
                "time": row["updated_at"],
                "email": row["email"],
                "password": row["password"],
                "username": row["username"],
                "status": row["status"],
                "client_key": row["client_key"],
                "error": row["error"],
                "trial_status": row["trial_status"],
                "trial_first": row["trial_first"],
                "trial_second": row["trial_second"],
                "trial_points": points,
                "trial_balance": balance,
                "trial_error": row["trial_error"],
            }
        )
    return results


def sync_accounts_csv(path: Path | str) -> Path:
    """用邮箱清单中的最新状态重写 accounts.csv（导出与命令行共用）。"""
    from register import RESULT_FIELDS

    target = Path(path)
    rows = results_rows()
    with target.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=RESULT_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in RESULT_FIELDS})
    return target


def import_accounts_csv(path: Path | str) -> int:
    """把旧 accounts.csv 中的注册状态一次性绑定到对应邮箱。"""
    source = Path(path)
    if not source.exists() or source.stat().st_size == 0:
        return 0
    latest: dict[str, dict[str, str]] = {}
    with source.open("r", newline="", encoding="utf-8-sig") as file:
        for row in csv.DictReader(file):
            email = str(row.get("email") or "").strip().lower()
            if "@" in email:
                latest[email] = row
    if not latest:
        return 0
    rows = load_rows()
    bound = 0
    for row in rows:
        old = latest.get(row["email"])
        if old is None:
            continue
        changed = False
        for field in ("status", "password", "username", "client_key", "error", "trial_status", "trial_first", "trial_second", "trial_points", "trial_balance", "trial_error"):
            value = str(old.get(field) or "").strip()
            if value and not row[field]:
                row[field] = value
                changed = True
        stamp = str(old.get("time") or "").strip()
        if stamp and not row["updated_at"]:
            row["updated_at"] = stamp
            changed = True
        if changed:
            bound += 1
    if bound:
        save_rows(rows)
    return bound


def counts() -> dict[str, int]:
    rows = load_rows()
    return {
        "total": len(rows),
        "pickup": sum(1 for row in rows if row["pickup_url"]),
        "available": sum(1 for row in rows if row["status"] in CLAIMABLE_STATUSES and row["pickup_url"] and _truthy(row["active"])),
        "registered": sum(1 for row in rows if row["status"] in {"registered", "registered_with_key"}),
        "failed": sum(1 for row in rows if row["status"] == "failed"),
    }
