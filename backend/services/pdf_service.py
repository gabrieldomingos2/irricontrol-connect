# backend/services/pdf_service.py
# PDF report generator using fpdf2. Produces a styled A4 report for a signal study.

from __future__ import annotations

import base64
import binascii
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple

from fpdf import FPDF, XPos, YPos
from PIL import Image

from backend.config import settings
from backend.exceptions import PDFGenerationError
from backend.services.i18n_service import i18n_service
from backend.services.kmz_exporter import _get_formatted_entity_name_for_backend
from backend.services.kmz_parser import eh_spoti_nome

logger = logging.getLogger("irricontrol")

# ---------------------------------------------------------------------------
# Colour palette
# ---------------------------------------------------------------------------
# Cores da identidade Irricontrol Connect (mesmas do frontend).
COLOR_PRIMARY = (34, 197, 94)        # verde Irricontrol  #22c55e
COLOR_PRIMARY_DARK = (31, 169, 87)   # verde escuro       #1fa957 (texto sobre branco)
COLOR_SECONDARY = (6, 11, 16)        # grafite do app     #060B10
COLOR_TEXT_DARK = (45, 52, 48)
COLOR_TEXT_MUTED = (95, 106, 100)    # #5F6A64
COLOR_TEXT_LIGHT = (255, 255, 255)
COLOR_ROW_ALT = (240, 253, 244)      # verde bem claro p/ linhas alternadas
COLOR_BORDER = (214, 222, 217)
COLOR_OK = (21, 128, 61)
COLOR_FAIL = (220, 38, 38)

# Fuso padrão quando o navegador não informar o dele.
DEFAULT_TZ_OFFSET_MINUTES = 180  # America/Sao_Paulo (UTC-3), no formato do JS getTimezoneOffset()


def client_now(tz_offset_minutes: Optional[int] = None) -> datetime:
    """Data/hora local do PC do usuário.

    ``tz_offset_minutes`` vem do ``new Date().getTimezoneOffset()`` do navegador
    (ex.: 180 no Brasil, UTC-3). Sem ele, usa o horário de Brasília.
    O servidor roda em UTC, por isso datetime.now() saía 3h adiantado.
    """
    try:
        offset = int(tz_offset_minutes) if tz_offset_minutes is not None else DEFAULT_TZ_OFFSET_MINUTES
    except (TypeError, ValueError):
        offset = DEFAULT_TZ_OFFSET_MINUTES
    if not -14 * 60 <= offset <= 14 * 60:
        offset = DEFAULT_TZ_OFFSET_MINUTES
    return datetime.now(timezone.utc) - timedelta(minutes=offset)


# ---------------------------------------------------------------------------
# Formatting helper
# ---------------------------------------------------------------------------

def _fmt_coord(val: Optional[float], ndigits: int = 5) -> str:
    try:
        return f"{float(val):.{ndigits}f}"
    except (ValueError, TypeError):
        return "N/A"


# ---------------------------------------------------------------------------
# PDF report generator
# ---------------------------------------------------------------------------

class _ReportPDF(FPDF):
    """FPDF com rodapé automático em TODAS as páginas (antes só a última tinha)."""

    footer_font_family: str = "Helvetica"
    footer_label: str = ""

    def footer(self) -> None:  # chamado pelo fpdf2 ao fechar cada página
        self.set_draw_color(*COLOR_PRIMARY)
        self.set_line_width(0.6)
        self.line(self.l_margin, self.h - 14, self.w - self.r_margin, self.h - 14)
        self.set_y(-13)
        self.set_font(self.footer_font_family, size=8)
        self.set_text_color(*COLOR_TEXT_MUTED)
        self.cell(0, 8, f"{self.footer_label}  |  Irricontrol Connect", align="L")
        self.set_x(self.l_margin)
        self.cell(0, 8, f"{self.page_no()}/{{nb}}", align="R")


class PDFReportGenerator:
    """Generates a styled PDF report with robust error handling."""

    def __init__(self, lang: str = "pt-br", tz_offset_minutes: Optional[int] = None) -> None:
        self.t = i18n_service.get_translator(lang)
        self.report_datetime = client_now(tz_offset_minutes)
        try:
            self.pdf = _ReportPDF(orientation="P", unit="mm", format="A4")
            self.font_family: str = "Helvetica"
            self.has_unicode: bool = False
            self.setup_pdf()
        except Exception as e:
            logger.error("Critical failure initialising FPDF: %s", e, exc_info=True)
            raise PDFGenerationError(f"Could not initialise the PDF engine: {e}")

    # ---------------------------------------------------------------------------
    # PDF infrastructure
    # ---------------------------------------------------------------------------

    def setup_pdf(self) -> None:
        self.pdf.set_auto_page_break(auto=True, margin=15)
        self.pdf.alias_nb_pages()

        fonts_dir = getattr(settings, "FONTS_DIR", None)
        fonts_path = Path(str(fonts_dir)) if fonts_dir else Path(__file__).resolve().parent / "fonts"

        try:
            fonts_path.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise PDFGenerationError(f"Could not create fonts directory at '{fonts_path}': {e}")

        try:
            self.pdf.add_font("FreeSans", "", str(fonts_path / "FreeSans.ttf"))
            self.pdf.add_font("FreeSans", "B", str(fonts_path / "FreeSansBold.ttf"))
            self.pdf.add_font("FreeSans", "I", str(fonts_path / "FreeSansOblique.ttf"))
            self.pdf.add_font("FreeSans", "BI", str(fonts_path / "FreeSansBoldOblique.ttf"))
            self.font_family = "FreeSans"
            self.has_unicode = True
        except Exception as e:
            logger.warning("FreeSans font unavailable (%s). Falling back to Helvetica.", e)
            self.font_family = "Helvetica"
            self.has_unicode = False

        self.pdf.footer_font_family = self.font_family
        self.pdf.footer_label = self.t("ui.labels.powered_by")
        # A 1ª página só é criada DEPOIS de escolher a fonte (o rodapé usa ela).
        self.pdf.add_page()
        self._font(size=10)

    def _font(self, size: int = 10, style: str = "") -> None:
        """Centralises font selection to avoid scattered error handling."""
        try:
            self.pdf.set_font(self.font_family, style=style, size=size)
        except Exception as e:
            logger.error("Critical error setting font '%s': %s", self.font_family, e, exc_info=True)
            raise PDFGenerationError(f"Unrecoverable failure setting PDF font: {e}")

    # ---------------------------------------------------------------------------
    # Page components
    # ---------------------------------------------------------------------------

    def add_header(self) -> None:
        logo_paths = [
            settings.IMAGENS_DIR_PATH / "irricontrol-connect-logo.png",
            settings.IMAGENS_DIR_PATH / "logo-irricontrol.png",
            settings.IMAGENS_DIR_PATH / "IRRICONTROL.png",
        ]
        logo_path = next((p for p in logo_paths if p.is_file()), None)

        header_h = 28
        self.pdf.set_fill_color(*COLOR_SECONDARY)
        self.pdf.rect(0, 0, self.pdf.w, header_h, "F")
        # Faixa verde da marca embaixo do cabeçalho.
        self.pdf.set_fill_color(*COLOR_PRIMARY)
        self.pdf.rect(0, header_h, self.pdf.w, 1.5, "F")

        if logo_path:
            try:
                self.pdf.image(str(logo_path), x=10, y=7, w=78)
            except Exception as e:
                logger.warning("Failed to insert logo into PDF '%s': %s", logo_path, e)
        else:
            self._font(style="B", size=16)
            self.pdf.set_text_color(*COLOR_PRIMARY)
            self.pdf.set_xy(10, 7)
            self.pdf.cell(80, 10, "IRRICONTROL CONNECT", align="L")

        self._font(size=10)
        self.pdf.set_text_color(200, 205, 202)
        self.pdf.set_xy(10, 18)
        self.pdf.cell(0, 6, self.t("ui.labels.pdf_report_title"), align="L")

        report_date = self.report_datetime.strftime("%d/%m/%Y %H:%M")
        right_x = self.pdf.w - 70
        self._font(size=8)
        self.pdf.set_text_color(160, 168, 164)
        self.pdf.set_xy(right_x, 9)
        self.pdf.cell(60, 5, self.t("ui.labels.report_date").rstrip(" :"), align="R")
        self._font(style="B", size=11)
        self.pdf.set_text_color(*COLOR_TEXT_LIGHT)
        self.pdf.set_xy(right_x, 14)
        self.pdf.cell(60, 6, report_date, align="R")

        self.pdf.set_y(header_h + 6)
        self.pdf.set_text_color(*COLOR_TEXT_DARK)

    def add_section_title(self, title: str) -> None:
        title = str(title).rstrip().rstrip(":")
        self.pdf.ln(4)
        # Barrinha verde à esquerda do título.
        y = self.pdf.get_y()
        self.pdf.set_fill_color(*COLOR_PRIMARY)
        self.pdf.rect(self.pdf.l_margin, y + 1.5, 1.4, 5, "F")
        self.pdf.set_x(self.pdf.l_margin + 3.5)
        self._font(style="B", size=12)
        self.pdf.set_text_color(*COLOR_SECONDARY)
        self.pdf.cell(0, 8, title, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.pdf.set_text_color(*COLOR_TEXT_DARK)
        self.pdf.ln(1)

    def add_text_line(self, label: str, value: Any) -> None:
        self._font(size=10)
        self.pdf.set_text_color(*COLOR_TEXT_MUTED)
        self.pdf.cell(40, 6, str(label), align="L")
        self._font(style="B", size=10)
        self.pdf.set_text_color(*COLOR_TEXT_DARK)
        self.pdf.cell(0, 6, str(value), align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    def _table_header(self, col_widths: List[float]) -> None:
        self._font(style="B", size=9)
        self.pdf.set_fill_color(*COLOR_SECONDARY)
        self.pdf.set_draw_color(*COLOR_SECONDARY)
        self.pdf.set_text_color(*COLOR_TEXT_LIGHT)
        headers = [
            self.t("ui.labels.name"),
            self.t("ui.labels.coordinates"),
            self.t("ui.labels.status"),
            self.t("ui.labels.height_short"),
        ]
        for width, text in zip(col_widths, headers):
            self.pdf.cell(width, 7, text, border=1, align="C", fill=True)
        self.pdf.ln(7)
        self.pdf.set_draw_color(*COLOR_BORDER)

    def _format_row(
        self,
        item: Dict[str, Any],
        *,
        is_main_antenna_table: bool = False,
        is_central_table: bool = False,
        title_label: str = "",
    ) -> Tuple[str, str, Tuple[int, int, int], str, str]:
        name = str(item.get("nome", "N/A"))
        if item.get("type") == "pivo":
            match = re.search(r"(\d+)$", str(item.get("nome", "")))
            pivo_num = match.group(1) if match else ""
            name = f"{self.t('entity_names.pivot')} {pivo_num}".strip()
        elif item.get("type") == "bomba":
            # Mantém o nome do app ("Irripump 02", "SPOTi 01").
            name = str(item.get("nome") or "").strip() or self.t("entity_names.irripump")
        elif is_main_antenna_table:
            name = _get_formatted_entity_name_for_backend(item, True, self.t, for_pdf=True)
        elif is_central_table:
            name = _get_formatted_entity_name_for_backend(item, False, self.t, for_pdf=True)
        elif title_label == self.t("ui.labels.repeaters"):
            name = _get_formatted_entity_name_for_backend(
                item, bool(item.get("is_main_antenna")), self.t, for_pdf=True
            )

        coords = f"Lat: {_fmt_coord(item.get('lat'))}, Lon: {_fmt_coord(item.get('lon'))}"

        if is_central_table or title_label == self.t("ui.labels.repeaters"):
            status_text = "*"
            status_color = COLOR_TEXT_MUTED
        else:
            fora = bool(item.get("fora", True))
            status_text = self.t("tooltips.out_of_signal") if fora else self.t("tooltips.in_signal")
            status_color = COLOR_FAIL if fora else COLOR_OK

        altura_para_exibir = item.get("altura")
        if altura_para_exibir is None:
            altura_para_exibir = item.get("altura_receiver", "N/A")
        altura_str = (
            f"{altura_para_exibir}m"
            if isinstance(altura_para_exibir, (int, float))
            else str(altura_para_exibir)
        )

        return name, coords, status_color, status_text, altura_str

    def add_equipment_table(
        self,
        title: str,
        data: List[Dict[str, Any]],
        *,
        is_main_antenna_table: bool = False,
        is_central_table: bool = False,
    ) -> None:
        if not data:
            return
        self.add_section_title(title)
        total_w = self.pdf.w - self.pdf.l_margin - self.pdf.r_margin
        col_widths = [total_w * 0.25, total_w * 0.40, total_w * 0.20, total_w * 0.15]
        self._table_header(col_widths)
        self._font(size=8)
        self.pdf.set_fill_color(*COLOR_ROW_ALT)
        fill = False
        for item in data:
            name, coords, status_color, status_text, altura_str = self._format_row(
                item,
                is_main_antenna_table=is_main_antenna_table,
                is_central_table=is_central_table,
                title_label=title,
            )
            self.pdf.set_text_color(*COLOR_TEXT_DARK)
            self.pdf.cell(col_widths[0], 7, name, border=1, align="L", fill=fill)
            self.pdf.cell(col_widths[1], 7, coords, border=1, align="L", fill=fill)
            self.pdf.set_text_color(*status_color)
            self._font(style="B", size=8)
            self.pdf.cell(col_widths[2], 7, status_text, border=1, align="C", fill=fill)
            self._font(size=8)
            self.pdf.set_text_color(*COLOR_TEXT_DARK)
            self.pdf.cell(col_widths[3], 7, altura_str, border=1, align="C", fill=fill, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            fill = not fill
        self.pdf.ln(3)

    # ---------------------------------------------------------------------------
    # Map image embedding
    # ---------------------------------------------------------------------------

    def _embed_map_from_base64(self, map_image_base64: str) -> None:
        """Decodes a base64 map image, writes it to a temp file, and embeds it in the PDF."""
        tmp_img_path: Optional[Path] = None
        try:
            header, b64 = (
                (map_image_base64.split(",", 1) + [""])[:2]
                if "base64," in map_image_base64
                else ("", map_image_base64)
            )
            b64_cleaned = b64.strip()
            if not b64_cleaned:
                raise ValueError("Base64 image string is empty.")

            image_data = base64.b64decode(b64_cleaned, validate=True)

            ext = "png"
            if header.startswith("data:image/"):
                ext = header.split("/")[1].split(";")[0].lower() or "png"
            if ext not in ("png", "jpeg", "jpg"):
                raise ValueError(f"Unsupported map image type: {ext}")

            tmp_dir = settings.ARQUIVOS_DIR_PATH / "reports" / "_tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            # Nome único: dois relatórios no mesmo segundo usavam o MESMO arquivo.
            tmp_img_path = tmp_dir / f"map_{uuid.uuid4().hex}.{ext}"

            with open(tmp_img_path, "wb") as f:
                f.write(image_data)

            usable_w = self.pdf.w - self.pdf.l_margin - self.pdf.r_margin
            with Image.open(tmp_img_path) as im:
                img_w_px, img_h_px = im.size
            img_h = usable_w * img_h_px / img_w_px

            page_bottom = self.pdf.h - self.pdf.b_margin
            if self.pdf.get_y() + img_h > page_bottom:
                self.pdf.add_page()

            self.pdf.image(str(tmp_img_path), x=self.pdf.l_margin, y=self.pdf.get_y(), w=usable_w)
            self.pdf.set_y(self.pdf.get_y() + img_h + 3)

        except (ValueError, TypeError, binascii.Error) as e:
            logger.error("Failed to decode or embed base64 image: %s", e, exc_info=True)
            raise PDFGenerationError("The provided map image is corrupted or in an invalid format.")
        except Exception as e:
            logger.error("Unexpected failure embedding map image: %s", e, exc_info=True)
            raise PDFGenerationError(f"Unexpected error processing the map image: {e}")
        finally:
            if tmp_img_path is not None:
                tmp_img_path.unlink(missing_ok=True)

    # ---------------------------------------------------------------------------
    # Main entry point
    # ---------------------------------------------------------------------------

    def generate_report(
        self,
        antena_principal_data: Optional[Dict[str, Any]],
        pivos_data: List[Dict[str, Any]],
        bombas_data: List[Dict[str, Any]],
        repetidoras_data: List[Dict[str, Any]],
        template_id: str,
        map_image_base64: Optional[str] = None,
    ) -> Path:
        """Generates the PDF and returns the full path to the output file."""
        try:
            self.add_header()
            self.add_section_title(self.t("ui.labels.general_info"))

            template_obj = settings.obter_template(template_id)
            nome_template = getattr(template_obj, "nome", getattr(template_obj, "id", str(template_obj)))
            self.add_text_line(f"{self.t('ui.labels.template')}:", nome_template)
            self.pdf.ln(3)

            total_pivos = len(pivos_data)
            fora_cobertura = sum(1 for p in pivos_data if p.get("fora", True))

            total_repetidoras = 0
            total_centrais = 0

            def _count_entity(ent: Dict[str, Any]) -> Tuple[int, int]:
                typ = ent.get("type")
                if typ == "central":
                    return (0, 1)
                if typ == "central_repeater_combined":
                    return (1, 1)
                return (1, 0)

            if antena_principal_data:
                r, c = _count_entity(antena_principal_data)
                total_repetidoras += r
                total_centrais += c
            for rep in repetidoras_data:
                r, c = _count_entity(rep)
                total_repetidoras += r
                total_centrais += c

            self.add_text_line(self.t("ui.labels.total_pivots"), total_pivos)
            self.add_text_line(self.t("ui.labels.out_of_coverage"), fora_cobertura)
            self.add_text_line(self.t("ui.labels.total_repeaters"), total_repetidoras)
            # Projeto sem central: mostra "-" em vez de 0.
            self.add_text_line(self.t("ui.labels.central_count"), total_centrais or "-")
            # Irripumps e SPOTi contados e listados separados.
            irripumps_data = [b for b in bombas_data if not eh_spoti_nome(b.get("nome"))]
            spotis_data = [b for b in bombas_data if eh_spoti_nome(b.get("nome"))]
            self.add_text_line(self.t("ui.labels.pump_houses"), len(irripumps_data))
            spotis_data and self.add_text_line(self.t("ui.labels.spotis"), len(spotis_data))
            self.pdf.ln(3)

            all_centrals: List[Dict[str, Any]] = []
            if antena_principal_data and antena_principal_data.get("type") in ["central", "central_repeater_combined"]:
                central_copy = dict(antena_principal_data)
                central_copy["is_main_antenna"] = True
                if central_copy.get("type") == "central_repeater_combined":
                    central_copy["altura"] = 5
                all_centrals.append(central_copy)
            for rep in repetidoras_data:
                if rep.get("type") in ["central", "central_repeater_combined"]:
                    c = dict(rep)
                    if c.get("type") == "central_repeater_combined":
                        c["altura"] = 5
                    all_centrals.append(c)
            all_centrals.sort(key=lambda x: (not x.get("is_main_antenna", False), str(x.get("nome", ""))))
            if all_centrals:
                self.add_equipment_table(
                    self.t("ui.labels.central_count"), all_centrals,
                    is_central_table=True, is_main_antenna_table=True,
                )

            all_repeaters: List[Dict[str, Any]] = [
                rep for rep in repetidoras_data
                if rep.get("type") not in ["central", "central_repeater_combined"]
            ]
            # 1ª repetidora simulada (antena principal): é repetidora por padrão
            # e entra na tabela de repetidoras com o nome dela ("Repetidora 1").
            if antena_principal_data and antena_principal_data.get("type") not in ["central", "central_repeater_combined"]:
                rc = dict(antena_principal_data)
                rc["is_main_antenna"] = True
                all_repeaters.append(rc)
            if antena_principal_data and antena_principal_data.get("type") == "central_repeater_combined":
                rc = dict(antena_principal_data)
                rc["type"] = "default"
                all_repeaters.append(rc)
            for rep in repetidoras_data:
                if rep.get("type") == "central_repeater_combined":
                    rc = dict(rep)
                    rc["type"] = "default"
                    all_repeaters.append(rc)
            all_repeaters.sort(key=lambda x: (not x.get("is_main_antenna", False), str(x.get("nome", ""))))
            if all_repeaters:
                self.add_equipment_table(self.t("ui.labels.repeaters"), all_repeaters)

            self.add_equipment_table(self.t("ui.labels.pump_houses"), irripumps_data)
            self.add_equipment_table(self.t("ui.labels.spotis"), spotis_data)
            self.add_equipment_table(self.t("ui.labels.pivots"), pivos_data)

            if map_image_base64:
                self.pdf.add_page()
                self.add_section_title(self.t("ui.labels.map_view"))
                self._embed_map_from_base64(map_image_base64)
                self.pdf.ln(3)

            output_dir = settings.ARQUIVOS_DIR_PATH / "reports"
            output_dir.mkdir(parents=True, exist_ok=True)
            # Nome único em disco (o nome que o usuário baixa é definido no router):
            # com só data/hora, dois usuários no mesmo segundo trocavam de relatório.
            output_path = output_dir / f"report_{uuid.uuid4().hex}.pdf"

            self.pdf.output(str(output_path))
            logger.info("PDF report generated: %s", output_path)
            return output_path

        except Exception as e:
            logger.error("Failed to generate or write the PDF report: %s", e, exc_info=True)
            if isinstance(e, PDFGenerationError):
                raise
            raise PDFGenerationError(f"Unexpected error during report generation: {e}")
