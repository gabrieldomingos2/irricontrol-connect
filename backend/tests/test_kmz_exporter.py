import re
import shutil
import uuid
import xml.etree.ElementTree as ET
import zipfile

import pytest

from backend.config import settings
from backend.routers.kmz import ExportPayload, build_kmz_file
from backend.services.kmz_exporter import _fmt_height


@pytest.fixture
def job_id():
    jid = str(uuid.uuid4())
    yield jid
    shutil.rmtree(settings.ARQUIVOS_DIR_PATH / jid, ignore_errors=True)
    shutil.rmtree(settings.IMAGENS_DIR_PATH / jid, ignore_errors=True)


def _export(job_id, **extra):
    payload = ExportPayload(
        job_id=job_id,
        template_id=settings.listar_templates_ids()[0],
        language="pt-br",
        pivos_data=extra.get("pivos", []),
        ciclos_data=extra.get("ciclos", []),
        bombas_data=extra.get("bombas", []),
        repetidoras_data=extra.get("repetidoras", []),
    )
    path, name, omitidas = build_kmz_file(payload)
    try:
        with zipfile.ZipFile(path) as z:
            kml = z.read("doc.kml").decode("utf-8")
    finally:
        path.unlink(missing_ok=True)
    return kml, name, omitidas


def test_kml_valido_com_caractere_de_controle(job_id):
    kml, name, _ = _export(job_id, pivos=[{"nome": "Pivo" + chr(1) + " 1", "lat": -15.0, "lon": -47.0}])
    ET.fromstring(kml.encode("utf-8"))
    assert chr(1) not in kml and "Pivo 1" in kml
    assert name.endswith(".kmz")


def test_anel_do_ciclo_fechado(job_id):
    ciclo = {"nome_original_circulo": "Ciclo Pivo 1",
             "coordenadas": [[-15.0, -47.0], [-15.001, -47.0], [-15.001, -47.001]]}
    kml, _, _ = _export(job_id, ciclos=[ciclo])
    rings = [r.split() for r in re.findall(r"<coordinates>(.*?)</coordinates>", kml, re.S) if len(r.split()) > 2]
    assert rings and all(r[0] == r[-1] for r in rings)


def test_setorial_com_raio_vazio_nao_derruba_export(job_id):
    pivo = {"nome": "Setor", "lat": -15.0, "lon": -47.0, "tipo": "setorial",
            "raio": None, "angulo_central": 0, "abertura_arco": 90}
    kml, _, _ = _export(job_id, pivos=[pivo])
    ET.fromstring(kml.encode("utf-8"))


def test_repetidora_sem_imagem_e_reportada(job_id):
    _, _, omitidas = _export(job_id, repetidoras=[{"nome": "Rep X", "imagem": "nao_existe.png"}])
    assert omitidas == ["Rep X"]


@pytest.mark.parametrize("valor,esperado", [(None, "N/A"), ("", "N/A"), (12, "12m"), (12.5, "12.5m"), ("15", "15m")])
def test_fmt_height(valor, esperado):
    assert _fmt_height(valor) == esperado
