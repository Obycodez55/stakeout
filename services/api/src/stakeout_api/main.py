import uvicorn

from stakeout_api.app import create_app
from stakeout_shared.logging import configure_logging
from stakeout_shared.settings import get_settings


def main() -> None:
    configure_logging()
    # Live event connections stay open for minutes, so shutdown can't wait for them.
    uvicorn.run(
        create_app(get_settings()),
        host="127.0.0.1",
        port=8000,
        log_config=None,
        timeout_graceful_shutdown=5,
    )
