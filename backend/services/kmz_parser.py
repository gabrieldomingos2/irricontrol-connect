# backend/services/kmz_parser.py

from __future__ import annotations

import io
import json
import logging
import math
import re
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from statistics import mean
from typing import List, Tuple, Dict, Optional, TypedDict, Union

import numpy as np
from PIL import Image
from shapely.geometry import Polygon, Point
from shapely.strtree import STRtree
from shapely.ops import unary_union

from backend.config import settings
from backend.exceptions import FileParseError
from backend.services.i18n_service import i18n_service

logger = logging.getLogger("irricontrol")

# Os Placemarks são lidos SEM depender do namespace: KMLs antigos usam
# "http://earth.google.com/kml/2.x" (ou nenhum) e antes voltavam vazios.
# _strip_namespaces() remove o namespace de todas as tags logo após o parse.
KML_NAMESPACE: Dict[str, str] = {}

# Palavras que, sozinhas, já dizem que o ponto é uma antena/torre. As demais
# palavras de ANTENA ("central", "base", "sede", "caixa"...) são ambíguas e
# só valem quando o nome NÃO é de pivô nem de bomba ("Pivô Central 3",
# "Bomba da Sede" e "Poço Base 2" viravam antena).
STRONG_ANTENNA_KEYWORDS: frozenset = frozenset({
    "antena", "torre", "repetidora", "repetidor",
    "antenna", "tower", "repeater",
    "antenne", "turm", "funkmast",
    "антенна", "башня", "репитер", "ретранслятор",
})

# ---------------------------------------------------------------------------
# Keywords e constantes
# ---------------------------------------------------------------------------
PONTA_RETA_KEYWORDS: List[str] = ["ponta 1 reta", "ponta 2 reta"]
DEFAULT_RECEIVER_HEIGHT: int = 3
CIRCLE_CLOSENESS_THRESHOLD: float = 0.0005
# Circles/sectors need many vertices to approximate a curve; rectangles have 4-8.
CIRCLE_MIN_VERTICES: int = 15
# Direction change (degrees) between consecutive edges to count as a sharp corner.
CORNER_ANGLE_THRESHOLD: float = 30.0
# Max allowed sharp corners: circle=0, sector=1-3, rectangle=4, polygon=many.
CIRCLE_MAX_SHARP_CORNERS: int = 3
HEIGHT_REGEX = re.compile(r"[\s-]*(\d+(?:[.,]\d+)?)\s*(m|metros|м)\s*$", re.IGNORECASE)


def _parse_height(text: str) -> float | int:
    """ "12" -> 12, "12.5"/"12,5" -> 12.5 (inteiro continua int, como antes)."""
    value = float(text.replace(",", "."))
    return int(value) if value.is_integer() else value
# KML de fazenda real fica na casa de poucos MB. O limite antigo (200 MB) virava
# uma árvore XML de vários GB na memória — a instância tem só 512 MB.
MAX_KML_UNCOMPRESSED_BYTES: int = 30 * 1024 * 1024


# ---------------------------------------------------------------------------
# TypedDicts para tipagem
# ---------------------------------------------------------------------------
class CoordsDict(TypedDict):
    lat: float
    lon: float


class AntenaData(CoordsDict):
    altura: Optional[int]
    had_height_in_kmz: bool
    altura_receiver: int
    nome: str


class PivoData(CoordsDict):
    nome: str
    type: str
    tipo: Optional[str]
    coordenadas: Optional[List[List[float]]]


class CicloData(TypedDict):
    nome_original_circulo: str
    coordenadas: List[List[float]]


class BombaData(CoordsDict):
    nome: str
    type: str


# ---------------------------------------------------------------------------
# Funções auxiliares
# ---------------------------------------------------------------------------
def _kw_in(keywords, nome_norm: str) -> bool:
    """
    Palavra-chave casando no INÍCIO de uma palavra do nome. Antes era
    substring pura: "site" batia em "visite", "well" em "dwell", "post" em
    "compost". Continua aceitando plural/sufixo ("torres", "pivôs").
    """
    return any(re.search(r"(?<!\w)" + re.escape(kw), nome_norm) for kw in keywords)


def normalizar_nome(nome: str) -> str:
    """Normaliza string para comparação com keywords (lower, sem especiais, espaços únicos)."""
    if not nome:
        return ""
    nome_lower = nome.lower()
    # \w cobre letras de qualquer alfabeto (antes o cirílico era apagado e
    # nenhuma palavra-chave em russo funcionava).
    nome_sem_especiais = re.sub(r"[^\w\s]|_", "", nome_lower)
    return re.sub(r"\s+", " ", nome_sem_especiais).strip()


def calcular_meio_reta(p1: CoordsDict, p2: CoordsDict) -> Tuple[float, float]:
    return (p1["lat"] + p2["lat"]) / 2, (p1["lon"] + p2["lon"]) / 2


def ponto_central_da_reta_maior(
    coords_list: List[List[float]],
) -> Tuple[float, float, List[float], List[float]]:
    """
    Recebe coords em formato [lat, lon] e encontra o par mais distante (reta maior).
    Retorna o ponto médio e as duas pontas.
    """
    if not coords_list or len(coords_list) < 2:
        raise FileParseError("Dados de geometria inválidos: são necessários pelo menos dois pontos para calcular a reta maior.")

    # Antes: dois "for" em Python comparando todos os pontos (O(n²)). Um
    # círculo de 700+ vértices dava ~250 mil comparações POR PIVÔ e era o
    # maior gargalo do upload. Agora a mesma conta é feita em blocos com
    # numpy (mesmo resultado, inclusive em empates: pega o 1º par na mesma
    # ordem i<j do loop antigo).
    pts = np.asarray([[c[0], c[1]] for c in coords_list], dtype=float)
    n = len(pts)
    best = -1.0
    best_i, best_j = 0, 1
    # Bloco limitado pelo nº de vértices: cada passo aloca ~3 matrizes
    # bloco x n (float64), então ~1M células = ~24 MB, mesmo em polígonos
    # enormes (a instância do Render tem só 512 MB).
    bloco = max(1, min(512, 1_000_000 // n))
    lat_all, lon_all = pts[:, 0], pts[:, 1]
    for ini in range(0, n - 1, bloco):
        fim = min(ini + bloco, n - 1)
        d2 = (pts[ini:fim, 0, None] - lat_all[None, :]) ** 2
        d2 += (pts[ini:fim, 1, None] - lon_all[None, :]) ** 2
        # só j > i (triângulo superior), igual ao loop original
        linhas = np.arange(ini, fim)[:, None]
        d2[np.arange(n)[None, :] <= linhas] = -1.0
        k = int(np.argmax(d2))
        r, c = divmod(k, n)
        if d2[r, c] > best:
            best, best_i, best_j = float(d2[r, c]), ini + r, c
    ponta1_final, ponta2_final = coords_list[best_i], coords_list[best_j]
    return (
        (ponta1_final[0] + ponta2_final[0]) / 2,
        (ponta1_final[1] + ponta2_final[1]) / 2,
        ponta1_final,
        ponta2_final,
    )


def eh_um_circulo(coords_list: List[List[float]], threshold: float = CIRCLE_CLOSENESS_THRESHOLD) -> bool:
    """
    Considers a shape a circle when the first and last points are very close (closed).
    """
    if len(coords_list) < 3:
        return False
    p0 = Point(coords_list[0][1], coords_list[0][0])
    pn = Point(coords_list[-1][1], coords_list[-1][0])
    return p0.distance(pn) < threshold


def _eh_forma_circular(coords_list: List[List[float]]) -> bool:
    """
    Returns True if the shape is likely a circle or pivot sector.

    Three checks applied in order of cost (cheapest first):
    1. Minimum vertex count — circles/sectors use 15-128 pts to approximate a
        curve; rectangles and simple land boundaries have 4-10.
    2. Sharp-corner count — measures how many times the boundary direction
        changes by more than CORNER_ANGLE_THRESHOLD degrees.
        circle=0, sector=1-3, rectangle=4, irregular polygon=many.
        Rejects anything with more than CIRCLE_MAX_SHARP_CORNERS corners.
        This is the key filter for rectangles/squares, which pass the
        circularity test because a square has isoperimetric quotient ~0.785.
    3. Isoperimetric quotient (4pi * area / perimeter^2) >= 0.45 — catches
        elongated or very irregular shapes that slipped through.
        Reference: full circle ~1.0, 270-deg sector ~0.66, 30-deg sector ~0.52.
    """
    if len(coords_list) < CIRCLE_MIN_VERTICES:
        return False

    # -- Check 2: sharp-corner count (cheap, no shapely) ---------------------
    sharp_corners = 0
    n = len(coords_list)
    for i in range(1, n - 1):
        p0, p1, p2 = coords_list[i - 1], coords_list[i], coords_list[i + 1]
        v1 = (p1[0] - p0[0], p1[1] - p0[1])
        v2 = (p2[0] - p1[0], p2[1] - p1[1])
        mag1 = math.hypot(v1[0], v1[1])
        mag2 = math.hypot(v2[0], v2[1])
        if mag1 < 1e-10 or mag2 < 1e-10:
            continue
        cos_a = (v1[0] * v2[0] + v1[1] * v2[1]) / (mag1 * mag2)
        angle_change = math.degrees(math.acos(max(-1.0, min(1.0, cos_a))))
        if angle_change > CORNER_ANGLE_THRESHOLD:
            sharp_corners += 1
            if sharp_corners > CIRCLE_MAX_SHARP_CORNERS:
                return False

    # -- Check 3: isoperimetric quotient (shapely) ----------------------------
    try:
        poly = Polygon([(lon, lat) for lat, lon in coords_list])
        if not poly.is_valid:
            poly = poly.buffer(0)
        if poly.area == 0 or poly.length == 0:
            return False
        circularity = (4 * math.pi * poly.area) / (poly.length ** 2)
        return circularity >= 0.45
    except Exception:
        logger.debug("Falha no teste de circularidade.", exc_info=True)
        return False


def _count_sharp_corners(coords_list: List[List[float]]) -> int:
    """Conta as "quinas" (mudança de direção > CORNER_ANGLE_THRESHOLD) do contorno."""
    sharp = 0
    n = len(coords_list)
    for i in range(1, n - 1):
        p0, p1, p2 = coords_list[i - 1], coords_list[i], coords_list[i + 1]
        v1 = (p1[0] - p0[0], p1[1] - p0[1])
        v2 = (p2[0] - p1[0], p2[1] - p1[1])
        mag1 = math.hypot(v1[0], v1[1])
        mag2 = math.hypot(v2[0], v2[1])
        if mag1 < 1e-10 or mag2 < 1e-10:
            continue
        cos_a = (v1[0] * v2[0] + v1[1] * v2[1]) / (mag1 * mag2)
        if math.degrees(math.acos(max(-1.0, min(1.0, cos_a)))) > CORNER_ANGLE_THRESHOLD:
            sharp += 1
    return sharp


def _tornar_nomes_unicos(pivos: List["PivoData"]) -> None:
    """
    Garante que não existam dois pivôs com o mesmo nome ("Pivô 3A" e "Pivô 3B"
    viravam dois "Pivô 3"). O front usa o nome como chave: com nomes repetidos
    um pivô recebia o status do outro e excluir um apagava todos.
    O primeiro mantém o nome; os seguintes ganham " (2)", " (3)"...
    """
    usados: set[str] = set()
    for pivo in pivos:
        base = pivo["nome"]
        nome = base
        contador = 2
        while normalizar_nome(nome) in usados:
            nome = f"{base} ({contador})"
            contador += 1
        if nome != base:
            logger.info("  -> Nome de pivô repetido: '%s' renomeado para '%s'.", base, nome)
            pivo["nome"] = nome
        usados.add(normalizar_nome(nome))


def gerar_nome_pivo_sequencial_unico(
    lista_de_nomes_existentes_normalizados: set[str], nome_base: str
) -> str:
    """Gera nome sequencial não colidente a partir de um base."""
    contador = 1
    while True:
        nome_candidato = f"{nome_base} {contador}"
        if normalizar_nome(nome_candidato) not in lista_de_nomes_existentes_normalizados:
            return nome_candidato
        contador += 1


def _consolidate_pivos(
    pivos_de_pontos: List[PivoData],
    ciclos_parsed: List[CicloData],
    pontas_retas_map: Dict[str, CoordsDict],
    nome_base_pivo: str,
) -> List[PivoData]:
    """
    Associa pivôs (pontos) a ciclos (polígonos) e cria pivôs para ciclos órfãos.
    """
    final_pivos_list: List[PivoData] = []
    ciclos_ja_associados = set()

    # Monta cada polígono UMA vez (antes era recriado pra cada pivô: P×C).
    poligonos_ciclos: List[Optional[Polygon]] = []
    for ciclo in ciclos_parsed:
        try:
            poly = Polygon([(lon, lat) for lat, lon in ciclo["coordenadas"]])
            if not poly.is_valid:
                # Antes o ciclo com auto-interseção era ignorado na associação e
                # o pivô do ponto ganhava um ciclo órfão duplicado ao lado.
                poly = poly.buffer(0)
            poligonos_ciclos.append(poly if poly.is_valid and not poly.is_empty else None)
        except Exception:
            logger.debug("Ciclo '%s' sem polígono válido.", ciclo.get("nome_original_circulo"), exc_info=True)
            poligonos_ciclos.append(None)

    for pivo in pivos_de_pontos:
        pivo_geom = Point(pivo["lon"], pivo["lat"])
        ciclo_associado = None
        indice_ciclo_associado = -1

        for i, ciclo in enumerate(ciclos_parsed):
            if i in ciclos_ja_associados:
                continue
            poligono_ciclo = poligonos_ciclos[i]
            if poligono_ciclo is None:
                continue

            # Uses covers() to include points on the polygon boundary (avoids duplicate pivot).
            if poligono_ciclo.covers(pivo_geom):
                ciclo_associado = ciclo
                indice_ciclo_associado = i
                break

        pivo_final = pivo.copy()
        if ciclo_associado:
            pivo_final["tipo"] = "custom"
            pivo_final["coordenadas"] = ciclo_associado["coordenadas"]
            ciclos_ja_associados.add(indice_ciclo_associado)
            ciclo_associado["nome_original_circulo"] = f"Ciclo {pivo['nome']}"
            logger.info("  -> Pivot '%s' associated with an existing circle polygon.", pivo["nome"])
        final_pivos_list.append(pivo_final)

    nomes_pivos_existentes_normalizados = {normalizar_nome(p["nome"]) for p in final_pivos_list}
    # O par sem nome ("ponta 1 reta"/"ponta 2 reta") só identifica o centro se
    # houver um único ciclo órfão; antes ele era aplicado a TODOS e vários
    # pivôs nasciam empilhados no mesmo ponto.
    orfaos = [i for i in range(len(ciclos_parsed)) if i not in ciclos_ja_associados]
    usar_par_generico = len(orfaos) == 1
    for i, ciclo_info in enumerate(ciclos_parsed):
        if i in ciclos_ja_associados:
            continue

        coordenadas_ciclo = ciclo_info["coordenadas"]
        centro_lat: Optional[float] = None
        centro_lon: Optional[float] = None

        nome_ciclo_norm = normalizar_nome(ciclo_info["nome_original_circulo"])
        ponta1 = pontas_retas_map.get(f"ponta 1 reta {nome_ciclo_norm}")
        ponta2 = pontas_retas_map.get(f"ponta 2 reta {nome_ciclo_norm}")
        if not (ponta1 and ponta2) and usar_par_generico:
            ponta1 = pontas_retas_map.get("ponta 1 reta")
            ponta2 = pontas_retas_map.get("ponta 2 reta")

        if ponta1 and ponta2:
            centro_lat, centro_lon = calcular_meio_reta(ponta1, ponta2)
        elif len(coordenadas_ciclo) >= 2:
            # Setor / pac-man (contorno com quinas): o pivô fica no centro do
            # ARCO. O "meio da maior reta" só serve pra círculo completo — num
            # setor de 90° ele caía a ~0,7 raio do centro verdadeiro.
            if _count_sharp_corners(coordenadas_ciclo) > 0:
                centro_arco = _estimate_arc_center(coordenadas_ciclo)
                if centro_arco is not None:
                    centro_lat, centro_lon = centro_arco
            if centro_lat is None or centro_lon is None:
                try:
                    centro_lat, centro_lon, _, _ = ponto_central_da_reta_maior(coordenadas_ciclo)
                except Exception:
                    logger.debug("Maior reta não encontrada; usando a média dos vértices.", exc_info=True)
                    if coordenadas_ciclo:
                        centro_lat = mean([c[0] for c in coordenadas_ciclo])
                        centro_lon = mean([c[1] for c in coordenadas_ciclo])

        if centro_lat is not None and centro_lon is not None:
            nome_pivo_gerado = gerar_nome_pivo_sequencial_unico(
                nomes_pivos_existentes_normalizados, nome_base=nome_base_pivo
            )
            pivo_dict: PivoData = {
                "nome": nome_pivo_gerado, "lat": centro_lat, "lon": centro_lon,
                "type": "pivo", "tipo": "custom", "coordenadas": coordenadas_ciclo,
            }
            final_pivos_list.append(pivo_dict)
            nomes_pivos_existentes_normalizados.add(normalizar_nome(nome_pivo_gerado))
            ciclo_info["nome_original_circulo"] = f"Ciclo {nome_pivo_gerado}"
            logger.info("  -> 🛰️ Pivô de ciclo órfão adicionado como '%s'.", nome_pivo_gerado)

    return final_pivos_list


def _estimate_arc_center(coords_list: List[List[float]]) -> Optional[Tuple[float, float]]:
    """
    Estimates the pivot center (tower location) of a circle or sector polygon.

    Strategy: exclude sharp-corner points (straight edges of sectors), then
    compute the circumcenter of three evenly-spaced arc points.  The
    circumcenter is the exact center of the circle the arc belongs to, making
    this invariant to radius — concentric circles and sectors of any size all
    converge to the same pivot center.

    Falls back to the polygon centroid if the arc has fewer than 3 usable
    points or the three sampled points are nearly collinear.
    """
    n = len(coords_list)
    if n < 3:
        return None

    # Identify corner regions to exclude (straight edges of sectors).
    corner_indices: set[int] = set()
    for i in range(1, n - 1):
        p0, p1, p2 = coords_list[i - 1], coords_list[i], coords_list[i + 1]
        v1 = (p1[0] - p0[0], p1[1] - p0[1])
        v2 = (p2[0] - p1[0], p2[1] - p1[1])
        mag1 = math.hypot(v1[0], v1[1])
        mag2 = math.hypot(v2[0], v2[1])
        if mag1 < 1e-10 or mag2 < 1e-10:
            continue
        cos_a = (v1[0] * v2[0] + v1[1] * v2[1]) / (mag1 * mag2)
        if math.degrees(math.acos(max(-1.0, min(1.0, cos_a)))) > CORNER_ANGLE_THRESHOLD:
            for k in range(max(0, i - 2), min(n, i + 3)):
                corner_indices.add(k)

    arc_indices = [i for i in range(n) if i not in corner_indices]

    # Ajuste de círculo por mínimos quadrados em coordenadas "métricas"
    # (longitude multiplicada por cos(lat)). Em graus puros o círculo é uma
    # elipse e o centro de 3 pontos saía dezenas de metros fora.
    if len(arc_indices) >= 3:
        try:
            lat0 = sum(coords_list[i][0] for i in arc_indices) / len(arc_indices)
            lon0 = sum(coords_list[i][1] for i in arc_indices) / len(arc_indices)
            k = math.cos(math.radians(lat0)) or 1.0
            xs = np.array([(coords_list[i][1] - lon0) * k for i in arc_indices], dtype=float)
            ys = np.array([coords_list[i][0] - lat0 for i in arc_indices], dtype=float)
            a_mat = np.column_stack([2 * xs, 2 * ys, np.ones_like(xs)])
            b_vec = xs ** 2 + ys ** 2
            sol, _, rank, _ = np.linalg.lstsq(a_mat, b_vec, rcond=None)
            if rank == 3 and np.all(np.isfinite(sol)):
                cx, cy = float(sol[0]), float(sol[1])
                raio = math.sqrt(max(sol[2] + cx * cx + cy * cy, 0.0))
                # Pontos quase em linha reta dão um círculo gigante: descarta.
                if raio > 0 and math.hypot(cx, cy) < 5 * max(np.ptp(xs), np.ptp(ys), 1e-12):
                    return (lat0 + cy, lon0 + cx / k)
        except Exception:
            logger.debug("Ajuste de círculo do arco falhou.", exc_info=True)

    def _circumcenter(
        pa: List[float], pb: List[float], pc: List[float]
    ) -> Optional[Tuple[float, float]]:
        """Returns circumcenter (lat, lon) of three points, or None if collinear."""
        ax, ay = pa[1], pa[0]
        bx, by = pb[1], pb[0]
        cx, cy = pc[1], pc[0]
        d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
        if abs(d) < 1e-14:
            return None
        a2 = ax * ax + ay * ay
        b2 = bx * bx + by * by
        c2 = cx * cx + cy * cy
        ux = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d
        uy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d
        return (uy, ux)  # (lat, lon)

    if len(arc_indices) >= 3:
        step = len(arc_indices) // 3
        pa = coords_list[arc_indices[0]]
        pb = coords_list[arc_indices[step]]
        pc = coords_list[arc_indices[2 * step]]
        center = _circumcenter(pa, pb, pc)
        if center is not None:
            return center

    # Fallback: polygon centroid.
    try:
        poly = Polygon([(lon, lat) for lat, lon in coords_list])
        c = poly.centroid
        return (c.y, c.x)
    except Exception:
        logger.debug("Centro do arco não estimado.", exc_info=True)
        return None


def _deduplicate_concentric_shapes(
    ciclos: List[CicloData],
    center_threshold_deg: float = 0.001,
) -> List[CicloData]:
    """
    Groups circles/sectors by pivot-center proximity and keeps only the largest.

    Uses _estimate_arc_center() to find the actual pivot tower location instead
    of the polygon centroid.  This makes deduplication radius-invariant: a full
    circle, a D-shape, and a pacman of any size all resolve to the same pivot
    center if they share the same tower, so concentric shapes are correctly
    grouped regardless of how different their radii are.

    Args:
        ciclos: List of parsed circle/sector polygons.
        center_threshold_deg: Max pivot-center distance (degrees) to group two
            shapes as concentric.  0.001 deg ~ 110 m — comfortably below the
            minimum spacing between adjacent pivots (~600 m+), and large enough
            to absorb circumcenter numerical noise.

    Returns:
        Deduplicated list with only the largest shape per concentric group.
    """
    if not ciclos:
        return ciclos

    entries: List[Tuple] = []
    for ciclo in ciclos:
        center = _estimate_arc_center(ciclo["coordenadas"])
        try:
            poly = Polygon([(lon, lat) for lat, lon in ciclo["coordenadas"]])
            if not poly.is_valid:
                poly = poly.buffer(0)
            area = poly.area
        except Exception:
            logger.debug("Área do ciclo não calculada.", exc_info=True)
            area = 0.0
        entries.append((ciclo, center, area))

    used: set[int] = set()
    result: List[CicloData] = []

    for i, (ciclo_i, center_i, _) in enumerate(entries):
        if i in used:
            continue
        if center_i is None:
            result.append(ciclo_i)
            used.add(i)
            continue

        ci_pt = Point(center_i[1], center_i[0])
        group = [(i, entries[i][2], ciclo_i)]
        for j in range(i + 1, len(entries)):
            if j in used:
                continue
            _, center_j, area_j = entries[j]
            if center_j is None:
                continue
            if ci_pt.distance(Point(center_j[1], center_j[0])) < center_threshold_deg:
                group.append((j, area_j, entries[j][0]))

        _, _, best_ciclo = max(group, key=lambda x: x[1])
        result.append(best_ciclo)
        for idx, _, _ in group:
            used.add(idx)

    removed = len(ciclos) - len(result)
    if removed > 0:
        logger.info(
            "  -> Deduplicated %d concentric shape(s) — kept only the largest per group.",
            removed,
        )

    return result


def _reconstruct_wedge_pivots(
    fragments_coords: List[List[List[float]]],
    min_group_size: int = 2,
) -> List[CicloData]:
    """
    Merges adjacent unnamed polygon fragments into full pivot circles.

    Some third-party CAD tools (e.g. Metrica TOPO CAD) export a pivot as
    several unnamed wedge-shaped slices instead of one point + one circle.
    Each slice fails the standalone circularity check on its own, so this
    groups touching/overlapping fragments (union-find) and unions each group
    into a single shape that behaves like a normal orphan circle downstream.

    Groups with fewer than `min_group_size` fragments are ignored — a lone
    stray polygon is more likely a farm boundary than a pivot slice.
    """
    polys: List[Optional[Polygon]] = []
    for coords in fragments_coords:
        try:
            poly = Polygon([(lon, lat) for lat, lon in coords])
            if not poly.is_valid:
                poly = poly.buffer(0)
            polys.append(poly if not poly.is_empty else None)
        except Exception:
            logger.debug("Fragmento de polígono inválido ignorado.", exc_info=True)
            polys.append(None)

    n = len(polys)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    # Índice espacial: só testa pares que se tocam de verdade. Antes era
    # O(n²) — KMZ com centenas de talhões dava milhões de intersects().
    validos = [i for i in range(n) if polys[i] is not None]
    if validos:
        tree = STRtree([polys[i] for i in validos])
        try:
            pares = tree.query([polys[i] for i in validos], predicate="intersects")
            for a, b in zip(pares[0], pares[1]):
                if a < b:
                    union(validos[a], validos[b])
        except Exception:
            for a in range(len(validos)):
                for b in range(a + 1, len(validos)):
                    try:
                        if polys[validos[a]].intersects(polys[validos[b]]):
                            union(validos[a], validos[b])
                    except Exception:
                        continue

    groups: Dict[int, List[int]] = {}
    for i in range(n):
        if polys[i] is None:
            continue
        groups.setdefault(find(i), []).append(i)

    reconstructed: List[CicloData] = []
    for group_idx, indices in enumerate(groups.values()):
        if len(indices) < min_group_size:
            continue
        try:
            merged = unary_union([polys[i] for i in indices])
        except Exception:
            logger.debug("União de fragmentos falhou.", exc_info=True)
            continue
        if merged.is_empty:
            continue
        if merged.geom_type == "MultiPolygon":
            merged = max(merged.geoms, key=lambda g: g.area)
        if merged.geom_type != "Polygon":
            continue

        merged_coords = [[lat, lon] for lon, lat in merged.exterior.coords]
        # A união precisa PARECER um pivô (círculo/setor). Sem isso, dois
        # talhões retangulares vizinhos viravam um "pivô" fantasma.
        if not _eh_forma_circular(merged_coords):
            continue
        reconstructed.append({
            "nome_original_circulo": f"Pivo reconstruido {group_idx + 1}",
            "coordenadas": merged_coords,
        })

    return reconstructed


def _kml_member_name(names: List[str]) -> Optional[str]:
    """O KML principal do KMZ: 'doc.kml' na raiz (padrão do Google Earth) ou o primeiro .kml."""
    for n in names:
        if n.lower() == "doc.kml":
            return n
    return next((n for n in names if n.lower().endswith(".kml")), None)


def load_kml_root(caminho_gis_str: str) -> ET.Element:
    """
    Lê o KML (direto ou de dentro do KMZ) UMA vez e devolve a raiz já sem
    namespaces. O KML do KMZ é lido direto do zip, sem extrair para o disco
    (antes sobravam pastas vazias do job quando o KML estava numa subpasta).
    """
    caminho_gis = Path(caminho_gis_str)
    suffix = caminho_gis.suffix.lower()
    too_big = "O KML é grande demais para ser processado."
    try:
        if suffix == ".kmz":
            logger.info("Processando arquivo KMZ: %s", caminho_gis.name)
            try:
                with zipfile.ZipFile(caminho_gis, "r") as kmz_file:
                    kml_name = _kml_member_name(kmz_file.namelist())
                    if not kml_name:
                        raise FileParseError("Nenhum arquivo .kml encontrado dentro do KMZ.")
                    # O upload é limitado a 50 MB compactado, mas um KMZ
                    # malicioso ("zip bomb") pode descompactar para vários GB.
                    # O ZipExtFile também corta a leitura no tamanho declarado.
                    if kmz_file.getinfo(kml_name).file_size > MAX_KML_UNCOMPRESSED_BYTES:
                        raise FileParseError(too_big)
                    with kmz_file.open(kml_name) as kml_fh:
                        root = ET.parse(kml_fh).getroot()
            except zipfile.BadZipFile:
                raise FileParseError(f"Arquivo KMZ '{caminho_gis.name}' inválido ou corrompido.")
        elif suffix == ".kml":
            logger.info("Processando arquivo KML direto: %s", caminho_gis.name)
            if caminho_gis.stat().st_size > MAX_KML_UNCOMPRESSED_BYTES:
                raise FileParseError(too_big)
            root = ET.parse(str(caminho_gis)).getroot()
        else:
            raise FileParseError("Formato de arquivo não suportado. Envie um arquivo .kml ou .kmz.")
    except ET.ParseError as e:
        raise FileParseError(f"Arquivo KML mal formatado ou corrompido: {e}")

    _strip_namespaces(root)
    return root


# ---------------------------------------------------------------------------
# Coberturas (PNG) de um KMZ exportado pelo próprio Irricontrol Connect
# ---------------------------------------------------------------------------
MAX_OVERLAYS_PER_KMZ: int = 50
MAX_OVERLAY_PNG_BYTES: int = 40 * 1024 * 1024
# Soma dos PNGs de um KMZ: PNGs "vazios" comprimem muito, então 50 deles de
# 40 MB cabiam num upload de 50 MB e gravavam 2 GB em disco.
MAX_TOTAL_OVERLAY_BYTES: int = 150 * 1024 * 1024
# Dimensão máxima de cada PNG. Na reavaliação a imagem vira RGBA na memória
# (4 bytes/pixel): um PNG de 12000x8000 com menos de 1 MB alocava ~480 MB.
MAX_OVERLAY_PIXELS: int = 25_000_000
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_HEIGHT_CELL_REGEX = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*m\s*$", re.IGNORECASE)
_TD_REGEX = re.compile(r"<td[^>]*>(.*?)</td>", re.IGNORECASE | re.DOTALL)
_TAG_REGEX = re.compile(r"<[^>]+>")


def _to_float(value: Optional[str]) -> Optional[float]:
    try:
        return float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None


def _heights_from_description(description: str) -> Tuple[Optional[float], Optional[float]]:
    """
    A tabela da descrição (kmz_exporter) tem só duas células no formato "35m":
    a altura Tx e, depois, a altura Rx. As outras usam W, dBi, MHz etc.
    """
    found: List[float] = []
    for cell in _TD_REGEX.findall(description or ""):
        text = _TAG_REGEX.sub("", cell)
        m = _HEIGHT_CELL_REGEX.match(text)
        if m:
            value = _to_float(m.group(1))
            if value is not None:
                found.append(value)
    tx = found[0] if len(found) > 0 else None
    rx = found[1] if len(found) > 1 else None
    return tx, rx


def _find_zip_member(names: List[str], href: str) -> Optional[str]:
    """Acha o arquivo do <Icon><href> dentro do KMZ (caminho exato ou só o nome)."""
    ref = href.strip().replace("\\", "/")
    while ref.startswith("./"):
        ref = ref[2:]
    if not ref or "://" in ref:
        return None
    lower_map = {n.lower(): n for n in names}
    if ref.lower() in lower_map:
        return lower_map[ref.lower()]
    base = ref.rsplit("/", 1)[-1].lower()
    for n in names:
        if n.rsplit("/", 1)[-1].lower() == base:
            return n
    return None


def _first_point_placemark(container: Optional[ET.Element]) -> Optional[ET.Element]:
    if container is None:
        return None
    for pm in container.iter("Placemark"):
        if pm.find(".//Point/coordinates") is not None:
            return pm
    return None


def _png_pixel_count(data: bytes) -> Optional[int]:
    """Largura x altura lidas só do cabeçalho do PNG (sem decodificar a imagem)."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            w, h = img.size
            return int(w) * int(h)
    except Exception:
        return None


# Coberturas geradas pelo app (ver kmz_exporter.APP_COVERAGE_MARKER).
_APP_COVERAGE_MARKER = "irricontrol_coverage"
# Nomes de PNG do app em KMZs exportados antes da marca existir:
# simulação ("principal_..."/"repetidora_...") e cobertura reimportada ("kmz_01_ab12cd34.png").
_APP_COVERAGE_NAME_RE = re.compile(r"^(?:principal|repetidora)_.+\.png$|^kmz_\d+_[0-9a-f]{8}\.png$", re.IGNORECASE)
# Logo que o exportador põe na descrição do ponto da antena.
_APP_DESCRIPTION_LOGO = "IRRICONTROL.png"


def _is_app_coverage(go: ET.Element, member: str, point_pm: Optional[ET.Element]) -> bool:
    """
    A GroundOverlay foi gerada pelo app? Imagens de terceiros (mapa da
    fazenda, foto aérea, planta) eram restauradas como "cobertura de sinal",
    pintavam o mapa e entravam na reavaliação dos pivôs.
    """
    for data in go.iter("Data"):
        if data.get("name") == _APP_COVERAGE_MARKER:
            return True
    if _APP_COVERAGE_NAME_RE.match(Path(member).name):
        return True
    descricao = (point_pm.findtext("description") or "") if point_pm is not None else ""
    return _APP_DESCRIPTION_LOGO in descricao


def extract_coverage_overlays(
    caminho_kmz_str: str, pasta_imagens_job_str: str, root: Optional[ET.Element] = None
) -> List[Dict[str, object]]:
    """
    Lê os GroundOverlay (PNG de cobertura) de um KMZ e copia cada PNG para a
    pasta de imagens do job, com o .json de bounds ao lado. É o mesmo formato
    de uma simulação nova, então reavaliar pivôs e exportar de novo funcionam.

    Para cada cobertura, procura o ponto da antena/repetidora na mesma pasta
    do KML (é assim que o kmz_exporter grava). Devolve uma lista na ordem do
    arquivo: a 1ª é a antena principal quando o KMZ veio do app.

    `root` é a raiz já lida por load_kml_root (evita ler o KML duas vezes).
    """
    caminho_kmz = Path(caminho_kmz_str)
    pasta_imagens = Path(pasta_imagens_job_str)
    if caminho_kmz.suffix.lower() != ".kmz":
        return []

    coberturas: List[Dict[str, object]] = []
    total_bytes = 0
    try:
        if root is None:
            root = load_kml_root(caminho_kmz_str)
        with zipfile.ZipFile(caminho_kmz, "r") as kmz_file:
            names = kmz_file.namelist()
            parent_of = {child: parent for parent in root.iter() for child in parent}

            for idx, go in enumerate(root.iter("GroundOverlay")):
                if len(coberturas) >= MAX_OVERLAYS_PER_KMZ:
                    logger.warning("KMZ com mais de %d coberturas: o resto foi ignorado.", MAX_OVERLAYS_PER_KMZ)
                    break
                href_el = go.find("Icon/href")
                box = go.find("LatLonBox")
                if href_el is None or not href_el.text or box is None:
                    continue
                n = _to_float(box.findtext("north"))
                s = _to_float(box.findtext("south"))
                e = _to_float(box.findtext("east"))
                w = _to_float(box.findtext("west"))
                if None in (n, s, e, w):
                    continue
                s, n = min(s, n), max(s, n)
                w, e = min(w, e), max(w, e)
                if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
                    continue

                member = _find_zip_member(names, href_el.text)
                if not member or not member.lower().endswith(".png"):
                    continue
                member_size = kmz_file.getinfo(member).file_size
                if member_size > MAX_OVERLAY_PNG_BYTES:
                    logger.warning("PNG '%s' grande demais no KMZ; ignorado.", member)
                    continue
                if total_bytes + member_size > MAX_TOTAL_OVERLAY_BYTES:
                    logger.warning("Coberturas do KMZ passaram de %d MB no total: o resto foi ignorado.",
                                   MAX_TOTAL_OVERLAY_BYTES // (1024 * 1024))
                    break
                data = kmz_file.read(member)
                if not data.startswith(PNG_SIGNATURE):
                    continue
                pixels = _png_pixel_count(data)
                if pixels is None or pixels > MAX_OVERLAY_PIXELS:
                    logger.warning("PNG '%s' inválido ou com dimensões grandes demais (%s px); ignorado.",
                                   member, pixels)
                    continue
                total_bytes += len(data)

                # Ponto da antena: mesma pasta do overlay; se não houver, a pasta acima.
                folder = parent_of.get(go)
                point_pm = _first_point_placemark(folder) or _first_point_placemark(parent_of.get(folder) if folder is not None else None)

                if not _is_app_coverage(go, member, point_pm):
                    logger.info("GroundOverlay '%s' não é cobertura do app; ignorado.", member)
                    total_bytes -= len(data)
                    continue

                nome = (go.findtext("name") or "").strip()
                lat, lon = (s + n) / 2.0, (w + e) / 2.0
                altura: Optional[float] = None
                altura_rx: Optional[float] = None
                if point_pm is not None:
                    nome = (point_pm.findtext("name") or nome).strip()
                    coords = (point_pm.findtext(".//Point/coordinates") or "").strip().split(",")
                    p_lon, p_lat = (_to_float(coords[0]), _to_float(coords[1])) if len(coords) >= 2 else (None, None)
                    if p_lat is not None and p_lon is not None:
                        lat, lon = p_lat, p_lon
                    altura, altura_rx = _heights_from_description(point_pm.findtext("description") or "")
                if altura is None:
                    m = HEIGHT_REGEX.search(nome)
                    altura = _to_float(m.group(1)) if m else None

                folder_name = (folder.findtext("name") or "").strip() if folder is not None else ""

                pasta_imagens.mkdir(parents=True, exist_ok=True)
                filename = f"kmz_{idx + 1:02d}_{uuid.uuid4().hex[:8]}.png"
                dest = pasta_imagens / filename
                dest.write_bytes(data)
                bounds = [s, w, n, e]
                with open(dest.with_suffix(".json"), "w", encoding="utf-8") as f:
                    json.dump({"bounds": bounds}, f, indent=4)

                coberturas.append({
                    "imagem_filename": filename,
                    "bounds": bounds,
                    "nome": nome,
                    "lat": lat,
                    "lon": lon,
                    "altura": altura,
                    "altura_receiver": altura_rx,
                    "folder_name": folder_name,
                })
    except (zipfile.BadZipFile, ET.ParseError, OSError, FileParseError) as e:
        logger.warning("Não foi possível ler as coberturas do KMZ '%s': %s", caminho_kmz.name, e)
        return coberturas

    if coberturas:
        logger.info("  -> %d cobertura(s) PNG restaurada(s) do KMZ.", len(coberturas))
    return coberturas


def _strip_namespaces(root: ET.Element) -> None:
    """Remove o namespace XML de todas as tags (ex.: '{http://...}Placemark' -> 'Placemark')."""
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]


def _parse_placemark_data(placemark_node: ET.Element) -> Optional[Dict[str, Union[str, List[List[float]]]]]:
    """
    Extrai nome, tipo de geometria e coordenadas de um Placemark.
    """
    nome_tag = placemark_node.find("name")
    nome_original = nome_tag.text.strip() if nome_tag is not None and nome_tag.text else ""
    data: Dict[str, Union[str, List[List[float]]]] = {"nome_original": nome_original}
    geometry_type: Optional[str] = None
    coords_text: Optional[str] = None

    point = placemark_node.find(".//Point/coordinates")
    linestring = placemark_node.find(".//LineString/coordinates")
    polygon = placemark_node.find(".//Polygon/outerBoundaryIs/LinearRing/coordinates")

    if point is not None and point.text:
        coords_text, geometry_type = point.text.strip(), "Point"
    elif linestring is not None and linestring.text:
        coords_text, geometry_type = linestring.text.strip(), "LineString"
    elif polygon is not None and polygon.text:
        coords_text, geometry_type = polygon.text.strip(), "Polygon"

    if not coords_text or not geometry_type:
        return None
    data["geometry_type"] = geometry_type

    try:
        parsed_coords: List[List[float]] = []
        for token in coords_text.split():
            parts = token.split(",")
            if len(parts) >= 2:
                lon = float(parts[0])
                lat = float(parts[1])
                # "nan"/"inf" passam no float() e quebravam shapely/JSON adiante.
                if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
                    logger.warning("Coordenada inválida ignorada em '%s': %s", nome_original, token)
                    continue
                parsed_coords.append([lat, lon])
        if not parsed_coords:
            return None
        data["coordenadas_lista"] = parsed_coords
        return data
    except (ValueError, IndexError):
        logger.warning(
            "Não foi possível parsear coordenadas para o placemark '%s'. Texto: '%s'",
            nome_original,
            coords_text,
        )
        return None


def parse_gis_file(
    caminho_gis_str: str, lang: str = "pt-br"
) -> Tuple[List[AntenaData], List[PivoData], List[CicloData], List[BombaData]]:
    """Lê um KML/KMZ do disco e identifica as entidades (ver parse_gis_root)."""
    return parse_gis_root(load_kml_root(caminho_gis_str), lang)


def parse_gis_root(
    root: ET.Element, lang: str = "pt-br"
) -> Tuple[List[AntenaData], List[PivoData], List[CicloData], List[BombaData]]:
    """
    Identifica antenas, pivôs, ciclos e bombas a partir da raiz do KML já lida
    por load_kml_root.
    """
    t = i18n_service.get_translator(lang)

    antenas_list: List[AntenaData] = []
    pivos_de_pontos_list: List[PivoData] = []
    ciclos_list: List[CicloData] = []
    bombas_list: List[BombaData] = []
    pontas_retas_map: Dict[str, CoordsDict] = {}
    polygon_fragments_list: List[List[List[float]]] = []

    # As palavras-chave passam pela MESMA normalização dos nomes (sem isso
    # "caixa d'água" nunca batia, porque o apóstrofo some do nome).
    def _kws(entity: str) -> List[str]:
        return sorted({normalizar_nome(k) for k in settings.ENTITY_KEYWORDS[entity]} - {""})

    antena_kws = _kws("ANTENA")
    pivo_kws = _kws("PIVO")
    bomba_kws = _kws("BOMBA")
    antena_fortes = [k for k in antena_kws if k in STRONG_ANTENNA_KEYWORDS]

    logger.debug("Usando keywords para Antenas: %s", antena_kws)
    logger.debug("Usando keywords para Pivôs: %s", pivo_kws)
    logger.debug("Usando keywords para Bombas: %s", bomba_kws)

    pivot_num_regex = re.compile(r"(?:piv(?:o|ô|ot)?|пивот)\s*(\d+)", re.IGNORECASE)
    # Some farms export pivot points as "PC01", "PC 04" (Ponto de Controle /
    # Pivô Central) instead of "Pivô N". Recognized as a pivot fallback so
    # the original field numbering survives instead of being dropped and
    # later re-numbered sequentially/arbitrarily by orphan-circle naming.
    pivot_pc_regex = re.compile(r"^pc\s*(\d+)$", re.IGNORECASE)
    bomba_name_regex = re.compile(r"^(casa\s+de\s+bomba|pump\s+house|bomba\s*\d*)$", re.IGNORECASE)

    for placemark_node in root.iter("Placemark"):
        parsed_data = _parse_placemark_data(placemark_node)
        if not parsed_data:
            continue

        nome_original = str(parsed_data["nome_original"])
        coords = parsed_data["coordenadas_lista"]
        geo_type = str(parsed_data["geometry_type"])

        match = HEIGHT_REGEX.search(nome_original)
        if match:
            altura = _parse_height(match.group(1))
            had_height = True
            nome_limpo_para_keywords = nome_original[: match.start()].strip()
        else:
            altura = None
            had_height = False
            nome_limpo_para_keywords = nome_original

        nome_norm = normalizar_nome(nome_limpo_para_keywords)

        if geo_type == "Point" and coords:
            lat, lon = coords[0][0], coords[0][1]
            eh_pivo = bool(
                _kw_in(pivo_kws, nome_norm)
                or pivot_num_regex.search(nome_original)
                or pivot_pc_regex.match(nome_original.strip())
            )
            eh_bomba = bool(_kw_in(bomba_kws, nome_norm) or bomba_name_regex.search(nome_original))
            antena_forte = _kw_in(antena_fortes, nome_norm)
            antena_fraca = _kw_in(antena_kws, nome_norm)

            # Ordem: palavra forte de antena > pivô > bomba > palavra fraca de antena.
            if antena_forte or (antena_fraca and not eh_pivo and not eh_bomba):
                antenas_list.append({
                    "lat": lat, "lon": lon, "altura": altura,
                    "had_height_in_kmz": had_height, "altura_receiver": DEFAULT_RECEIVER_HEIGHT,
                    "nome": nome_original,
                })
            elif eh_pivo:
                final_pivo_name = nome_original
                match_pivot_num = pivot_num_regex.search(nome_original) or pivot_pc_regex.match(
                    nome_original.strip()
                )
                if match_pivot_num:
                    pivo_num = match_pivot_num.group(1)
                    final_pivo_name = f"{t('entity_names.pivot')} {pivo_num}"
                pivos_de_pontos_list.append({
                    "nome": final_pivo_name, "lat": lat, "lon": lon,
                    "type": "pivo", "tipo": None, "coordenadas": None,
                })
            elif eh_bomba:
                final_bomba_name = t("entity_names.irripump")
                bombas_list.append({"nome": final_bomba_name, "lat": lat, "lon": lon, "type": "bomba"})
            elif any(kw in nome_norm for kw in PONTA_RETA_KEYWORDS):
                pontas_retas_map[nome_norm] = {"lat": lat, "lon": lon}

        elif geo_type in ["LineString", "Polygon"] and len(coords) >= 3:
            is_circular = _eh_forma_circular(coords)
            if not is_circular:
                if geo_type == "Polygon":
                    # Not circular alone — may be one slice of a pivot that
                    # third-party CAD tools export as several adjacent wedges.
                    polygon_fragments_list.append(coords)
                logger.debug(
                    "  -> Skipping shape '%s' (%d vertices) — failed circularity check.",
                    nome_original,
                    len(coords),
                )
            elif geo_type == "LineString":
                # LineString must also close on itself to be a circle/arc
                if eh_um_circulo(coords):
                    ciclos_list.append({"nome_original_circulo": nome_original, "coordenadas": coords})
            else:  # Polygon
                ciclos_list.append({"nome_original_circulo": nome_original, "coordenadas": coords})

    if polygon_fragments_list:
        reconstructed_ciclos = _reconstruct_wedge_pivots(polygon_fragments_list)
        if reconstructed_ciclos:
            logger.info(
                "  -> Reconstructed %d pivot(s) from %d unnamed polygon fragment(s) "
                "(e.g. sector exports from third-party CAD tools).",
                len(reconstructed_ciclos),
                len(polygon_fragments_list),
            )
            ciclos_list.extend(reconstructed_ciclos)

    # ------------------------------
    # Fluxo normal (KMZ simples)
    # ------------------------------
    ciclos_list = _deduplicate_concentric_shapes(ciclos_list)

    _tornar_nomes_unicos(pivos_de_pontos_list)

    nome_base_pivo_traduzido = t("entity_names.pivot")
    pivos_finais_list = _consolidate_pivos(
        pivos_de_pontos_list, ciclos_list, pontas_retas_map, nome_base_pivo_traduzido
    )

    logger.info(
        "File processing complete (simple parser): %d antennas, %d pivots, %d cycles, %d pumps.",
        len(antenas_list), len(pivos_finais_list), len(ciclos_list), len(bombas_list),
    )
    return antenas_list, pivos_finais_list, ciclos_list, bombas_list
