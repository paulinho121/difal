from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models import Guia
from app.routers import guias as guias_router
from app.services import gnre_client, gnre_regras

FIXTURE = Path(__file__).parent / "fixtures" / "nfe_exemplo_difal.xml"


@pytest.fixture()
def cliente(monkeypatch):
    chamadas = []

    def enviar_falso(xml, cert, key):
        chamadas.append(xml)
        return gnre_client.ResultadoEnvioLote(protocolo="26000000000001", resposta_bruta="<ok/>")

    monkeypatch.setattr(guias_router, "_carregar_cert_da_empresa", lambda db: (b"c", b"k"))
    monkeypatch.setattr(gnre_regras, "obter_regras", lambda uf, rec, c, k: (gnre_regras.RegrasReceita(), None))
    monkeypatch.setattr(gnre_client, "enviar_lote", enviar_falso)
    with TestClient(app) as c:
        c.chamadas = chamadas
        yield c


def _nova_guia(cliente, chave_sufixo: str) -> int:
    xml = FIXTURE.read_bytes().replace(b"6780</chNFe>", f"{chave_sufixo}</chNFe>".encode())
    xml = xml.replace(b'Id="NFe35260712345678000199550010000123451123456780"', f'Id="NFe3526071234567800019955001000012345112345{chave_sufixo}"'.encode())
    r = cliente.post("/api/xml/upload", files=[("files", ("n.xml", xml, "text/xml"))]).json()["resultados"][0]
    assert r["sucesso"], r
    return r["guia_id"]


def test_confirmar_uma_vez_envia_e_marca_enviada(cliente):
    gid = _nova_guia(cliente, "6781")
    r = cliente.post(f"/api/guias/{gid}/confirmar").json()
    assert r["status"] == "enviada" and r["protocolo_lote"] == "26000000000001"
    assert len(cliente.chamadas) == 1


def test_duplo_clique_nao_envia_duas_vezes_ao_gnre(cliente):
    gid = _nova_guia(cliente, "6782")
    primeiro = cliente.post(f"/api/guias/{gid}/confirmar")
    segundo = cliente.post(f"/api/guias/{gid}/confirmar")
    assert primeiro.status_code == 200
    assert segundo.status_code == 400  # ja "enviada" com protocolo
    assert len(cliente.chamadas) == 1


def test_guia_em_envio_recusa_novo_envio_com_409(cliente):
    gid = _nova_guia(cliente, "6783")
    db = SessionLocal()
    g = db.get(Guia, gid)
    g.status = "enviando"
    db.commit()
    db.close()
    r = cliente.post(f"/api/guias/{gid}/confirmar")
    assert r.status_code == 409
    assert cliente.chamadas == []


def test_envio_parado_ha_mais_de_5_minutos_pode_ser_retomado(cliente):
    gid = _nova_guia(cliente, "6784")
    db = SessionLocal()
    g = db.get(Guia, gid)
    g.status = "enviando"
    g.atualizado_em = datetime.utcnow() - timedelta(minutes=10)
    db.commit()
    db.close()
    assert cliente.post(f"/api/guias/{gid}/confirmar").json()["status"] == "enviada"


def test_guia_em_erro_com_protocolo_pode_ser_consultada(cliente, monkeypatch):
    gid = _nova_guia(cliente, "6785")
    db = SessionLocal()
    g = db.get(Guia, gid)
    g.status = "erro"
    g.protocolo_lote = "26000000000009"
    db.commit()
    db.close()
    consultas = []

    def consultar_falso(protocolo, cert, key):
        consultas.append(protocolo)
        return gnre_client.ResultadoConsultaLote("400", "processado", [], "<x/>")

    monkeypatch.setattr(gnre_client, "consultar_resultado_lote", consultar_falso)
    r = cliente.post(f"/api/guias/{gid}/atualizar-status")
    assert r.status_code == 200 and consultas == ["26000000000009"]


def test_erro_sem_protocolo_nao_pode_ser_consultado(cliente):
    gid = _nova_guia(cliente, "6786")
    db = SessionLocal()
    g = db.get(Guia, gid)
    g.status = "erro"
    db.commit()
    db.close()
    assert cliente.post(f"/api/guias/{gid}/atualizar-status").status_code == 400


LINHA_1 = "85800000000" + "5" + "38960000000" + "1" + "26000513909" + "2" + "12026102100" + "7"


def _processada(receita, valor, nosso):
    return gnre_client.GuiaResultado(
        situacao=gnre_client.SITUACAO_GUIA_PROCESSADA, valor_gnre=valor, linha_digitavel=LINHA_1,
        codigo_barras=None, motivos_rejeicao=[], data_limite_pagamento="2026-12-10", nosso_numero=nosso, receita=receita,
    )


def _guia_enviada_com_valores(gid, difal, fcp):
    db = SessionLocal()
    g = db.get(Guia, gid)
    g.status, g.protocolo_lote = "enviada", "26000000000042"
    g.valor_difal, g.valor_fcp, g.valor_total = difal, fcp, round(difal + fcp, 2)
    db.commit()
    db.close()


def test_lote_com_duas_guias_gera_dois_boletos(cliente, monkeypatch):
    gid = _nova_guia(cliente, "6790")
    _guia_enviada_com_valores(gid, 355.40, 48.46)
    monkeypatch.setattr(
        gnre_client, "consultar_resultado_lote",
        lambda p, c, k: gnre_client.ResultadoConsultaLote(
            "400", "ok", [_processada("100102", 355.40, "111"), _processada("100129", 48.46, "222")], "<x/>"
        ),
    )
    r = cliente.post(f"/api/guias/{gid}/atualizar-status").json()
    assert r["status"] == "emitida" and r["valor_total"] == 403.86
    assert len(r["boletos_extras"]) == 1 and r["boletos_extras"][0]["receita"] == "100129"
    assert r["boletos_extras"][0]["valor"] == 48.46
    assert cliente.get(f"/api/guias/{gid}/pdf").headers["content-type"] == "application/pdf"
    assert cliente.get(f"/api/guias/{gid}/pdf/1").headers["content-type"] == "application/pdf"
    assert cliente.get(f"/api/guias/{gid}/pdf/2").status_code == 404


def test_lote_com_uma_guia_rejeitada_nao_fica_emitido_e_avisa_para_nao_duplicar(cliente, monkeypatch):
    gid = _nova_guia(cliente, "6791")
    _guia_enviada_com_valores(gid, 355.40, 48.46)
    rejeitada = gnre_client.GuiaResultado(
        situacao="1", valor_gnre=None, linha_digitavel=None, codigo_barras=None,
        motivos_rejeicao=[{"codigo": "999", "descricao": "referencia invalida"}], receita="100129",
    )
    monkeypatch.setattr(
        gnre_client, "consultar_resultado_lote",
        lambda p, c, k: gnre_client.ResultadoConsultaLote("400", "ok", [_processada("100102", 355.40, "111"), rejeitada], "<x/>"),
    )
    r = cliente.post(f"/api/guias/{gid}/atualizar-status").json()
    assert r["status"] == "erro" and "referencia invalida" in r["mensagem_erro"] and "duplicar" in r["mensagem_erro"]


def test_lote_com_uma_guia_continua_igual_ao_de_antes(cliente, monkeypatch):
    gid = _nova_guia(cliente, "6792")
    _guia_enviada_com_valores(gid, 60.0, 20.0)
    monkeypatch.setattr(
        gnre_client, "consultar_resultado_lote",
        lambda p, c, k: gnre_client.ResultadoConsultaLote("400", "ok", [_processada(None, 81.5, "333")], "<x/>"),
    )
    r = cliente.post(f"/api/guias/{gid}/atualizar-status").json()
    assert r["status"] == "emitida" and r["valor_total"] == 81.5 and r["boletos_extras"] == []


def test_lote_com_erro_404_no_processamento_vira_erro_e_libera_reenvio(cliente, monkeypatch):
    gid = _nova_guia(cliente, "6793")
    _guia_enviada_com_valores(gid, 60.0, 20.0)
    monkeypatch.setattr(
        gnre_client, "consultar_resultado_lote",
        lambda p, c, k: gnre_client.ResultadoConsultaLote("404", "Erro no processamento do lote. Enviar o lote novamente.", [], "<x/>"),
    )
    r = cliente.post(f"/api/guias/{gid}/atualizar-status").json()
    assert r["status"] == "erro" and "404" in r["mensagem_erro"] and r["protocolo_lote"] is None
    assert cliente.post(f"/api/guias/{gid}/recalcular").status_code == 200  # sem protocolo: pode recalcular
