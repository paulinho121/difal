"""Cliente SOAP para os WebServices da GNRE, autenticado por mTLS com o
certificado A1 (e-CNPJ) do contribuinte.

ATENCAO - unico ponto do projeto que depende de algo que so pode ser
confirmado com acesso real ao ambiente (o WSDL exige o certificado mTLS para
ser sequer baixado, entao nao foi possivel inspeciona-lo durante o
planejamento): o nome exato da operacao SOAP e do parametro de cada servico.
Este modulo tenta uma lista de nomes de operacao comuns em integracoes GNRE/
NFe e, se nenhum bater, orienta a rodar `listar_operacoes_disponiveis()` (uma
chamada somente-leitura, sem efeitos colaterais) para descobrir o nome real
com o certificado do usuario antes do primeiro envio de producao.
"""

from __future__ import annotations

import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field

import requests
from lxml import etree
from zeep import Client
from zeep.cache import InMemoryCache
from zeep.transports import Transport

GNRE_LOTE_RECEPCAO_URL = os.getenv(
    "GNRE_LOTE_RECEPCAO_URL", "https://www.gnre.pe.gov.br/gnreWS/services/GnreLoteRecepcao"
)
GNRE_RESULTADO_LOTE_URL = os.getenv(
    "GNRE_RESULTADO_LOTE_URL", "https://www.gnre.pe.gov.br/gnreWS/services/GnreResultadoLote"
)
GNRE_CONFIG_UF_URL = os.getenv("GNRE_CONFIG_UF_URL", "https://www.gnre.pe.gov.br/gnreWS/services/GnreConfigUF")

# Nomes candidatos, na ordem em que serao tentados. "processar" confirmado
# como o nome real da operacao do GnreLoteRecepcao ao consultar o WSDL de
# producao com um certificado real (listar_operacoes_disponiveis() via
# /api/certificado/testar) -- os demais eram convencoes chutadas antes disso.
# GnreResultadoLote expoe "consultar" (confirmado), nao "processar".
OPERACOES_ENVIO_CANDIDATAS = ["processar", "gnreRecepcaoLote", "GnreRecepcaoLote", "recepcaoLote", "RecepcaoLote"]
OPERACOES_RESULTADO_CANDIDATAS = [
    "consultar",  # confirmado em producao: unica operacao exposta pelo GnreResultadoLote
    "processar",
    "gnreResultadoLote",
    "GnreResultadoLote",
    "resultadoLote",
    "ResultadoLote",
]


# situacaoRecepcao/codigo devolvido quando o lote foi aceito para processamento
# (observado em producao: "Lote recebido com sucesso!"). Qualquer outro codigo
# e tratado como rejeicao.
CODIGO_LOTE_RECEBIDO = "100"


class GnreClientError(Exception):
    pass


class GnreLimiteRequisicoesError(GnreClientError):
    """429 Too Many Requests do GNRE: o pedido foi barrado ANTES de ser processado
    (nenhum lote foi criado), entao repetir o envio e seguro."""


class OperacaoSoapNaoEncontradaError(GnreClientError):
    def __init__(self, tentadas: list[str], disponiveis: list[str]):
        self.tentadas = tentadas
        self.disponiveis = disponiveis
        super().__init__(
            f"Nenhuma das operacoes esperadas ({', '.join(tentadas)}) foi encontrada no WSDL. "
            f"Operacoes realmente disponiveis: {', '.join(disponiveis) or '(nao foi possivel listar)'}. "
            "Ajuste a lista de operacoes candidatas correspondente em gnre_client.py."
        )


# situacaoGuia (confirmado no XSD lote_gnre_result_v2.00.xsd):
SITUACAO_GUIA_PROCESSADA = "0"
SITUACAO_GUIA_INVALIDADA_PORTAL = "1"
SITUACAO_GUIA_INVALIDADA_UF = "2"
SITUACAO_GUIA_ERRO_COMUNICACAO = "3"


@dataclass
class ResultadoEnvioLote:
    protocolo: str | None
    resposta_bruta: str
    mensagem_rejeicao: str | None = None


@dataclass
class GuiaResultado:
    situacao: str | None
    valor_gnre: float | None
    linha_digitavel: str | None
    codigo_barras: str | None
    motivos_rejeicao: list[dict]
    data_limite_pagamento: str | None = None  # AAAA-MM-DD
    nosso_numero: str | None = None
    informacoes: list[str] = field(default_factory=list)
    receita: str | None = None  # receita da guia, quando o retorno a traz


@dataclass
class ResultadoConsultaLote:
    situacao_processo_codigo: str | None
    situacao_processo_descricao: str | None
    guias: list[GuiaResultado]
    resposta_bruta: str


@contextmanager
def _arquivos_cert_temporarios(cert_pem: bytes, key_pem: bytes):
    cert_file = tempfile.NamedTemporaryFile(suffix=".pem", delete=False)
    key_file = tempfile.NamedTemporaryFile(suffix=".pem", delete=False)
    try:
        cert_file.write(cert_pem)
        cert_file.close()
        key_file.write(key_pem)
        key_file.close()
        yield cert_file.name, key_file.name
    finally:
        os.unlink(cert_file.name)
        os.unlink(key_file.name)


# O certificado TLS do ambiente de homologacao (testegnre.pe.gov.br) nao bate
# com o proprio hostname do servidor (erro real observado: "Hostname
# mismatch, certificate is not valid for 'www.testegnre.pe.gov.br'") -- falha
# de configuracao do lado da SEFAZ-PE, comum em ambientes de teste de
# governo. So desativa a verificacao de certificado quando explicitamente
# pedido via env var, nunca por padrao (producao continua verificando).
_VERIFICAR_SSL = os.getenv("GNRE_VERIFY_SSL", "true").strip().lower() != "false"


# O zeep, sem cache, baixa o WSDL (e os XSDs que ele importa) a cada Client().
# Isso multiplica as requisicoes por tentativa e o nginx do GNRE ja respondeu
# 429 Too Many Requests. Cache em memoria no modulo: vale enquanto a instancia
# serverless estiver "quente" (varias tentativas seguidas reaproveitam).
_CACHE_WSDL = InMemoryCache(timeout=3600)

# O GNRE as vezes demora mais de 60s (ja deu "Read timed out" na consulta).
# No Vercel o limite real e o da funcao (vercel.json); no programa instalado
# nao ha esse limite.
_TIMEOUT_CARGA = int(os.getenv("GNRE_TIMEOUT_CARGA", "60"))
_TIMEOUT_OPERACAO = int(os.getenv("GNRE_TIMEOUT_OPERACAO", "120"))


def _client_mtls(wsdl_url: str, cert_path: str, key_path: str, registro: list | None = None) -> Client:
    session = requests.Session()
    session.cert = (cert_path, key_path)
    session.verify = _VERIFICAR_SSL
    if registro is not None:
        # Registra metodo/URL/status de cada requisicao desta tentativa, pra
        # diagnosticar onde o 429 acontece (WSDL x envio) sem expor segredos.
        def _registrar(resp, *a, **k):
            linha = f"{resp.request.method} {resp.url} -> {resp.status_code}"
            if resp.status_code == 429:
                # Cabecalhos de limite (Retry-After etc.) dizem quanto esperar.
                uteis = {
                    k2: v2
                    for k2, v2 in resp.headers.items()
                    if k2.lower() in ("retry-after", "date", "server", "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset")
                    or k2.lower().startswith("ratelimit")
                }
                linha += f" headers={uteis}"
            registro.append(linha)

        session.hooks["response"].append(_registrar)
    transport = Transport(session=session, cache=_CACHE_WSDL, timeout=_TIMEOUT_CARGA, operation_timeout=_TIMEOUT_OPERACAO)
    return Client(f"{wsdl_url}?wsdl", transport=transport)


def _traduzir_erro(exc: Exception, registro: list) -> GnreClientError:
    texto = str(exc)
    resumo = "; ".join(registro) if registro else "nenhuma requisicao concluida"
    if "(429)" in texto or "429 Too Many Requests" in texto:
        return GnreLimiteRequisicoesError(
            "O GNRE limitou as requisicoes (429 Too Many Requests). Aguarde alguns minutos e tente de novo "
            f"(se era um envio, nenhuma guia foi criada). Requisicoes desta tentativa: {resumo}"
        )
    return GnreClientError(f"{texto} | Requisicoes desta tentativa: {resumo}")


def _operacoes_do_client(client: Client) -> dict:
    operacoes = {}
    for service in client.wsdl.services.values():
        for port in service.ports.values():
            operacoes.update(port.binding._operations)
    return operacoes


def _resolver_operacao(client: Client, candidatas: list[str]):
    disponiveis = _operacoes_do_client(client)
    for nome in candidatas:
        if nome in disponiveis:
            return getattr(client.service, nome)
    raise OperacaoSoapNaoEncontradaError(candidatas, list(disponiveis.keys()))


def listar_operacoes_disponiveis(wsdl_url: str, cert_pem: bytes, key_pem: bytes) -> list[str]:
    """Diagnostico somente-leitura: lista as operacoes SOAP reais do WSDL
    usando o certificado do usuario. Rode isto uma vez (via /api/certificado/
    testar ou um script avulso) para confirmar os nomes antes do primeiro
    envio real."""
    with _arquivos_cert_temporarios(cert_pem, key_pem) as (cert_path, key_path):
        client = _client_mtls(wsdl_url, cert_path, key_path)
        return list(_operacoes_do_client(client).keys())


def testar_conectividade(cert_pem: bytes, key_pem: bytes) -> dict:
    """Chamada leve e sem efeitos colaterais (GnreConfigUF) so para confirmar
    que o mTLS com o certificado do usuario esta funcionando."""
    with _arquivos_cert_temporarios(cert_pem, key_pem) as (cert_path, key_path):
        client = _client_mtls(GNRE_CONFIG_UF_URL, cert_path, key_path)
        operacoes = list(_operacoes_do_client(client).keys())
        return {"ok": True, "operacoes_disponiveis": operacoes}


# Nomes de parametro candidatos, para quando a operacao exige um argumento
# nomeado em vez de posicional -- outro detalhe que so da pra confirmar com
# uma chamada real (o WSDL exige mTLS pra ser inspecionado).
_NOMES_PARAMETRO_CANDIDATOS = ("arquivoXML", "nfeDadosMsg", "xml", "arquivo", "dadosMsg", "mensagemXML")


def _chamar_operacao(operacao, xml_elemento):
    """xml_elemento deve ser um lxml.etree._Element -- o parametro de entrada
    e um xsd:any no WSDL, que o zeep so aceita como Element/dict/AnyObject,
    nunca como string (confirmado por erro real: "Any element received
    object of type 'str'...")."""
    try:
        return operacao(xml_elemento)
    except TypeError:
        for nome_param in _NOMES_PARAMETRO_CANDIDATOS:
            try:
                return operacao(**{nome_param: xml_elemento})
            except TypeError:
                continue
        raise


def _resposta_para_texto(resposta) -> str:
    """A resposta tambem e um xsd:any -- o zeep devolve um lxml.etree._Element
    cru, nao uma string. str() nesse caso so retorna o repr do objeto Python
    ("<Element {ns}Tag at 0x...>"), nao o XML serializado. Confirmado por um
    envio real: a mensagem de erro mostrava exatamente esse repr no lugar do
    XML esperado."""
    if isinstance(resposta, etree._Element):
        return etree.tostring(resposta, encoding="unicode")
    return str(resposta)


def enviar_lote(xml_lote: bytes, cert_pem: bytes, key_pem: bytes) -> ResultadoEnvioLote:
    registro: list[str] = []
    with _arquivos_cert_temporarios(cert_pem, key_pem) as (cert_path, key_path):
        try:
            client = _client_mtls(GNRE_LOTE_RECEPCAO_URL, cert_path, key_path, registro)
            operacao = _resolver_operacao(client, OPERACOES_ENVIO_CANDIDATAS)
            elemento_xml = etree.fromstring(xml_lote)
            resposta = _chamar_operacao(operacao, elemento_xml)
        except OperacaoSoapNaoEncontradaError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _traduzir_erro(exc, registro) from exc
        resposta_texto = _resposta_para_texto(resposta)
        return ResultadoEnvioLote(
            protocolo=_extrair_numero_recibo(resposta_texto),
            resposta_bruta=resposta_texto,
            mensagem_rejeicao=_extrair_mensagem_rejeicao(resposta_texto),
        )


def _extrair_mensagem_rejeicao(resposta_texto: str) -> str | None:
    """Estrutura confirmada com uma rejeicao real (TRetLote_GNRE):
    situacaoRecepcao/codigo + situacaoRecepcao/descricao."""
    try:
        root = etree.fromstring(resposta_texto.encode("utf-8"))
    except etree.XMLSyntaxError:
        return None
    situacao = root.xpath(".//*[local-name()='situacaoRecepcao']")
    if not situacao:
        return None
    codigo = situacao[0].xpath("./*[local-name()='codigo']")
    descricao = situacao[0].xpath("./*[local-name()='descricao']")
    if not descricao:
        return None
    codigo_txt = codigo[0].text if codigo else "?"
    if codigo_txt == CODIGO_LOTE_RECEBIDO:
        return None  # "Lote recebido com sucesso!" -- e aceite, nao rejeicao
    return f"GNRE rejeitou o lote (codigo {codigo_txt}): {descricao[0].text}"


def _extrair_numero_recibo(resposta_texto: str) -> str | None:
    try:
        root = etree.fromstring(resposta_texto.encode("utf-8"))
    except etree.XMLSyntaxError:
        return None
    # Resposta do envio: TRetLote_GNRE/recibo/numero. "numeroRecibo" e o nome
    # no esquema de RESULTADO/consulta, mantido como alternativa.
    found = root.xpath(".//*[local-name()='recibo']/*[local-name()='numero']")
    if not found:
        found = root.xpath(".//*[local-name()='numeroRecibo']")
    return found[0].text.strip() if found and found[0].text else None


def consultar_resultado_lote(protocolo: str, cert_pem: bytes, key_pem: bytes) -> ResultadoConsultaLote:
    registro: list[str] = []
    with _arquivos_cert_temporarios(cert_pem, key_pem) as (cert_path, key_path):
        try:
            client = _client_mtls(GNRE_RESULTADO_LOTE_URL, cert_path, key_path, registro)
            operacao = _resolver_operacao(client, OPERACOES_RESULTADO_CANDIDATAS)
            resposta = _chamar_operacao(operacao, _montar_consulta_lote(protocolo))
        except OperacaoSoapNaoEncontradaError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _traduzir_erro(exc, registro) from exc
        resposta_texto = _resposta_para_texto(resposta)
        return _parsear_resultado_lote(resposta_texto)


def _montar_consulta_lote(protocolo: str) -> etree._Element:
    """TConsLote_GNRE (xsd lote_gnre_consulta_v1.00): ambiente + numeroRecibo.
    ambiente: 1 = producao, 2 = teste (homologacao)."""
    ns = "http://www.gnre.pe.gov.br"
    ambiente = "2" if "testegnre" in GNRE_RESULTADO_LOTE_URL else "1"
    raiz = etree.Element(f"{{{ns}}}TConsLote_GNRE", nsmap={None: ns})
    etree.SubElement(raiz, f"{{{ns}}}ambiente").text = ambiente
    etree.SubElement(raiz, f"{{{ns}}}numeroRecibo").text = protocolo
    return raiz


def _parsear_resultado_lote(resposta_texto: str) -> ResultadoConsultaLote:
    """Estrutura conferida contra o XSD oficial TResultLote_GNRE
    (app/schemas/lote_gnre_result_v2.00.xsd). Usa xpath por local-name() para
    ser tolerante ao namespace/wrapper exato que o zeep devolver."""
    situacao_codigo = None
    situacao_descricao = None
    guias: list[GuiaResultado] = []

    try:
        root = etree.fromstring(resposta_texto.encode("utf-8"))
    except etree.XMLSyntaxError:
        return ResultadoConsultaLote(None, None, [], resposta_texto)

    def first(el, local_name):
        found = el.xpath(f"./*[local-name()='{local_name}']")
        return found[0] if found else None

    proc_matches = root.xpath(".//*[local-name()='situacaoProcess']")
    proc = proc_matches[0] if proc_matches else None
    if proc is not None:
        codigo_el = first(proc, "codigo")
        desc_el = first(proc, "descricao")
        situacao_codigo = codigo_el.text if codigo_el is not None else None
        situacao_descricao = desc_el.text if desc_el is not None else None

    for guia_el in root.xpath(".//*[local-name()='guia']"):
        situacao_el = first(guia_el, "situacaoGuia")
        valor_el = first(guia_el, "valorGNRE")
        linha_el = first(guia_el, "linhaDigitavel")
        cod_barras_el = first(guia_el, "codigoBarras")

        motivos = []
        for motivo_el in guia_el.xpath(".//*[local-name()='motivo']"):
            cod_el = first(motivo_el, "codigo")
            desc_el = first(motivo_el, "descricao")
            motivos.append(
                {
                    "codigo": cod_el.text if cod_el is not None else None,
                    "descricao": desc_el.text if desc_el is not None else None,
                }
            )

        limite_el = first(guia_el, "dataLimitePagamento")
        nosso_el = first(guia_el, "nossoNumero")
        informacoes = [
            i.text.strip() for i in guia_el.xpath(".//*[local-name()='informacao']") if i.text and i.text.strip()
        ]

        guias.append(
            GuiaResultado(
                data_limite_pagamento=limite_el.text.strip() if limite_el is not None and limite_el.text else None,
                nosso_numero=nosso_el.text.strip() if nosso_el is not None and nosso_el.text else None,
                informacoes=informacoes,
                situacao=situacao_el.text if situacao_el is not None else None,
                valor_gnre=float(valor_el.text) if valor_el is not None and valor_el.text else None,
                linha_digitavel=linha_el.text if linha_el is not None else None,
                codigo_barras=cod_barras_el.text if cod_barras_el is not None else None,
                motivos_rejeicao=motivos,
                receita=(
                    receita_el[0].text.strip()
                    if (receita_el := guia_el.xpath(".//*[local-name()='receita']")) and receita_el[0].text
                    else None
                ),
            )
        )

    return ResultadoConsultaLote(
        situacao_processo_codigo=situacao_codigo,
        situacao_processo_descricao=situacao_descricao,
        guias=guias,
        resposta_bruta=resposta_texto,
    )


def _ambiente_codigo(url: str) -> str:
    """1 = producao, 2 = teste (homologacao)."""
    return "2" if "testegnre" in url else "1"


def consultar_config_uf(uf: str, receita: str | None, cert_pem: bytes, key_pem: bytes) -> str:
    """GnreConfigUF/consultar (somente leitura): regras de preenchimento de uma
    UF, opcionalmente para uma receita. Retorna o XML de resposta (TConfigUf)
    como texto. Usado para descobrir quais receitas a UF aceita, em vez de
    chutar. Formato do pedido: TConsultaConfigUf (xsd consulta_config_uf_v1.00)."""
    ns = "http://www.gnre.pe.gov.br"
    raiz = etree.Element(f"{{{ns}}}TConsultaConfigUf", nsmap={None: ns})
    etree.SubElement(raiz, f"{{{ns}}}ambiente").text = _ambiente_codigo(GNRE_CONFIG_UF_URL)
    etree.SubElement(raiz, f"{{{ns}}}uf").text = uf
    if receita:
        etree.SubElement(raiz, f"{{{ns}}}receita").text = receita

    registro: list[str] = []
    with _arquivos_cert_temporarios(cert_pem, key_pem) as (cert_path, key_path):
        try:
            client = _client_mtls(GNRE_CONFIG_UF_URL, cert_path, key_path, registro)
            operacao = _resolver_operacao(client, ["consultar"])
            resposta = _chamar_operacao(operacao, raiz)
        except OperacaoSoapNaoEncontradaError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _traduzir_erro(exc, registro) from exc
    return _resposta_para_texto(resposta)
