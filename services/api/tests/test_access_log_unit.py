import logging

from stakeout_api.main import RedactEmails


def access_record(path: str) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", "GET", path, "1.1", 200),
        None,
    )


def test_an_email_in_the_query_string_is_not_logged() -> None:
    record = access_record("/internal/auth/users?email=someone%40example.com&x=1")

    assert RedactEmails().filter(record)
    assert '"GET /internal/auth/users?email=[redacted]&x=1 HTTP/1.1"' in record.getMessage()


def test_other_paths_are_left_alone() -> None:
    record = access_record("/v1/streams/abc/timeline?limit=20")

    RedactEmails().filter(record)

    assert "/v1/streams/abc/timeline?limit=20" in record.getMessage()
