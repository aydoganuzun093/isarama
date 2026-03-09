import threading

from .ai_analyzer import ANALYSIS_FIELDNAMES
from .platforms.base import PlatformRunner
from .storage import SessionStore


def clean(value: str) -> str:
    return " ".join((value or "").replace("\xa0", " ").split())


class JobSearchService:
    def __init__(self, store: SessionStore, runners: dict[str, PlatformRunner], ai_analyzer=None) -> None:
        self.store = store
        self.runners = runners
        self.ai_analyzer = ai_analyzer
        self._active_tasks: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

    def parse_payload(self, raw: dict) -> dict:
        raw = raw or {}
        platforms = raw.get("platforms") or ["iskur"]

        if not isinstance(platforms, list):
            raise ValueError("Platform listesi geçersiz.")

        clean_platforms = []
        for item in platforms:
            value = clean(str(item)).lower()
            if value:
                clean_platforms.append(value)

        if not clean_platforms:
            clean_platforms = ["iskur"]

        try:
            max_pages = int(raw.get("max_pages") or 500)
        except Exception:
            max_pages = 500

        max_pages = max(1, min(max_pages, 1000))

        return {
            "platforms": clean_platforms,
            "search_text": clean(str(raw.get("search_text") or "")),
            "city": clean(str(raw.get("city") or "")),
            "district": clean(str(raw.get("district") or "")),
            "company": clean(str(raw.get("company") or "")),
            "employer_type": clean(str(raw.get("employer_type") or "Özel Sektör")) or "Özel Sektör",
            "listing_age": clean(str(raw.get("listing_age") or "Tümü")) or "Tümü",
            "max_pages": max_pages,
        }

    def list_sessions(self) -> list[dict]:
        return [self._decorate_session(item) for item in self.store.list_sessions()]

    def get_session_details(self, session_id: str) -> dict | None:
        session = self.store.get_session(session_id)
        if not session:
            return None

        rows = self.store.read_results(session_id)
        detail_rows = self.store.read_detail_results(session_id)
        detail_index = {}
        for item in detail_rows:
            if not isinstance(item, dict):
                continue

            keys = [item.get("detail_source_url"), item.get("detail_url"), item.get("ilan_no")]
            for key in keys:
                if key:
                    detail_index[str(key)] = item

        session = dict(session)
        try:
            search_count = int(session.get("results_count") or 0)
        except Exception:
            search_count = 0

        try:
            detail_count = int(session.get("detail_results_count") or 0)
        except Exception:
            detail_count = 0

        session["results_count"] = max(search_count, len(rows))
        session["detail_results_count"] = max(detail_count, len(detail_rows))
        session = self._decorate_session(session)

        return {
            "session": session,
            "results": self._merge_detail_rows(rows, detail_index),
        }

    def create_session(self, raw_payload: dict) -> dict:
        payload = self.parse_payload(raw_payload)

        active_platform = None
        unsupported = []
        for platform in payload["platforms"]:
            if platform in self.runners and active_platform is None:
                active_platform = platform
            elif platform not in self.runners:
                unsupported.append(platform)

        if not active_platform:
            raise RuntimeError("Desteklenen aktif platform seçilmedi.")

        session = self.store.create_session(payload, active_platform, unsupported)
        self.start_prepare(session["id"])
        return self._decorate_session(self.store.get_session(session["id"]))

    def start_prepare(self, session_id: str) -> dict:
        session = self.store.get_session(session_id)
        if not session:
            raise RuntimeError("Session bulunamadı.")

        self._start_background(session_id, self._prepare_worker)
        return self._decorate_session(self.store.get_session(session_id))

    def start_run(self, session_id: str) -> dict:
        session = self.store.get_session(session_id)
        if not session:
            raise RuntimeError("Session bulunamadı.")

        self._start_background(session_id, self._run_worker)
        return self._decorate_session(self.store.get_session(session_id))

    def prepare_detail_collection(self, session_id: str) -> dict:
        session = self.store.get_session(session_id)
        if not session:
            raise RuntimeError("Session bulunamadı.")

        self._ensure_detail_supported(session)
        self._start_background(session_id, self._prepare_detail_worker)
        return self._decorate_session(self.store.get_session(session_id))

    def start_collect_details(self, session_id: str) -> dict:
        session = self.store.get_session(session_id)
        if not session:
            raise RuntimeError("Session bulunamadı.")

        self._ensure_detail_supported(session)
        self._start_background(session_id, self._collect_detail_worker)
        return self._decorate_session(self.store.get_session(session_id))

    def start_analysis(self, session_id: str, max_jobs: int | None = None, concurrency: int = 1, retry_errors: bool = False) -> dict:
        if not self.ai_analyzer:
            raise RuntimeError("AI analiz modülü başlatılmadı.")
        session = self.store.get_session(session_id)
        if not session:
            raise RuntimeError("Session bulunamadı.")
        self.ai_analyzer.start_analysis(session_id, max_jobs, concurrency, retry_errors)
        return self._decorate_session(self.store.get_session(session_id))

    def get_analysis_results(self, session_id: str) -> dict | None:
        session = self.store.get_session(session_id)
        if not session:
            return None
        results = self.ai_analyzer.read_results(session_id) if self.ai_analyzer else []
        session = self._decorate_session(session)
        return {"session": session, "results": results}

    def clear_analysis(self, session_id: str) -> dict:
        session = self.store.get_session(session_id)
        if not session:
            raise RuntimeError("Session bulunamadı.")
        self._ensure_session_not_busy(session_id)

        analysis_path = self.store.analysis_csv_path(session_id, session.get("active_platform", "unknown"))
        self.store.write_csv_rows(analysis_path, ANALYSIS_FIELDNAMES, [])
        updated = self.store.update_session(
            session_id,
            analysis_status="idle",
            analysis_message="AI analizleri temizlendi.",
            analysis_results_count=0,
            analysis_output_csv=str(analysis_path),
        )
        return self._decorate_session(updated)

    def delete_session(self, session_id: str) -> None:
        session = self.store.get_session(session_id)
        if not session:
            raise RuntimeError("Session bulunamadı.")
        self._ensure_session_not_busy(session_id)
        if not self.store.delete_session(session_id):
            raise RuntimeError("Session silinemedi.")

    def delete_job_record(self, session_id: str, raw: dict) -> dict:
        session = self.store.get_session(session_id)
        if not session:
            raise RuntimeError("Session bulunamadı.")
        self._ensure_session_not_busy(session_id)

        target_key = self._job_key(raw or {})
        if not any(target_key):
            raise ValueError("Silinecek ilan kaydı bilgisi eksik.")

        rows = self.store.read_results(session_id)
        detail_rows = self.store.read_detail_results(session_id)
        analysis_rows = self.ai_analyzer.read_results(session_id) if self.ai_analyzer else []

        kept_rows = [row for row in rows if self._job_key(row) != target_key]
        if len(kept_rows) == len(rows):
            raise ValueError("Silinecek ilan kaydı bulunamadı.")

        kept_detail_rows = [row for row in detail_rows if self._job_key(row) != target_key]
        kept_analysis_rows = [row for row in analysis_rows if self._job_key(row) != target_key]

        self.store.overwrite_results(session_id, kept_rows)
        self.store.overwrite_detail_results(session_id, kept_detail_rows)

        analysis_path = self.store.analysis_csv_path(session_id, session.get("active_platform", "unknown"))
        self.store.write_csv_rows(analysis_path, ANALYSIS_FIELDNAMES, kept_analysis_rows)

        updates = {
            "results_count": len(kept_rows),
            "message": f"İlan kaydı silindi. Kalan ilan: {len(kept_rows)}",
            "detail_results_count": len(kept_detail_rows),
            "analysis_results_count": len(kept_analysis_rows),
            "analysis_output_csv": str(analysis_path),
        }

        if kept_detail_rows:
            updates["detail_message"] = "İlan detayları kayıt silme sonrası güncellendi."
        else:
            updates["detail_status"] = "idle"
            updates["detail_message"] = "Henüz ilan detayı toplanmadı."

        if kept_analysis_rows:
            updates["analysis_status"] = "completed"
            updates["analysis_message"] = "AI analizleri kayıt silme sonrası güncellendi."
        else:
            updates["analysis_status"] = "idle"
            updates["analysis_message"] = "Henüz AI analizi yapılmadı."

        updated = self.store.update_session(session_id, **updates)
        return self._decorate_session(updated)

    def _runner_for(self, session: dict) -> PlatformRunner:
        platform_name = session["active_platform"]
        if platform_name not in self.runners:
            raise RuntimeError(f"{platform_name} için runner bulunamadı.")
        return self.runners[platform_name]

    def _ensure_detail_supported(self, session: dict) -> None:
        runner = self._runner_for(session)
        if runner.supports_detail_collection():
            return

        platform = self._platform_label(session.get("active_platform", ""))
        raise RuntimeError(f"Şimdilik detay toplama {platform} session'larında desteklenmiyor.")

    def _platform_label(self, platform_name: str) -> str:
        mapping = {
            "iskur": "İŞKUR",
            "kariyer": "Kariyer.net",
            "linkedin": "LinkedIn",
        }
        return mapping.get(platform_name, platform_name or "bu")

    def _decorate_session(self, session: dict | None) -> dict | None:
        if not session:
            return None

        item = dict(session)
        runner = self.runners.get(item.get("active_platform", ""))
        item["detail_supported"] = bool(runner and runner.supports_detail_collection())
        if self.ai_analyzer:
            item["analysis_running"] = self.ai_analyzer.is_running(item.get("id", ""))
        return item

    def _has_active_background_task(self, session_id: str) -> bool:
        with self._lock:
            worker = self._active_tasks.get(session_id)
            return bool(worker and worker.is_alive())

    def _ensure_session_not_busy(self, session_id: str) -> None:
        if self._has_active_background_task(session_id):
            raise RuntimeError("Bu session için çalışan bir işlem varken bu işlem yapılamaz.")
        if self.ai_analyzer and self.ai_analyzer.is_running(session_id):
            raise RuntimeError("Bu session için çalışan bir AI analizi varken bu işlem yapılamaz.")

    def _job_key(self, row: dict) -> tuple[str, str, str, str, str]:
        return (
            str(row.get("detail_url") or row.get("detail_source_url") or row.get("url") or "").strip(),
            str(row.get("ilan_no") or "").strip(),
            str(row.get("title") or row.get("detail_title") or "").strip(),
            str(row.get("employer") or "").strip(),
            str(row.get("workplace") or "").strip(),
        )

    def _start_background(self, session_id: str, target) -> None:
        with self._lock:
            worker = self._active_tasks.get(session_id)
            if worker and worker.is_alive():
                raise RuntimeError("Bu session için zaten çalışan bir işlem var.")

            thread = threading.Thread(target=target, args=(session_id,), daemon=True)
            self._active_tasks[session_id] = thread
            thread.start()

    def _release(self, session_id: str) -> None:
        with self._lock:
            self._active_tasks.pop(session_id, None)

    def _prepare_worker(self, session_id: str) -> None:
        try:
            session = self.store.get_session(session_id)
            if not session:
                return
            self._runner_for(session).prepare_session(session_id, session)
        except Exception as exc:
            self.store.update_session(session_id, status="failed", message=f"Tarayıcı hazırlığı başarısız: {exc}")
        finally:
            self._release(session_id)

    def _run_worker(self, session_id: str) -> None:
        try:
            session = self.store.get_session(session_id)
            if not session:
                return
            self._runner_for(session).run_session(session_id, session)
        except Exception as exc:
            self.store.update_session(session_id, status="failed", message=f"Arama başarısız: {exc}")
        finally:
            self._release(session_id)

    def _prepare_detail_worker(self, session_id: str) -> None:
        try:
            session = self.store.get_session(session_id)
            if not session:
                return
            self._runner_for(session).prepare_detail_collection(session_id, session)
        except Exception as exc:
            self.store.update_session(
                session_id,
                detail_status="failed",
                detail_message=f"Detay hazırlığı başarısız: {exc}",
            )
        finally:
            self._release(session_id)

    def _collect_detail_worker(self, session_id: str) -> None:
        try:
            session = self.store.get_session(session_id)
            if not session:
                return
            self._runner_for(session).collect_details(session_id, session)
        except Exception as exc:
            self.store.update_session(
                session_id,
                detail_status="failed",
                detail_message=f"Detay toplama başarısız: {exc}",
            )
        finally:
            self._release(session_id)

    def _merge_detail_rows(self, rows: list[dict], detail_index: dict[str, dict]) -> list[dict]:
        merged = []
        for row in rows:
            item = dict(row)
            keys = [item.get("detail_url"), item.get("ilan_no")]
            detail = None
            for key in keys:
                if key and str(key) in detail_index:
                    detail = detail_index[str(key)]
                    break

            if detail:
                item["detail_text"] = detail.get("detail_text", "")
                item["detail_title"] = detail.get("detail_title", "")
                item["detail_error"] = detail.get("detail_error", "")
                item["detail_collected_at"] = detail.get("detail_collected_at", "")
                item["detail_field_count"] = str(len(detail.get("detail_fields") or {}))
            else:
                item["detail_text"] = ""
                item["detail_title"] = ""
                item["detail_error"] = ""
                item["detail_collected_at"] = ""
                item["detail_field_count"] = "0"

            merged.append(item)

        return merged
