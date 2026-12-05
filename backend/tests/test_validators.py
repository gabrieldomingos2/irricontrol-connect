import pytest
from fastapi import HTTPException
from starlette.requests import Request

from backend.routers.validators import client_ip, ensure_valid_job_id, safe_filename


def test_job_id_aceita_uuid():
    jid = "4d939707-5e1b-41e4-8581-dc327050c991"
    assert ensure_valid_job_id(jid) == jid


@pytest.mark.parametrize("jid", ["", "..", "../etc", "abc", "4d939707-5e1b-41e4-8581-dc327050c991/.."])
def test_job_id_recusa_invalidos(jid):
    with pytest.raises(HTTPException):
        ensure_valid_job_id(jid)


@pytest.mark.parametrize(
    "entrada,esperado",
    [
        ("img.png", "img.png"),
        ("/static/imagens/job/img.png?v=3", "img.png"),
        ("../../etc/passwd", "passwd"),
        ("", None),
        (None, None),
    ],
)
def test_safe_filename(entrada, esperado):
    assert safe_filename(entrada) == esperado


def _request(headers=None, host="10.0.0.1"):
    scope = {
        "type": "http",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": (host, 1234),
    }
    return Request(scope)


def test_client_ip_usa_ultimo_do_forwarded_for():
    # O primeiro valor é forjável pelo cliente; o último é o do proxy confiável.
    req = _request({"X-Forwarded-For": "1.1.1.1, 2.2.2.2, 3.3.3.3"})
    assert client_ip(req) == "3.3.3.3"


def test_client_ip_sem_header_usa_conexao():
    assert client_ip(_request(host="9.9.9.9")) == "9.9.9.9"
