# backend/routers/kmz.py

from __future__ import annotations

import re
import json
import logging
import threading
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional

import simplekml
from fastapi import (
    APIRouter,
    UploadFile,
    File,
    HTTPException,
    BackgroundTasks,
    Form,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel

from backend.config import settings
from backend.services import kmz_parser, kmz_exporter
from backend.routers.simulation import _build_served_url, _resolve_overlay_path
from backend.services.i18n_service import i18n_service
from backend.exceptions import FileParseError
from backend.routers.validators import ensure_valid_job_id, safe_filename

logger = logging.getLogger("irricontrol")

router = APIRouter(
    prefix="/kmz",
    tags=["KMZ Operations"],
)

# ---------------------------------------------------------------------------
# Configs de segurança/robustez
# ---------------------------------------------------------------------------
MAX_UPLOAD_MB: int = 50
CHUNK_SIZE: int = 1024 * 1024  # 1MB por chunk
ALLOWED_EXTS: set[str] = {".kmz", ".kml"}
ALLOWED_CTYPES: set[str] = {
    "application/vnd.google-earth.kmz",
    "application/vnd.google-earth.kml+xml",
    "application/octet-stream",
    "application/xml",
    "text/xml",
}
DEBUG: bool = bool(getattr(settings, "DEBUG", False))


# ---------------------------------------------------------------------------
# utils
# ---------------------------------------------------------------------------
def _ensure_dir(p: Path) -> None:
    """Cria diretório se não existir, ou lança HTTPException se falhar."""
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        logger.error("Failed to create directory '%s': %s", p, e, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Falha ao criar diretório '{p}': {type(e).__name__} - {str(e)}",
        )


async def _save_upload_stream(upload: UploadFile, dst: Path, max_mb: int) -> int:
    """
    Salva UploadFile em streaming, respeitando limite de tamanho.
    """
    total = 0
    _ensure_dir(dst.parent)
    try:
        upload.file.seek(0)
    except Exception:
        pass

    try:
        with open(dst, "wb") as f:
            while True:
                chunk = await upload.read(CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_mb * 1024 * 1024:
                    try:
                        f.close()
                    finally:
                        dst.unlink(missing_ok=True)
                    raise HTTPException(status_code=413, detail=f"Arquivo excede {max_mb}MB")
                await run_in_threadpool(f.write, chunk)  # disco fora do event loop
    finally:
        await upload.close()
    return total


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@router.post("/iniciar_job_vazio")
async def iniciar_job_vazio_endpoint() -> Dict[str, str]:
    """
    Devolve um job_id novo. Não cria nada em disco: as pastas do job nascem
    sozinhas na primeira simulação/exportação. Antes cada abertura do app
    criava duas pastas e um parsed_data.json que nenhum código lia.
    """
    job_id = str(uuid.uuid4())
    logger.info("New empty job started with ID: %s", job_id)
    return {"job_id": job_id}


class ExportPayload(BaseModel):
    job_id: str
    template_id: str
    language: str = "pt-br"
    antena_principal_data: Optional[Dict[str, Any]] = None
    imagem: Optional[str] = None
    bounds_file: Optional[str] = None
    pivos_data: List[Dict[str, Any]]
    ciclos_data: List[Dict[str, Any]]
    bombas_data: List[Dict[str, Any]]
    repetidoras_data: List[Dict[str, Any]]
    document_name: Optional[str] = None  # nome escolhido pelo usuário ao salvar (aparece no Google Earth)


def _sanitize_document_name(raw: Optional[str]) -> Optional[str]:
    """Limpa o nome vindo do front (remove extensão .kmz/.kml, caracteres de controle e espaços extras)."""
    if not raw:
        return None
    name = re.sub(r"\.(kmz|kml)$", "", str(raw).strip(), flags=re.IGNORECASE)
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    return name[:150] or None


@router.post("/processar")
async def processar_kmz_endpoint(
    file: UploadFile = File(...), language: str = Form("pt-br")
) -> Dict[str, Any]:
    """Processa upload de KMZ/KML, parseia dados e retorna JSON com entidades."""
    # Valida ANTES de criar qualquer pasta (arquivo recusado deixava pasta órfã).
    nome_seguro = Path(str(file.filename or "").replace("\\", "/")).name
    ext = Path(nome_seguro).suffix.lower()
    if not nome_seguro or ext not in ALLOWED_EXTS:
        raise HTTPException(status_code=400, detail="Arquivo deve ser .kmz ou .kml")

    job_id = str(uuid.uuid4())
    logger.info(
        "New GIS file processing job (%s) started with ID: %s for language: '%s'",
        nome_seguro,
        job_id,
        language,
    )

    job_input_dir = settings.ARQUIVOS_DIR_PATH / job_id
    _ensure_dir(job_input_dir)
    input_file_path = job_input_dir / nome_seguro

    ctype = (file.content_type or "").lower()
    if ctype and ctype not in ALLOWED_CTYPES:
        logger.warning("Content-Type inesperado para %s: %s", nome_seguro, ctype)

    try:
        total_bytes = await _save_upload_stream(file, input_file_path, MAX_UPLOAD_MB)
        logger.info(
            "  -> Arquivo de entrada salvo em: %s (%0.2f MB)",
            input_file_path,
            total_bytes / (1024 * 1024),
        )

        # O KML é lido UMA vez e a mesma árvore serve para as entidades e
        # para as coberturas (antes era lido duas vezes inteiro na memória).
        kml_root = await run_in_threadpool(kmz_parser.load_kml_root, str(input_file_path))
        antenas, pivos, ciclos, bombas = await run_in_threadpool(
            kmz_parser.parse_gis_root, kml_root, language
        )

        # KMZ exportado pelo app: traz de volta as coberturas (PNG verdes).
        # Uma falha aqui nunca derruba o import: o KMZ abre sem elas.
        coberturas: List[Dict[str, Any]] = []
        try:
            coberturas = await run_in_threadpool(
                kmz_parser.extract_coverage_overlays,
                str(input_file_path), str(settings.IMAGENS_DIR_PATH / job_id), kml_root,
            )
            for cob in coberturas:
                cob["imagem_salva"] = _build_served_url(job_id, cob["imagem_filename"])
        except Exception as cov_err:
            logger.warning("Coverage overlays not restored (job: %s): %s", job_id, cov_err)
            coberturas = []

        parsed_content = {
            "antenas": antenas, "pivos": pivos, "ciclos": ciclos, "bombas": bombas,
            "coberturas": coberturas,
        }
        return {"job_id": job_id, **parsed_content}

    except FileParseError as e:
        logger.error("File parse error (job: %s): %s", job_id, e, exc_info=True)
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Internal error in /kmz/processar (job: %s): %s", job_id, e, exc_info=True)
        if DEBUG:
            raise HTTPException(
                status_code=500,
                detail=f"Erro interno ao processar o arquivo: {type(e).__name__} - {str(e)}",
            )
        raise HTTPException(status_code=500, detail="Erro interno ao processar o arquivo.")
    finally:
        # O arquivo enviado só serve para o parse: antes ficava no disco até a
        # limpeza de 30 dias (dados do cliente guardados sem necessidade).
        input_file_path.unlink(missing_ok=True)


# simplekml numera os elementos com contadores globais de classe: duas
# exportações em paralelo (threadpool) podiam gerar ids repetidos no KML.
_SIMPLEKML_LOCK = threading.Lock()

# Caracteres de controle são inválidos em XML 1.0: um nome colado com eles
# derrubava a exportação (o simplekml passa o XML pelo minidom, que recusa).
_XML_INVALID_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _strip_xml_invalid(value: Any) -> Any:
    """Remove caracteres de controle de todas as strings (dicts/listas aninhados)."""
    if isinstance(value, str):
        return _XML_INVALID_CHARS.sub("", value)
    if isinstance(value, dict):
        return {k: _strip_xml_invalid(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_xml_invalid(v) for v in value]
    return value


def build_kmz_file(payload: ExportPayload) -> tuple[Path, str, list[str]]:
    """
    Constrói o arquivo KMZ a partir do payload de exportação e devolve
    (caminho_do_arquivo, nome_do_arquivo, coberturas_omitidas). Função
    síncrona, reutilizada pelo `/kmz/exportar` e pelo bundle PDF+KMZ.
    """
    job_id = ensure_valid_job_id(payload.job_id)
    payload = payload.model_copy(update={
        field: _strip_xml_invalid(getattr(payload, field))
        for field in ("antena_principal_data", "pivos_data", "ciclos_data",
                      "bombas_data", "repetidoras_data", "document_name")
    })
    job_input_dir = settings.ARQUIVOS_DIR_PATH / job_id
    job_images_dir = settings.IMAGENS_DIR_PATH / job_id
    _ensure_dir(job_input_dir)
    _ensure_dir(job_images_dir)

    bounds_principal_data: Optional[Dict[str, Any]] = None

    # Nomes de arquivo vindos do cliente viram SÓ o nome (sem pasta, sem "?v=").
    # O mesmo nome limpo é usado na checagem e na montagem do KMZ.
    imagem_principal = safe_filename(payload.imagem)
    bounds_principal = safe_filename(payload.bounds_file)
    repetidoras_data: List[Dict[str, Any]] = []
    for rep in payload.repetidoras_data:
        rep_limpa = dict(rep)
        rep_limpa["imagem"] = safe_filename(rep.get("imagem"))
        repetidoras_data.append(rep_limpa)

    # Imagens que sumiram da pasta do job (reinício/limpeza) voltam do cache
    # da CloudRF, como no reevaluate. Antes a antena principal dava 404 e a
    # repetidora era omitida do KMZ sem aviso.
    if imagem_principal:
        _resolve_overlay_path(imagem_principal, job_id)
    for rep in repetidoras_data:
        rep.get("imagem") and _resolve_overlay_path(rep["imagem"], job_id)
    omitidas = [
        str(rep.get("nome") or rep["imagem"])
        for rep in repetidoras_data
        if rep.get("imagem") and not (
            (job_images_dir / rep["imagem"]).is_file()
            and (job_images_dir / rep["imagem"]).with_suffix(".json").is_file()
        )
    ]
    omitidas and logger.warning("KMZ export (job %s): coberturas omitidas: %s", job_id, omitidas)

    if payload.antena_principal_data and imagem_principal and bounds_principal:
        logger.info(" -> Antena principal detectada no payload. Verificando arquivos...")
        caminho_imagem_principal = job_images_dir / imagem_principal
        caminho_bounds_principal = job_images_dir / bounds_principal
        if not caminho_imagem_principal.exists() or not caminho_bounds_principal.exists():
            raise HTTPException(status_code=404, detail=f"Arquivos da antena principal não encontrados para o job '{payload.job_id}'.")

        with open(caminho_bounds_principal, "r", encoding="utf-8") as f:
            bounds_principal_data = json.load(f).get("bounds")
    else:
        logger.info(" -> Nenhuma antena principal no payload. Exportando sem ela.")

    selected_template = settings.obter_template(payload.template_id)

    t = i18n_service.get_translator(payload.language)
    nome_documento = _sanitize_document_name(payload.document_name) or t("kml.main_name")
    _SIMPLEKML_LOCK.acquire()
    try:
        return _build_kmz_locked(payload, job_input_dir, job_images_dir, imagem_principal,
                                 bounds_principal_data, repetidoras_data, selected_template,
                                 t, nome_documento, omitidas)
    finally:
        _SIMPLEKML_LOCK.release()


def _build_kmz_locked(payload, job_input_dir, job_images_dir, imagem_principal,
                      bounds_principal_data, repetidoras_data, selected_template,
                      t, nome_documento, omitidas) -> tuple[Path, str, list[str]]:
    kml = simplekml.Kml(name=nome_documento)

    # Sufixo único no disco: duas exportações no mesmo segundo não se atropelam.
    unico = uuid.uuid4().hex[:8]
    caminho_kml_temp = job_input_dir / f"estudo_temp_{unico}.kml"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename_prefix = t("kml.filename_prefix")
    nome_kmz_final = f"{filename_prefix}-{timestamp}.kmz"  # nome que o usuário baixa
    caminho_kmz_final = job_input_dir / f"{filename_prefix}-{timestamp}-{unico}.kmz"

    arquivos_de_imagem_para_kmz = kmz_exporter.build_kml_document_and_get_image_list(
        doc=kml.document, lang=payload.language,
        antena_data=payload.antena_principal_data,
        pivos_data=payload.pivos_data, ciclos_data=payload.ciclos_data,
        bombas_data=payload.bombas_data,
        imagem_principal_nome_relativo=imagem_principal,
        bounds_principal_data=bounds_principal_data,
        generated_images_dir=job_images_dir,
        selected_template=selected_template,
        repetidoras_selecionadas_data=repetidoras_data,
    )

    try:
        kml.save(str(caminho_kml_temp))
        logger.info("  -> Criando KMZ final: %s", caminho_kmz_final)
        with zipfile.ZipFile(str(caminho_kmz_final), "w", zipfile.ZIP_DEFLATED) as kmz_zip:
            kmz_zip.write(str(caminho_kml_temp), "doc.kml")
            added_to_zip: set[str] = set()
            for src_path, dest_name in arquivos_de_imagem_para_kmz:
                if dest_name in added_to_zip:
                    continue
                if Path(src_path).exists():
                    kmz_zip.write(str(src_path), dest_name)
                    added_to_zip.add(dest_name)
                else:
                    logger.warning("      -> Image '%s' not found, not added to KMZ.", src_path)
    except Exception:
        caminho_kmz_final.unlink(missing_ok=True)
        raise
    finally:
        caminho_kml_temp.unlink(missing_ok=True)
    return caminho_kmz_final, nome_kmz_final, omitidas


@router.post("/exportar")
async def exportar_kmz_endpoint(payload: ExportPayload, background_tasks: BackgroundTasks):
    """Exporta os dados parseados em um KMZ pronto para Google Earth."""
    logger.info("Starting KMZ export for job: %s in language: '%s'", payload.job_id, payload.language)

    try:
        caminho_kmz_final, nome_kmz_final, omitidas = await run_in_threadpool(build_kmz_file, payload)

        logger.info("  -> Exportação KMZ concluída.")
        # Apaga o KMZ do disco depois de enviado (antes ficava até a limpeza de 30 dias).
        background_tasks.add_task(caminho_kmz_final.unlink, missing_ok=True)

        return FileResponse(
            str(caminho_kmz_final),
            media_type="application/vnd.google-earth.kmz",
            filename=nome_kmz_final,
            background=background_tasks,
            # Quantas coberturas de repetidora ficaram de fora (o front avisa).
            headers={"X-Kmz-Omitted": str(len(omitidas))},
        )

    except FileNotFoundError as fnfe:
        logger.error("File not found during export (job: %s): %s", payload.job_id, fnfe, exc_info=True)
        raise HTTPException(status_code=404, detail=f"Arquivo necessário não encontrado: {str(fnfe)}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Internal error in /kmz/exportar (job: %s): %s", payload.job_id, e, exc_info=True)
        if DEBUG:
            raise HTTPException(status_code=500, detail=f"Erro ao exportar KMZ: {type(e).__name__} - {str(e)}")
        raise HTTPException(status_code=500, detail="Erro interno ao exportar KMZ.")


@router.get("/icone-torre")
async def get_icone_torre():
    """Serve o ícone da torre (cloudrf.png) se existir, senão 404."""
    caminho_icone = settings.IMAGENS_DIR_PATH / "cloudrf.png"
    if caminho_icone.is_file():
        return FileResponse(str(caminho_icone), media_type="image/png")
    logger.warning("Ícone da torre não encontrado no caminho base: %s", caminho_icone)
    raise HTTPException(status_code=404, detail="Ícone 'cloudrf.png' não encontrado.")