"""Opslag van candles en het Lab-rapport op schijf (config/bitvavo_bot/)."""

from __future__ import annotations

import gzip
import json
import os
from pathlib import Path


class Store:
    def __init__(self, base: str) -> None:
        self._base = Path(base)
        self._candles = self._base / "candles"

    def ensure(self) -> None:
        self._candles.mkdir(parents=True, exist_ok=True)

    def _path(self, market: str, interval: str = "1h") -> Path:
        return self._candles / f"{market}_{interval}.json.gz"

    def load_candles(self, market: str, interval: str = "1h") -> list[list[float]]:
        path = self._path(market, interval)
        if not path.exists():
            return []
        try:
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError, EOFError):
            return []

    def save_candles(self, market: str, rows: list[list[float]], interval: str = "1h") -> None:
        self.ensure()
        self._atomic(self._path(market, interval), rows, compress=True)

    def merge_candles(
        self, market: str, new_rows: list[list[float]], interval: str = "1h", keep_from: int | None = None
    ) -> list[list[float]]:
        merged = {int(r[0]): r for r in self.load_candles(market, interval)}
        merged.update({int(r[0]): r for r in new_rows})
        rows = [merged[k] for k in sorted(merged) if keep_from is None or k >= keep_from]
        self.save_candles(market, rows, interval)
        return rows

    def fine_edges(self, market: str, interval: str) -> tuple[int, int] | None:
        rows = self.load_candles(market, interval)
        return (int(rows[0][0]), int(rows[-1][0])) if rows else None

    def load_json(self, name: str) -> dict | None:
        path = self._base / name
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def save_json(self, name: str, payload: dict) -> None:
        self.ensure()
        self._atomic(self._base / name, payload, compress=False)

    def load_report(self) -> dict | None:
        path = self._base / "lab_report.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def save_report(self, report: dict) -> None:
        self.ensure()
        self._atomic(self._base / "lab_report.json", report, compress=False)

    @staticmethod
    def _atomic(path: Path, payload, compress: bool) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        if compress:
            with gzip.open(tmp, "wt", encoding="utf-8") as fh:
                json.dump(payload, fh, separators=(",", ":"))
        else:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
