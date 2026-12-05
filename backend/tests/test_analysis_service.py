import pytest

from backend.services.analysis_service import _find_next_pivot_number, _normalize_bounds, haversine


def test_haversine_um_grau_de_latitude():
    assert haversine(0, 0, 1, 0) == pytest.approx(111_195, rel=1e-3)


def test_haversine_mesmo_ponto():
    assert haversine(-15.7, -47.9, -15.7, -47.9) == 0


def test_normalize_bounds_ordena():
    assert _normalize_bounds([-14, -47, -15, -48]) == (-15.0, -48.0, -14.0, -47.0)


def test_normalize_bounds_tamanho_errado():
    assert _normalize_bounds([1, 2, 3]) is None


def test_proximo_numero_de_pivo():
    pivos = [{"nome": "Pivô 3"}, {"nome": "Pivô 10"}, {"nome": "Sem número"}]
    assert _find_next_pivot_number(pivos) == 11
