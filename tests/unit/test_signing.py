import pytest

from app import signing

BODY = b'{"id":"evt_1","data":{"body":"hi"}}'


def test_valid_signature_passes():
    sig = signing.sign("s3cret", 1_700_000_000, BODY)
    signing.verify("s3cret", "1700000000", sig, BODY, tolerance_s=300, now=1_700_000_100)


@pytest.mark.parametrize(
    "ts,sig,err",
    [
        (None, "sha256=x", "missing"),
        ("abc", "sha256=x", "bad timestamp"),
        ("1700000000", "sha256=deadbeef", "mismatch"),
    ],
)
def test_rejects_bad_headers(ts, sig, err):
    with pytest.raises(signing.SignatureError, match=err):
        signing.verify("s3cret", ts, sig, BODY, tolerance_s=300, now=1_700_000_000)


def test_rejects_replay_outside_window():
    sig = signing.sign("s3cret", 1_700_000_000, BODY)
    with pytest.raises(signing.SignatureError, match="tolerance"):
        signing.verify("s3cret", "1700000000", sig, BODY, tolerance_s=300, now=1_700_000_301)


def test_body_tamper_detected():
    sig = signing.sign("s3cret", 1_700_000_000, BODY)
    with pytest.raises(signing.SignatureError):
        signing.verify("s3cret", "1700000000", sig, BODY + b" ", tolerance_s=300, now=1_700_000_000)


def test_wrong_secret_detected():
    sig = signing.sign("other", 1_700_000_000, BODY)
    with pytest.raises(signing.SignatureError):
        signing.verify("s3cret", "1700000000", sig, BODY, tolerance_s=300, now=1_700_000_000)
