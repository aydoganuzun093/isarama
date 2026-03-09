import csv
import json
import threading
import uuid
from datetime import datetime
from pathlib import Path

from .config import DATA_DIR, DETAIL_EXPORT_FIELDNAMES, FIELDNAMES, SESSIONS_FILE


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


class SessionStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, dict] = {}
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._load()

    def _normalize_session(self, item: dict) -> dict:
        normalized = dict(item)
        session_id = normalized.get("id", "")
        platform = normalized.get("active_platform") or "iskur"

        normalized.setdefault("results_count", 0)
        normalized.setdefault("output_csv", str(self.csv_path(session_id, platform)))
        normalized.setdefault("detail_status", "idle")
        normalized.setdefault("detail_message", "Henüz ilan detayı toplanmadı.")
        normalized.setdefault("detail_results_count", 0)
        normalized.setdefault("detail_output_json", str(self.detail_json_path(session_id, platform)))
        normalized.setdefault("detail_output_csv", str(self.detail_csv_path(session_id, platform)))
        normalized.setdefault("analysis_status", "idle")
        normalized.setdefault("analysis_message", "Henüz AI analizi yapılmadı.")
        normalized.setdefault("analysis_results_count", 0)
        normalized.setdefault("analysis_output_csv", str(self.analysis_csv_path(session_id, platform)))
        return normalized

    def _load(self) -> None:
        if not SESSIONS_FILE.exists():
            return

        try:
            items = json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return

        if not isinstance(items, list):
            return

        for item in items:
            if isinstance(item, dict) and item.get("id"):
                self._sessions[item["id"]] = self._normalize_session(item)

    def _persist(self) -> None:
        items = sorted(
            (self._normalize_session(item) for item in self._sessions.values()),
            key=lambda item: (item.get("updated_at") or "", item.get("created_at") or ""),
            reverse=True,
        )
        SESSIONS_FILE.write_text(
            json.dumps(items, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def csv_path(self, session_id: str, platform: str) -> Path:
        return DATA_DIR / f"{platform}_session_{session_id}.csv"

    def detail_json_path(self, session_id: str, platform: str) -> Path:
        return DATA_DIR / f"{platform}_session_{session_id}_details.json"

    def detail_csv_path(self, session_id: str, platform: str) -> Path:
        return DATA_DIR / f"{platform}_session_{session_id}_details.csv"

    def analysis_csv_path(self, session_id: str, platform: str) -> Path:
        return DATA_DIR / f"{platform}_session_{session_id}_analysis.csv"

    def create_session(self, payload: dict, active_platform: str, unsupported_platforms: list[str]) -> dict:
        session_id = f"{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
        created_at = now_iso()

        record = self._normalize_session(
            {
                "id": session_id,
                "requested_platforms": payload["platforms"],
                "active_platform": active_platform,
                "unsupported_platforms": unsupported_platforms,
                "preferences": {
                    "search_text": payload["search_text"],
                    "city": payload["city"],
                    "district": payload["district"],
                    "company": payload["company"],
                    "employer_type": payload["employer_type"],
                    "listing_age": payload["listing_age"],
                    "max_pages": payload["max_pages"],
                },
                "status": "created",
                "message": "Session oluşturuldu. Tarayıcı hazırlığı bekleniyor.",
                "created_at": created_at,
                "updated_at": created_at,
                "output_csv": str(self.csv_path(session_id, active_platform)),
                "detail_status": "idle",
                "detail_message": "Henüz ilan detayı toplanmadı.",
                "detail_results_count": 0,
                "detail_output_json": str(self.detail_json_path(session_id, active_platform)),
                "detail_output_csv": str(self.detail_csv_path(session_id, active_platform)),
            }
        )

        with self._lock:
            self._sessions[session_id] = record
            self._persist()

        return dict(record)

    def list_sessions(self) -> list[dict]:
        with self._lock:
            items = [self._normalize_session(item) for item in self._sessions.values()]

        return sorted(
            items,
            key=lambda item: (item.get("updated_at") or "", item.get("created_at") or ""),
            reverse=True,
        )

    def get_session(self, session_id: str) -> dict | None:
        with self._lock:
            item = self._sessions.get(session_id)
            return self._normalize_session(item) if item else None

    def update_session(self, session_id: str, **changes) -> dict | None:
        with self._lock:
            if session_id not in self._sessions:
                return None

            self._sessions[session_id].update(changes)
            self._sessions[session_id]["updated_at"] = now_iso()
            self._sessions[session_id] = self._normalize_session(self._sessions[session_id])
            self._persist()
            return dict(self._sessions[session_id])

    def read_results(self, session_id: str) -> list[dict]:
        session = self.get_session(session_id)
        if not session:
            return []

        path = Path(session["output_csv"])
        if not path.exists():
            return []

        try:
            with path.open("r", newline="", encoding="utf-8") as handle:
                return list(csv.DictReader(handle))
        except Exception:
            return []

    def read_detail_results(self, session_id: str) -> list[dict]:
        session = self.get_session(session_id)
        if not session:
            return []

        path = Path(session["detail_output_json"])
        if not path.exists():
            return []

        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []

        return payload if isinstance(payload, list) else []

    def write_csv_rows(self, path: Path, fieldnames: list[str], rows: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            if rows:
                writer.writerows(rows)

    def overwrite_results(self, session_id: str, rows: list[dict]) -> None:
        session = self.get_session(session_id)
        if not session:
            raise RuntimeError("Session bulunamadı.")
        self.write_csv_rows(Path(session["output_csv"]), FIELDNAMES, rows)

    def overwrite_detail_results(self, session_id: str, rows: list[dict]) -> None:
        session = self.get_session(session_id)
        if not session:
            raise RuntimeError("Session bulunamadı.")

        json_path = Path(session["detail_output_json"])
        csv_path = Path(session["detail_output_csv"])
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        self.write_csv_rows(csv_path, DETAIL_EXPORT_FIELDNAMES, rows)

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            item = self._sessions.get(session_id)
            if not item:
                return False

            session = self._normalize_session(item)
            paths = [
                Path(session.get("output_csv", "")),
                Path(session.get("detail_output_json", "")),
                Path(session.get("detail_output_csv", "")),
                Path(session.get("analysis_output_csv", "")),
            ]

            for path in paths:
                try:
                    if path and path.exists():
                        path.unlink()
                except Exception:
                    pass

            self._sessions.pop(session_id, None)
            self._persist()
            return True
