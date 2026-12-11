"""扩展命令（命令集）存储。

对应原软件的"扩展命令"表格：一组预先写好的帧，勾选后可以单条发、也可以一键顺序发。
存成可读的 JSON，方便人改、也方便 AI 用 macro.put 一次覆盖整张表。

    profiles/commands/默认.json
    {"version": 1, "name": "默认", "items": [
        {"label": "读8寄存器", "data": "01 04 00 00 00 08", "encoding": "hex",
         "eol": "none", "enabled": true}
    ]}
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path

DEFAULT_SET = "默认"

SEED_ITEMS = [
    {"label": "读8寄存器", "data": "01 04 00 00 00 08", "encoding": "hex", "eol": "none"},
    {"label": "读16寄存器", "data": "01 04 00 00 00 10", "encoding": "hex", "eol": "none"},
    {"label": "读32寄存器", "data": "01 04 00 00 00 20", "encoding": "hex", "eol": "none"},
]


@dataclass
class MacroItem:
    data: str = ""
    label: str = ""
    encoding: str = "hex"
    eol: str = "none"
    enabled: bool = True

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "data": self.data,
            "encoding": self.encoding,
            "eol": self.eol,
            "enabled": bool(self.enabled),
        }

    @classmethod
    def from_dict(cls, payload: dict) -> "MacroItem":
        encoding = str(payload.get("encoding", "hex")).lower()
        if encoding not in ("hex", "text"):
            encoding = "hex"
        eol = str(payload.get("eol", "none")).lower()
        if eol not in ("none", "cr", "lf", "crlf"):
            eol = "none"
        return cls(
            data=str(payload.get("data", "")).strip(),
            label=str(payload.get("label", "")),
            encoding=encoding,
            eol=eol,
            enabled=bool(payload.get("enabled", True)),
        )


class MacroStore:
    def __init__(self, root: Path) -> None:
        self.dir = Path(root)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._ensure_default()

    # ---------- 命令集 ----------
    def sets(self) -> list[str]:
        with self._lock:
            # 默认集永远排第一，避免界面默认选中某个测试集
            return sorted((p.stem for p in self.dir.glob("*.json")),
                          key=lambda n: (n != DEFAULT_SET, n))

    def _path(self, name: str) -> Path:
        safe = "".join(c for c in (name or DEFAULT_SET) if c.isalnum() or c in "_- .()")
        safe = safe.strip() or DEFAULT_SET
        return self.dir / f"{safe}.json"

    def load(self, name: str = DEFAULT_SET) -> list[MacroItem]:
        path = self._path(name)
        if not path.exists():
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []
        return [MacroItem.from_dict(x) for x in payload.get("items", [])]

    def save(self, name: str, items: list[MacroItem]) -> dict:
        path = self._path(name)
        payload = {"version": 1, "name": path.stem, "items": [i.to_dict() for i in items]}
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"saved": path.name, "count": len(items), "path": str(path)}

    def add(self, name: str, item: MacroItem, index: int | None = None) -> dict:
        with self._lock:
            items = self.load(name)
            if index is None or index < 0 or index >= len(items):
                items.append(item)
                index = len(items) - 1
            else:
                items.insert(index, item)
            self.save(name, items)
            return {"index": index, "count": len(items)}

    def remove(self, name: str, index: int) -> dict:
        with self._lock:
            items = self.load(name)
            if index < 0 or index >= len(items):
                raise IndexError(f"索引越界：0..{len(items) - 1}")
            removed = items.pop(index)
            self.save(name, items)
            return {"removed": removed.to_dict(), "count": len(items)}

    def delete_set(self, name: str) -> dict:
        path = self._path(name)
        if not path.exists():
            raise FileNotFoundError(name)
        path.unlink()
        return {"deleted": path.name}

    # ---------- 内部 ----------
    def _ensure_default(self) -> None:
        if self.sets():
            return
        items = [MacroItem.from_dict(x) for x in SEED_ITEMS]
        self.save(DEFAULT_SET, items)
