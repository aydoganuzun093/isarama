import base64
import json
import re
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from ..config import PANEL_HOST, PANEL_PORT, TEMPLATE_DIR
from ..service import JobSearchService


def load_index_html() -> str:
    return (TEMPLATE_DIR / "index.html").read_text(encoding="utf-8")


def build_handler(service: JobSearchService, settings_store=None, ai_analyzer=None):
    class AppHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send_json(self, payload: dict, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, body: str) -> None:
            payload = body.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _read_json(self) -> dict:
            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                content_length = 0

            raw = self.rfile.read(content_length) if content_length > 0 else b"{}"
            if not raw:
                return {}

            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/":
                self._send_html(load_index_html())
                return

            if path == "/api/sessions":
                self._send_json({"sessions": service.list_sessions()})
                return

            if path == "/api/settings":
                if not settings_store:
                    self._send_json({"settings": {}})
                    return
                self._send_json({"settings": settings_store.get_settings()})
                return

            if path == "/api/models":
                self._handle_get_models()
                return

            if path == "/api/key-info":
                self._handle_get_key_info()
                return

            if path == "/api/usage":
                if not ai_analyzer:
                    self._send_json({"usage": {}})
                    return
                self._send_json({"usage": ai_analyzer.get_usage()})
                return

            match = re.fullmatch(r"/api/sessions/([^/]+)", path)
            if match:
                details = service.get_session_details(match.group(1))
                if not details:
                    self._send_json({"error": "Session bulunamadı."}, status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json(details)
                return

            match = re.fullmatch(r"/api/sessions/([^/]+)/analysis", path)
            if match:
                result = service.get_analysis_results(match.group(1))
                if not result:
                    self._send_json({"error": "Session bulunamadı."}, status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json(result)
                return

            self._send_json({"error": "Uç nokta bulunamadı."}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                if path == "/api/sessions":
                    session = service.create_session(self._read_json())
                    self._send_json({"session": session}, status=HTTPStatus.CREATED)
                    return

                if path == "/api/settings":
                    if not settings_store:
                        self._send_json({"error": "Ayarlar modülü başlatılmadı."}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                        return
                    raw = self._read_json()
                    updated = settings_store.update_settings(raw)
                    self._send_json({"settings": updated})
                    return

                if path == "/api/upload-cv":
                    self._handle_upload_cv()
                    return

                if path == "/api/cv-ats":
                    self._handle_cv_ats()
                    return

                match = re.fullmatch(r"/api/sessions/([^/]+)/run", path)
                if match:
                    session = service.start_run(match.group(1))
                    self._send_json({"session": session})
                    return

                match = re.fullmatch(r"/api/sessions/([^/]+)/details/prepare", path)
                if match:
                    session = service.prepare_detail_collection(match.group(1))
                    self._send_json({"session": session})
                    return

                match = re.fullmatch(r"/api/sessions/([^/]+)/details/run", path)
                if match:
                    session = service.start_collect_details(match.group(1))
                    self._send_json({"session": session})
                    return

                match = re.fullmatch(r"/api/sessions/([^/]+)/analysis/clear", path)
                if match:
                    session = service.clear_analysis(match.group(1))
                    self._send_json({"session": session})
                    return

                match = re.fullmatch(r"/api/sessions/([^/]+)/jobs/delete", path)
                if match:
                    session = service.delete_job_record(match.group(1), self._read_json())
                    self._send_json({"session": session})
                    return

                match = re.fullmatch(r"/api/sessions/([^/]+)/analyze", path)
                if match:
                    raw = self._read_json()
                    max_jobs = raw.get("max_jobs")
                    if max_jobs:
                        try:
                            max_jobs = int(max_jobs)
                        except Exception:
                            max_jobs = None
                    concurrency = 500
                    try:
                        concurrency = max(1, min(int(raw.get("concurrency") or 500), 500))
                    except Exception:
                        concurrency = 500
                    retry_errors = bool(raw.get("retry_errors"))
                    session = service.start_analysis(match.group(1), max_jobs, concurrency, retry_errors)
                    self._send_json({"session": session})
                    return

                self._send_json({"error": "Uç nokta bulunamadı."}, status=HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except RuntimeError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except Exception as exc:
                self._send_json({"error": f"Beklenmeyen hata: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                match = re.fullmatch(r"/api/sessions/([^/]+)", path)
                if match:
                    service.delete_session(match.group(1))
                    self._send_json({"message": "Session silindi."})
                    return

                self._send_json({"error": "Uç nokta bulunamadı."}, status=HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except RuntimeError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except Exception as exc:
                self._send_json({"error": f"Beklenmeyen hata: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def _handle_get_key_info(self) -> None:
            if not settings_store:
                self._send_json({"error": "Ayarlar modülü başlatılmadı."}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            api_key = settings_store.get_api_key()
            if not api_key:
                self._send_json({"error": "API anahtarı girilmedi."}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                from ..ai_analyzer import OpenRouterClient
                client = OpenRouterClient(api_key)
                info = client.get_key_info()
                self._send_json({"key_info": info})
            except Exception as exc:
                self._send_json({"error": f"Anahtar bilgisi alınamadı: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def _handle_get_models(self) -> None:
            if not settings_store:
                self._send_json({"models": []})
                return
            api_key = settings_store.get_api_key()
            if not api_key:
                self._send_json({"error": "API anahtarı girilmedi."}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                from ..ai_analyzer import OpenRouterClient
                client = OpenRouterClient(api_key)
                models = client.list_models()
                
                models = [m for m in models if isinstance(m.get("id"), str)]
                models.sort(key=lambda m: m.get("name") or m.get("id") or "")
                self._send_json({"models": models})
            except Exception as exc:
                self._send_json({"error": f"Modeller alınamadı: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def _handle_cv_ats(self) -> None:
            if not ai_analyzer:
                self._send_json({"error": "AI analiz modülü başlatılmadı."}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            try:
                result = ai_analyzer.analyze_cv_ats()
                self._send_json({"result": result})
            except RuntimeError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"error": f"CV ATS analizi alınamadı: {exc}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def _handle_upload_cv(self) -> None:
            if not settings_store:
                self._send_json({"error": "Ayarlar modülü başlatılmadı."}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            raw = self._read_json()
            filename = str(raw.get("filename", "cv.pdf"))
            data_b64 = raw.get("data", "")
            if not data_b64:
                self._send_json({"error": "PDF verisi bulunamadı."}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                pdf_bytes = base64.b64decode(data_b64)
                from ..ai_analyzer import parse_pdf_bytes
                cv_text = parse_pdf_bytes(pdf_bytes)
                settings_store.set_cv(filename, cv_text)
                preview = cv_text[:200].replace("\n", " ")
                self._send_json({
                    "message": f"CV başarıyla yüklendi: {filename} ({len(cv_text)} karakter)",
                    "preview": preview,
                })
            except Exception as exc:
                self._send_json({"error": f"CV yükleme hatası: {exc}"}, status=HTTPStatus.BAD_REQUEST)

    return AppHandler


def start_server(service: JobSearchService, settings_store=None, ai_analyzer=None, open_browser: bool = True) -> None:
    handler = build_handler(service, settings_store, ai_analyzer)
    server = ThreadingHTTPServer((PANEL_HOST, PANEL_PORT), handler)
    panel_url = f"http://{PANEL_HOST}:{PANEL_PORT}"

    print(f"[PANEL] İş arama paneli hazır: {panel_url}")
    print("[PANEL] 1) Panelden yeni session oluşturun.")
    print("[PANEL] 2) Açılan Chrome penceresinde giriş yapın.")
    print("[PANEL] 3) Panelden aramayı başlatın.")

    if open_browser:
        timer = threading.Timer(0.4, lambda: webbrowser.open(panel_url))
        timer.daemon = True
        timer.start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[PANEL] Kapatılıyor...")
    finally:
        server.server_close()
