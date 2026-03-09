from pathlib import Path

START_URL = "https://esube.iskur.gov.tr/Istihdam/AcikIsIlanAra.aspx"
DETAIL_BASE = "https://esube.iskur.gov.tr/Istihdam/AcikIsIlanDetay.aspx"

CDP_URL = "http://127.0.0.1:9222"
CDP_HOST = "127.0.0.1"
CDP_PORT = 9222

PANEL_HOST = "127.0.0.1"
PANEL_PORT = 8765

DATA_DIR = Path("job_search_data")
SESSIONS_FILE = DATA_DIR / "sessions.json"

CHROME_MAC_PATH = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CHROME_PROFILE_DIR = Path.home() / ".job-search-automation-chrome"

TEMPLATE_DIR = Path(__file__).resolve().parent / "web" / "templates"

FIELDNAMES = [
    "ts",
    "title",
    "employer",
    "workplace",
    "ilan_no",
    "ilan_no_visible",
    "isyeri_turu",
    "deadline",
    "remaining",
    "detail_url",
]

DETAIL_EXPORT_FIELDNAMES = FIELDNAMES + [
    "detail_source_url",
    "detail_collected_at",
    "detail_title",
    "detail_text",
    "detail_error",
    "detail_fields_json",
    "detail_sections_json",
]
