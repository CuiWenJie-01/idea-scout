import logging
from datetime import date

from .config import PROJECT_ROOT


def configure_logging(level: str) -> None:
    logs = PROJECT_ROOT / "logs"
    logs.mkdir(exist_ok=True)
    logging.basicConfig(
        level=level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(
                logs / f"run-{date.today():%Y%m%d}.log", encoding="utf-8"
            ),
        ],
    )
    # Bot API 的请求路径含 token。
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
