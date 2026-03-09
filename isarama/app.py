from .ai_analyzer import AIAnalyzer
from .platforms.iskur import IskurPlatform
from .platforms.kariyer import KariyerPlatform
from .platforms.linkedin import LinkedInPlatform
from .service import JobSearchService
from .settings_store import SettingsStore
from .storage import SessionStore
from .web.server import start_server


def build_service() -> tuple[JobSearchService, SettingsStore, AIAnalyzer]:
    store = SessionStore()
    settings_store = SettingsStore()
    runners = {
        "iskur": IskurPlatform(store),
        "kariyer": KariyerPlatform(store),
        "linkedin": LinkedInPlatform(store),
    }
    ai_analyzer = AIAnalyzer(store, settings_store)
    service = JobSearchService(store, runners, ai_analyzer)
    return service, settings_store, ai_analyzer


def start_application(open_browser: bool = True) -> None:
    service, settings_store, ai_analyzer = build_service()
    start_server(service, settings_store=settings_store, ai_analyzer=ai_analyzer, open_browser=open_browser)
