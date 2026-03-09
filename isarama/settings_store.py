import json
import threading
from pathlib import Path

from .config import DATA_DIR

SETTINGS_FILE = DATA_DIR / "settings.json"


class SettingsStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict = {}
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._load()

    def _load(self) -> None:
        if not SETTINGS_FILE.exists():
            return
        try:
            self._data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            self._data = {}

    def _persist(self) -> None:
        SETTINGS_FILE.write_text(
            json.dumps(self._data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get_settings(self) -> dict:
        with self._lock:
            result = {
                "selected_model": self._data.get("selected_model", ""),
                "cv_filename": self._data.get("cv_filename", ""),
                "candidate_experience": self._data.get("candidate_experience", ""),
                "has_cv": bool(self._data.get("cv_text", "")),
                "has_api_key": bool(self._data.get("openrouter_api_key", "")),
                "openrouter_api_key_masked": "",
            }
            key = self._data.get("openrouter_api_key", "")
            if key:
                result["openrouter_api_key_masked"] = key[:8] + "..." if len(key) > 8 else "****"
            return result

    def get_api_key(self) -> str:
        with self._lock:
            return self._data.get("openrouter_api_key", "")

    def get_model(self) -> str:
        with self._lock:
            return self._data.get("selected_model", "")

    def get_cv_text(self) -> str:
        with self._lock:
            return self._data.get("cv_text", "")

    def get_candidate_experience(self) -> str:
        with self._lock:
            return self._data.get("candidate_experience", "")

    def update_settings(self, changes: dict) -> dict:
        with self._lock:
            self._data.update(changes)
            self._persist()
        return self.get_settings()

    def set_cv(self, filename: str, text: str) -> None:
        with self._lock:
            self._data["cv_filename"] = filename
            self._data["cv_text"] = text
            self._persist()
