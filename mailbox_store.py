"""浏览器导入的邮箱和取件地址本地清单。"""

from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
JSON_PATH = ROOT / "mailboxes.json"
CSV_PATH = ROOT / "mailboxes.csv"


def save_mailboxes(settings: dict[str, Any]) -> None:
    payload = {
        "imported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "account_id": settings.get("account_id", ""),
        "base_url": settings.get("base_url", ""),
        "source": settings.get("source", ""),
        "accounts": settings.get("accounts", []),
        "mailboxes": settings.get("aliases", []),
    }
    JSON_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    fields = ("account_id", "email", "pickup_url", "label", "active", "anonymousId", "createdAt")
    with CSV_PATH.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for alias in settings.get("aliases", []):
            row = dict(alias)
            row.setdefault("account_id", payload["account_id"])
            row.setdefault("label", alias.get("name", ""))
            writer.writerow(row)


def load_mailboxes() -> dict[str, Any]:
    if not JSON_PATH.exists():
        return {"mailboxes": []}
    return json.loads(JSON_PATH.read_text(encoding="utf-8-sig"))
