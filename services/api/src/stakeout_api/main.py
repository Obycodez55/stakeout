import json
import logging
import re

import uvicorn

from stakeout_api.app import create_app
from stakeout_shared.logging import configure_logging
from stakeout_shared.settings import Settings, get_settings

_EMAIL_PARAM = re.compile(r"([?&]email=)[^&]*")


class RedactEmails(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _EMAIL_PARAM.sub(r"\1[redacted]", a) if isinstance(a, str) else a
                for a in record.args
            )
        return True


def main() -> None:
    configure_logging()
    logging.getLogger("uvicorn.access").addFilter(RedactEmails())
    # Live event connections stay open for minutes, so shutdown can't wait for them.
    uvicorn.run(
        create_app(get_settings()),
        host="127.0.0.1",
        port=8000,
        log_config=None,
        timeout_graceful_shutdown=5,
        # an audio chunk is at most 64 KB, and the server buffers a message before reading it
        ws_max_size=128 * 1024,
    )


def print_openapi() -> None:
    # Unvalidated defaults, so the schema can't vary with the machine's .env.
    print(json.dumps(create_app(Settings.model_construct()).openapi(), indent=2))
