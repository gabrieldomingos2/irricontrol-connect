import xml.etree.ElementTree as ET

from backend.services.kmz_parser import HEIGHT_REGEX, _parse_height, normalizar_nome, parse_gis_root


def _kml(placemarks):
    body = "".join(
        f"<Placemark><name>{nome}</name><Point><coordinates>{coords}</coordinates></Point></Placemark>"
        for nome, coords in placemarks
    )
    return ET.fromstring(f"<kml><Document>{body}</Document></kml>")


def test_normalizar_nome_mantem_cirilico():
    assert normalizar_nome("  Пивот  1! ") == "пивот 1"


def test_altura_decimal_no_nome():
    m = HEIGHT_REGEX.search("Torre - 12.5m")
    assert m and _parse_height(m.group(1)) == 12.5
    assert _parse_height("12") == 12 and isinstance(_parse_height("12"), int)
    assert _parse_height("7,5") == 7.5


def test_repetidora_exportada_em_es_e_ru_nao_vira_pivo():
    antenas, pivos, _, _ = parse_gis_root(_kml([
        ("Repetidor Solar de Pivote - 5m", "-47,-15,0"),
        ("Солнечный Ретранслятор Пивота - 5m", "-47.1,-15,0"),
    ]))
    assert len(antenas) == 2
    assert pivos == []


def test_pivo_e_bomba_reconhecidos():
    antenas, pivos, _, bombas = parse_gis_root(_kml([
        ("Pivô 7", "-47,-15,0"),
        ("Casa de Bomba", "-47.01,-15,0"),
    ]))
    assert [p["nome"] for p in pivos] == ["Pivô 7"]
    assert len(bombas) == 1 and antenas == []


def test_coordenada_invalida_e_descartada():
    _, pivos, _, _ = parse_gis_root(_kml([("Pivô 1", "nan,-15,0"), ("Pivô 2", "-47,-95,0")]))
    assert pivos == []


def test_palavra_chave_so_no_inicio_da_palavra():
    # "site" dentro de "visite" não pode transformar o ponto em antena.
    antenas, _, _, _ = parse_gis_root(_kml([("Visitei", "-47,-15,0")]))
    assert antenas == []


def test_so_coberturas_do_app_sao_restauradas():
    from backend.services.kmz_parser import _is_app_coverage

    marcada = ET.fromstring(
        '<GroundOverlay><ExtendedData><Data name="irricontrol_coverage"><value>1</value></Data>'
        "</ExtendedData></GroundOverlay>"
    )
    sem_marca = ET.fromstring("<GroundOverlay/>")
    ponto_app = ET.fromstring('<Placemark><description>&lt;img src="IRRICONTROL.png"&gt;</description></Placemark>')

    assert _is_app_coverage(marcada, "qualquer.png", None)
    assert _is_app_coverage(sem_marca, "principal_xbee_tx35m_rx3m_latm15_lonm55.png", None)
    assert _is_app_coverage(sem_marca, "kmz_01_ab12cd34.png", None)
    assert _is_app_coverage(sem_marca, "imagem.png", ponto_app)
    assert not _is_app_coverage(sem_marca, "foto_aerea.png", None)
