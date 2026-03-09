from abc import ABC, abstractmethod


class PlatformRunner(ABC):
    name: str

    @abstractmethod
    def prepare_session(self, session_id: str, session: dict) -> None:
        raise NotImplementedError

    @abstractmethod
    def run_session(self, session_id: str, session: dict) -> None:
        raise NotImplementedError

    def supports_detail_collection(self) -> bool:
        return False

    def prepare_detail_collection(self, session_id: str, session: dict) -> None:
        raise NotImplementedError

    def collect_details(self, session_id: str, session: dict) -> None:
        raise NotImplementedError
