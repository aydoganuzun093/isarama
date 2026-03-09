import concurrent.futures
import csv
import io
import json
import logging
import os
import re
import threading
import urllib.error
import urllib.request
import warnings
from datetime import datetime
from pathlib import Path

try:
    import resource
except ImportError:
    resource = None

# Suppress pypdf's "Ignoring wrong pointing object" stderr messages
logging.getLogger("pypdf").setLevel(logging.ERROR)
os.environ.setdefault("PYPDF_SILENCE", "1")

ANALYSIS_FIELDNAMES = [
    "ts", "session_id", "platform", "title", "employer", "workplace", "url",
    "uyumluluk_skoru", "uyumluluk_aciklama",
    "deneyim_suresi_bazli_skor", "deneyim_suresi_bazli_aciklama",
    "kabul_ihtimali", "kabul_aciklama",
    "basvuru_degeri", "basvuru_aciklama",
    "maas_tahmini", "maas_aciklama",
    "eksik_nitelikler", "guclu_yanlar",
    "oncelik_skoru", "kultur_uyumu", "kariyer_gelisimi",
    "genel_yorum",
    "model_used", "prompt_tokens", "completion_tokens", "cost_usd",
]

ANALYSIS_SYSTEM_PROMPT = """Sen deneyimli bir İK (İnsan Kaynakları) uzmanısın. Sana bir iş ilanı ve adayın CV'si verilecek.
Kullanıcının manuel girdiği deneyim süresi ayrıca verilirse bunu değerlendirmede doğrudan dikkate al ve CV ile birlikte yorumla.
Uyumluluk, kabul ihtimali, başvuru değeri ve öncelik gibi ana skorları verirken bu manuel deneyim süresini doğrudan hesaba kat.
İlan metninde açıkça deneyim süresi şartı (ör. en az 3 yıl, 5+ yıl, 2 yıl deneyim vb.) yazıyorsa bunu mutlaka tespit et ve ana skorları buna göre belirle.
Her kriteri dikkatlice değerlendir. SADECE aşağıdaki JSON formatında yanıt ver, JSON dışında hiçbir şey yazma.

{
  "uyumluluk_skoru": <0-100 tam sayı - ilan ile adayın genel profil uyumu>,
  "uyumluluk_aciklama": "<2-3 cümle>",
  "deneyim_suresi_bazli_skor": <0-100 tam sayı - kullanıcının manuel girdiği mevcut deneyim süresini doğrudan dikkate alan skor>,
  "deneyim_suresi_bazli_aciklama": "<2-3 cümle - mevcut deneyim süresinin etkisini açıkla>",
  "kabul_ihtimali": <0-100 tam sayı - işe alınma ihtimali>,
  "kabul_aciklama": "<2-3 cümle>",
  "basvuru_degeri": <0-100 tam sayı - uygun olmasa bile başvurmaya değer mi>,
  "basvuru_aciklama": "<2-3 cümle>",
  "maas_tahmini": "<yüksek, orta veya düşük - yalnızca bu üç değer>",
  "maas_aciklama": "<piyasa bilgisine göre kısa not>",
  "eksik_nitelikler": ["<eksik 1>", "<eksik 2>", "<...>"],
  "guclu_yanlar": ["<güçlü yön 1>", "<güçlü yön 2>", "<...>"],
  "oncelik_skoru": <0-100 tam sayı - genel başvuru önceliği>,
  "kultur_uyumu": <0-100 tam sayı - şirket/ilan kültürüne uyum tahmini>,
  "kariyer_gelisimi": <0-100 tam sayı - kariyer gelişimine katkı potansiyeli>,
  "genel_yorum": "<3-4 cümle kapsamlı değerlendirme>"
}"""

CV_ATS_SYSTEM_PROMPT = """Sen ATS (Applicant Tracking System) uyumluluğu konusunda uzman bir işe alım danışmanısın.
Sana adayın CV metni ve varsa manuel deneyim süresi bilgisi verilecek. CV'yi sadece ATS açısından değerlendir:
- okunabilirlik
- anahtar kelime kapsama potansiyeli
- bölüm yapısı
- ölçülebilir başarıların netliği
- formatın makine tarafından ayrıştırılabilirliği

SADECE aşağıdaki JSON formatında yanıt ver, JSON dışında hiçbir şey yazma.

{
  "ats_skoru": <0-100 tam sayı>,
  "ozet": "<2-4 cümle kısa değerlendirme>",
  "guclu_yonler": ["<güçlü yön 1>", "<güçlü yön 2>", "<...>"],
  "iyilestirme_onerileri": ["<öneri 1>", "<öneri 2>", "<...>"]
}"""


def parse_pdf_bytes(pdf_bytes: bytes) -> str:
    try:
        import pypdf
    except ImportError:
        raise RuntimeError("pypdf kütüphanesi bulunamadı. 'pip install pypdf' komutunu çalıştırın.")

    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    parts = []
    for page in reader.pages:
        text = page.extract_text()
        if text:
            parts.append(text.strip())
    result = "\n\n".join(parts)
    if not result.strip():
        raise RuntimeError("PDF'den metin çıkarılamadı. Taranmış (görüntü tabanlı) PDF olabilir.")
    return result


class OpenRouterClient:
    BASE_URL = "https://openrouter.ai/api/v1"

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "http://localhost:8765",
            "X-Title": "Job Search Panel",
        }

    def list_models(self) -> list[dict]:
        req = urllib.request.Request(
            f"{self.BASE_URL}/models",
            headers={"Authorization": f"Bearer {self.api_key}"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data.get("data", [])

    def get_key_info(self) -> dict:
        req = urllib.request.Request(
            f"{self.BASE_URL}/key",
            headers={"Authorization": f"Bearer {self.api_key}"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data.get("data", {})

    def chat(self, model: str, messages: list[dict]) -> dict:
        payload = json.dumps({
            "model": model,
            "messages": messages,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{self.BASE_URL}/chat/completions",
            data=payload,
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"OpenRouter HTTP {exc.code}: {body[:300]}")


class AIAnalyzer:
    def __init__(self, store, settings_store) -> None:
        self.store = store
        self.settings_store = settings_store
        self._active_tasks: dict[str, threading.Thread] = {}
        self._task_lock = threading.Lock()
        self._session_usage: dict[str, dict] = {}
        self._usage_lock = threading.Lock()

    def get_usage(self, session_id: str | None = None) -> dict:
        with self._usage_lock:
            if session_id:
                return dict(self._session_usage.get(session_id, self._empty_usage()))
            total = self._empty_usage()
            for u in self._session_usage.values():
                for k in total:
                    total[k] += u.get(k, 0)
            return total

    def _empty_usage(self) -> dict:
        return {
            "total_prompt_tokens": 0,
            "total_completion_tokens": 0,
            "total_cost_usd": 0.0,
            "jobs_analyzed": 0,
        }

    def _add_usage(self, session_id: str, prompt_tokens: int, completion_tokens: int, cost_usd: float) -> None:
        with self._usage_lock:
            if session_id not in self._session_usage:
                self._session_usage[session_id] = self._empty_usage()
            u = self._session_usage[session_id]
            u["total_prompt_tokens"] += prompt_tokens
            u["total_completion_tokens"] += completion_tokens
            u["total_cost_usd"] += cost_usd
            u["jobs_analyzed"] += 1

    def is_running(self, session_id: str) -> bool:
        with self._task_lock:
            t = self._active_tasks.get(session_id)
            return bool(t and t.is_alive())

    def start_analysis(self, session_id: str, max_jobs: int | None = None, concurrency: int = 1, retry_errors: bool = False) -> None:
        with self._task_lock:
            t = self._active_tasks.get(session_id)
            if t and t.is_alive():
                raise RuntimeError("Bu session için zaten çalışan bir analiz var.")
            thread = threading.Thread(
                target=self._worker, args=(session_id, max_jobs, concurrency, retry_errors), daemon=True
            )
            self._active_tasks[session_id] = thread
            thread.start()

    def read_results(self, session_id: str) -> list[dict]:
        session = self.store.get_session(session_id)
        if not session:
            return []
        path = self.store.analysis_csv_path(session_id, session.get("active_platform", "unknown"))
        if not path.exists():
            return []
        try:
            with path.open("r", newline="", encoding="utf-8") as f:
                return list(csv.DictReader(f))
        except Exception:
            return []

    def analyze_cv_ats(self) -> dict:
        api_key = self.settings_store.get_api_key()
        model = self.settings_store.get_model()
        cv_text = self.settings_store.get_cv_text()
        candidate_experience = self.settings_store.get_candidate_experience()

        if not api_key:
            raise RuntimeError("OpenRouter API anahtarı girilmedi.")
        if not model:
            raise RuntimeError("ATS analizi için model seçilmedi.")
        if not cv_text:
            raise RuntimeError("CV yüklenmedi. AI Ayarları panelinden CV yükleyin.")

        client = OpenRouterClient(api_key)
        pricing = self._fetch_pricing(client, model)
        experience_text = self._build_candidate_experience_text(candidate_experience)

        messages = [
            {"role": "system", "content": CV_ATS_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"ADAY CV'Sİ:\n{cv_text.strip()}\n\n"
                    f"ADAY EK BİLGİSİ:\n{experience_text}"
                ),
            },
        ]
        response = client.chat(model, messages)
        choice = response["choices"][0]
        content = choice["message"]["content"]
        usage_data = response.get("usage", {})
        prompt_tokens = int(usage_data.get("prompt_tokens", 0))
        completion_tokens = int(usage_data.get("completion_tokens", 0))

        cost_usd = 0.0
        if pricing:
            cost_usd = (
                float(pricing.get("prompt", 0)) * prompt_tokens
                + float(pricing.get("completion", 0)) * completion_tokens
            )
        self._add_usage("__cv_ats__", prompt_tokens, completion_tokens, cost_usd)

        analysis = self._parse_json(content)
        return {
            "ats_skoru": analysis.get("ats_skoru", ""),
            "ozet": analysis.get("ozet", ""),
            "guclu_yonler": self._coerce_list(analysis.get("guclu_yonler")),
            "iyilestirme_onerileri": self._coerce_list(analysis.get("iyilestirme_onerileri")),
            "model_used": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost_usd": f"{cost_usd:.6f}",
        }

    def _worker(self, session_id: str, max_jobs: int | None, concurrency: int = 1, retry_errors: bool = False) -> None:
        try:
            self._run_analysis(session_id, max_jobs, concurrency, retry_errors)
        except Exception as exc:
            self.store.update_session(
                session_id,
                analysis_status="failed",
                analysis_message=f"Analiz başarısız: {exc}",
            )
        finally:
            with self._task_lock:
                self._active_tasks.pop(session_id, None)

    def _run_analysis(self, session_id: str, max_jobs: int | None, concurrency: int = 1, retry_errors: bool = False) -> None:
        api_key = self.settings_store.get_api_key()
        model = self.settings_store.get_model()
        cv_text = self.settings_store.get_cv_text()
        candidate_experience = self.settings_store.get_candidate_experience()

        if not api_key:
            self.store.update_session(
                session_id, analysis_status="failed",
                analysis_message="OpenRouter API anahtarı girilmedi."
            )
            return
        if not model:
            self.store.update_session(
                session_id, analysis_status="failed",
                analysis_message="Analiz için model seçilmedi."
            )
            return
        if not cv_text:
            self.store.update_session(
                session_id, analysis_status="failed",
                analysis_message="CV yüklenmedi. AI Ayarları panelinden CV yükleyin."
            )
            return

        detail_rows = self.store.read_detail_results(session_id)
        if not detail_rows:
            plain = self.store.read_results(session_id)
            if not plain:
                self.store.update_session(
                    session_id, analysis_status="failed",
                    analysis_message="Analiz edilecek ilan verisi bulunamadı."
                )
                return
            detail_rows = plain

        if max_jobs and max_jobs > 0:
            detail_rows = detail_rows[:max_jobs]

        session = self.store.get_session(session_id)
        platform = session.get("active_platform", "unknown") if session else "unknown"
        analysis_path = self.store.analysis_csv_path(session_id, platform)

        client = OpenRouterClient(api_key)
        pricing = self._fetch_pricing(client, model)
        requested_concurrency = max(1, int(concurrency or 500))
        effective_concurrency = self._effective_concurrency(requested_concurrency)
        concurrency_note = ""
        if effective_concurrency < requested_concurrency:
            concurrency_note = (
                f" Sistem dosya limiti nedeniyle eşzamanlılık {requested_concurrency} yerine "
                f"{effective_concurrency} olarak uygulanıyor."
            )

        total = len(detail_rows)
        target_keys = [self._job_key(row) for row in detail_rows]
        target_key_set = set(target_keys)
        existing_results = self.read_results(session_id)
        existing_by_key: dict[tuple[str, str, str, str, str], dict] = {}
        for row in existing_results:
            key = self._job_key(row)
            if key in target_key_set and key not in existing_by_key:
                existing_by_key[key] = row

        def _is_error_row(row: dict) -> bool:
            return str(row.get("uyumluluk_aciklama", "")).startswith("Hata:")

        if retry_errors:
            results = [existing_by_key[key] for key in target_keys
                       if key in existing_by_key and not _is_error_row(existing_by_key[key])]
            error_keys = {key for key in target_keys
                          if key in existing_by_key and _is_error_row(existing_by_key[key])}
            remaining_jobs = [row for row in detail_rows if self._job_key(row) in error_keys]
            if not remaining_jobs:
                self.store.update_session(
                    session_id,
                    analysis_status="completed",
                    analysis_message="Yeniden denenecek hatalı ilan bulunamadı.",
                    analysis_error_count=0,
                )
                return
            self._write_analysis_csv(analysis_path, results)
            start_message = (
                f"{len(results)}/{total} başarılı korundu. {len(remaining_jobs)} hatalı yeniden işleniyor..."
                f"{concurrency_note}"
            )
        else:
            results = [existing_by_key[key] for key in target_keys if key in existing_by_key]
            remaining_jobs = [row for row in detail_rows if self._job_key(row) not in existing_by_key]
            restart_from_top = bool(detail_rows) and not remaining_jobs

            if restart_from_top:
                results = []
                remaining_jobs = detail_rows
                self._reset_analysis_csv(analysis_path)
                start_message = (
                    f"Önceki analiz tamamlanmıştı. {total} ilan için analiz baştan başlatıldı."
                    f"{concurrency_note}"
                )
            elif results:
                start_message = (
                    f"{len(results)}/{total} ilan zaten analiz edilmiş. Kalanlar işleniyor..."
                    f"{concurrency_note}"
                )
            else:
                self._reset_analysis_csv(analysis_path)
                start_message = f"0/{total} ilan analiz ediliyor...{concurrency_note}"

        self.store.update_session(
            session_id,
            analysis_status="running",
            analysis_message=start_message,
            analysis_results_count=len(results),
            analysis_output_csv=str(analysis_path),
        )

        first_error: str | None = None
        for row in results:
            if not first_error and row.get("uyumluluk_aciklama", "").startswith("Hata:"):
                first_error = row["uyumluluk_aciklama"]

        concurrency = effective_concurrency
        flush_interval = 1 if concurrency <= 8 else min(25, max(5, concurrency // 10))
        write_lock = threading.Lock()
        
        first_error_holder = [first_error]
        completed = [len(results)]

        def _on_complete(row: dict) -> None:
            with write_lock:
                results.append(row)
                completed[0] += 1
                if not first_error_holder[0] and row.get("uyumluluk_aciklama", "").startswith("Hata:"):
                    first_error_holder[0] = row["uyumluluk_aciklama"]
                if completed[0] % flush_interval == 0 or completed[0] == total:
                    self._write_analysis_csv(analysis_path, results)
                    msg = f"{completed[0]}/{total} ilan işlendi..."
                    if first_error_holder[0]:
                        msg += f" | İlk hata: {first_error_holder[0][:120]}"
                    self.store.update_session(
                        session_id,
                        analysis_status="running",
                        analysis_message=msg,
                        analysis_results_count=completed[0],
                    )

        def _process(job: dict) -> dict:
            return self._analyze_single(
                job, session_id, platform, model, client, cv_text, candidate_experience, pricing
            )

        if concurrency <= 1:
            for job in remaining_jobs:
                _on_complete(_process(job))
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
                futures = [executor.submit(_process, job) for job in remaining_jobs]
                for future in concurrent.futures.as_completed(futures):
                    _on_complete(future.result())

        first_error = first_error_holder[0]

        usage = self.get_usage(session_id)
        cost_str = f"${usage['total_cost_usd']:.4f}"
        error_count = sum(1 for r in results if str(r.get("uyumluluk_aciklama", "")).startswith("Hata:"))
        status = "failed" if error_count == len(results) and len(results) > 0 else "completed"
        msg = f"{len(results) - error_count}/{total} başarılı"
        if error_count:
            msg += f", {error_count} hatalı"
        msg += f". Maliyet: {cost_str}"
        if first_error:
            msg += f" | Hata: {first_error[:150]}"
        self.store.update_session(
            session_id,
            analysis_status=status,
            analysis_message=msg,
            analysis_results_count=len(results),
            analysis_error_count=error_count,
            analysis_output_csv=str(analysis_path),
        )

    def _analyze_single(
        self, job: dict, session_id: str, platform: str, model: str,
        client: OpenRouterClient, cv_text: str, candidate_experience: str, pricing: dict | None
    ) -> dict:
        base = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "session_id": session_id,
            "platform": platform,
            "title": job.get("title") or job.get("detail_title") or "",
            "employer": job.get("employer", ""),
            "workplace": job.get("workplace", ""),
            "url": job.get("detail_url") or job.get("detail_source_url") or "",
        }
        try:
            job_text = self._build_job_text(job)
            experience_text = self._build_candidate_experience_text(candidate_experience)
            messages = [
                {"role": "system", "content": ANALYSIS_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"İŞ İLANI:\n{job_text}\n\n"
                        f"ADAY CV'Sİ:\n{cv_text.strip()}\n\n"
                        f"ADAY EK BİLGİSİ:\n{experience_text}"
                    ),
                },
            ]
            response = client.chat(model, messages)
            choice = response["choices"][0]
            content = choice["message"]["content"]
            usage_data = response.get("usage", {})
            prompt_tokens = int(usage_data.get("prompt_tokens", 0))
            completion_tokens = int(usage_data.get("completion_tokens", 0))

            cost_usd = 0.0
            if pricing:
                cost_usd = (
                    float(pricing.get("prompt", 0)) * prompt_tokens
                    + float(pricing.get("completion", 0)) * completion_tokens
                )
            self._add_usage(session_id, prompt_tokens, completion_tokens, cost_usd)

            analysis = self._parse_json(content)
            return {
                **base,
                "uyumluluk_skoru": analysis.get("uyumluluk_skoru", ""),
                "uyumluluk_aciklama": analysis.get("uyumluluk_aciklama", ""),
                "deneyim_suresi_bazli_skor": analysis.get("deneyim_suresi_bazli_skor", ""),
                "deneyim_suresi_bazli_aciklama": analysis.get("deneyim_suresi_bazli_aciklama", ""),
                "kabul_ihtimali": analysis.get("kabul_ihtimali", ""),
                "kabul_aciklama": analysis.get("kabul_aciklama", ""),
                "basvuru_degeri": analysis.get("basvuru_degeri", ""),
                "basvuru_aciklama": analysis.get("basvuru_aciklama", ""),
                "maas_tahmini": analysis.get("maas_tahmini", ""),
                "maas_aciklama": analysis.get("maas_aciklama", ""),
                "eksik_nitelikler": (
                    " | ".join(analysis["eksik_nitelikler"])
                    if isinstance(analysis.get("eksik_nitelikler"), list)
                    else str(analysis.get("eksik_nitelikler", ""))
                ),
                "guclu_yanlar": (
                    " | ".join(analysis["guclu_yanlar"])
                    if isinstance(analysis.get("guclu_yanlar"), list)
                    else str(analysis.get("guclu_yanlar", ""))
                ),
                "oncelik_skoru": analysis.get("oncelik_skoru", ""),
                "kultur_uyumu": analysis.get("kultur_uyumu", ""),
                "kariyer_gelisimi": analysis.get("kariyer_gelisimi", ""),
                "genel_yorum": analysis.get("genel_yorum", ""),
                "model_used": model,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "cost_usd": f"{cost_usd:.6f}",
            }
        except Exception as exc:
            return {
                **base,
                "uyumluluk_skoru": "", "uyumluluk_aciklama": f"Hata: {exc}",
                "deneyim_suresi_bazli_skor": "", "deneyim_suresi_bazli_aciklama": "",
                "kabul_ihtimali": "", "kabul_aciklama": "",
                "basvuru_degeri": "", "basvuru_aciklama": "",
                "maas_tahmini": "", "maas_aciklama": "",
                "eksik_nitelikler": "", "guclu_yanlar": "",
                "oncelik_skoru": "", "kultur_uyumu": "", "kariyer_gelisimi": "",
                "genel_yorum": f"Analiz hatası: {exc}",
                "model_used": model,
                "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": "0.000000",
            }

    def _build_job_text(self, job: dict) -> str:
        parts = []
        if job.get("title"):
            parts.append(f"Pozisyon: {job['title']}")
        if job.get("employer"):
            parts.append(f"İşveren: {job['employer']}")
        if job.get("workplace"):
            parts.append(f"Konum: {job['workplace']}")
        if job.get("detail_title") and job.get("detail_title") != job.get("title"):
            parts.append(f"İlan Başlığı: {job['detail_title']}")
        detail_text = (job.get("detail_text") or "").strip()
        if detail_text:
            parts.append(f"Açıklama:\n{detail_text[:5000]}")
        url = job.get("detail_url") or job.get("detail_source_url") or ""
        if url:
            parts.append(f"URL: {url}")
        return "\n".join(parts) if parts else "Detay bilgisi mevcut değil."

    def _build_candidate_experience_text(self, candidate_experience: str) -> str:
        value = str(candidate_experience or "").strip()
        if not value:
            return "Kullanıcı manuel deneyim süresi belirtmedi."
        return f"Kullanıcının manuel belirttiği toplam deneyim süresi: {value}"

    def _job_key(self, row: dict) -> tuple[str, str, str, str, str]:
        return (
            str(row.get("detail_url") or row.get("detail_source_url") or row.get("url") or "").strip(),
            str(row.get("ilan_no") or "").strip(),
            str(row.get("title") or row.get("detail_title") or "").strip(),
            str(row.get("employer") or "").strip(),
            str(row.get("workplace") or "").strip(),
        )

    def _coerce_list(self, value) -> list[str]:
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        text = str(value or "").strip()
        return [text] if text else []

    def _effective_concurrency(self, requested: int) -> int:
        requested = max(1, int(requested or 1))
        if resource is None:
            return requested
        try:
            soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        except Exception:
            return requested
        if not soft_limit or soft_limit < 0:
            return requested

        reserve_fds = 64
        fds_per_worker = 4
        safe_limit = max(1, (soft_limit - reserve_fds) // fds_per_worker)
        return max(1, min(requested, safe_limit))

    def _parse_json(self, content: str) -> dict:
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            m = re.search(r"\{[\s\S]*\}", content)
            if m:
                try:
                    return json.loads(m.group())
                except Exception:
                    pass
        return {"genel_yorum": content, "hata": "JSON parse edilemedi"}

    def _fetch_pricing(self, client: OpenRouterClient, model_id: str) -> dict | None:
        try:
            models = client.list_models()
            for m in models:
                if m.get("id") == model_id:
                    return m.get("pricing", {})
        except Exception:
            pass
        return None

    def _write_analysis_csv(self, path: Path, rows: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=ANALYSIS_FIELDNAMES, extrasaction="ignore")
            writer.writeheader()
            if rows:
                writer.writerows(rows)

    def _reset_analysis_csv(self, path: Path) -> None:
        self._write_analysis_csv(path, [])
