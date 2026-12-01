import base64
import os
import threading
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import update
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.empresa_singleton import get_or_create_empresa
from app.models import BoletoExtra, Guia
from app import consulta_automatica
from app.services import certificado_manager, gnre_boleto, gnre_client, gnre_regras, gnre_xml_builder
from app.routers.xml_upload import bloqueio_da_guia, gravar_itens
from app.services import base_dupla
from app.services.difal_validator import mensagem_uf_sem_gnre_online, validar_nota
from app.services.nfe_parser import parse_nfe_xml

router = APIRouter(prefix="/api/guias", tags=["guias"])

_ENVIANDO_PARADO_SEGUNDOS = 300
# Guias que ainda nao foram aceitas pelo GNRE (sem protocolo): o valor ainda pode ser refeito.
_STATUS_RECALCULAVEIS = ("aguardando_confirmacao", "aguardando_reenvio", "erro")

_BRASILIA = timezone(timedelta(hours=-3))  # sem horario de verao desde 2019


def _hoje_brasilia():
    return datetime.now(_BRASILIA).date()


DESCRICAO_RECEITA = {
    "100102": "ICMS Consumidor Final Não Contribuinte Outra UF por Operação",
    "100129": "ICMS Fundo Estadual de Combate à Pobreza por Operação",
}


def _dados_boleto(
    guia: Guia,
    limite=None,
    nosso_numero=None,
    informacoes=None,
    extra: BoletoExtra | None = None,
    receita=None,
    valor=None,
    separado: bool | None = None,
) -> gnre_boleto.DadosBoleto:
    """Dados do boleto da guia; com `extra`, os do segundo boleto do lote (FCP a parte)."""
    nota = guia.nota_fiscal
    emitente = gnre_xml_builder.contribuinte_emitente_da_nfe(parse_nfe_xml(nota.xml_raw.encode("utf-8")))
    receita = (extra.receita if extra else receita) or gnre_xml_builder.RECEITA_DIFAL_POR_OPERACAO
    so_fcp = receita == gnre_xml_builder.RECEITA_FCP_POR_OPERACAO
    # Lote de duas guias (DIFAL e FCP separados): cada boleto mostra so o valor da sua receita.
    if separado is None:
        separado = bool(guia.boletos_extras) or extra is not None
    valor_difal, valor_fcp = guia.valor_difal, guia.valor_fcp
    if separado:
        valor_difal, valor_fcp = (0.0, guia.valor_fcp) if so_fcp else (guia.valor_difal, 0.0)
    return gnre_boleto.DadosBoleto(
        linha_digitavel=extra.linha_digitavel if extra else guia.linha_digitavel,
        valor_total=(extra.valor if extra else (valor if valor is not None else guia.valor_total)),
        uf_favorecida=guia.uf_favorecida or "",
        receita=receita,
        descricao_receita=DESCRICAO_RECEITA.get(receita, "ICMS DIFAL"),
        emitente_nome=emitente.razao_social if emitente else "",
        emitente_documento=emitente.cnpj if emitente else "",
        destinatario_nome=nota.destinatario_nome or "",
        destinatario_documento=nota.destinatario_doc or "",
        documento_origem=nota.chave_acesso,
        data_vencimento=guia.data_vencimento,
        data_limite_pagamento=limite,
        valor_difal=valor_difal,
        valor_fcp=valor_fcp,
        nosso_numero=nosso_numero or (extra.numero_guia if extra else guia.numero_guia),
        informacoes=informacoes or [],
    )


def _serializar_guia(guia: Guia) -> dict:
    nota = guia.nota_fiscal
    return {
        "id": guia.id,
        "status": guia.status,
        "uf_favorecida": guia.uf_favorecida,
        "valor_difal": guia.valor_difal,
        "valor_fcp": guia.valor_fcp,
        "valor_total": guia.valor_total,
        "numero_guia": guia.numero_guia,
        "protocolo_lote": guia.protocolo_lote,
        "data_vencimento": guia.data_vencimento.isoformat() if guia.data_vencimento else None,
        "linha_digitavel": guia.linha_digitavel,
        "tem_pdf": bool(guia.pdf_base64 or guia.linha_digitavel),
        "primeiro_boleto": {
            "receita": guia.codigo_receita_difal if guia.boletos_extras else None,
            "descricao": DESCRICAO_RECEITA.get(guia.codigo_receita_difal or "", "") if guia.boletos_extras else None,
        },
        "boletos_extras": [
            {
                "ordem": b.ordem,
                "receita": b.receita,
                "descricao": DESCRICAO_RECEITA.get(b.receita or "", b.receita),
                "valor": b.valor,
                "linha_digitavel": b.linha_digitavel,
                "tem_pdf": bool(b.pdf_base64 or b.linha_digitavel),
            }
            for b in guia.boletos_extras
        ],
        "consulta_automatica": os.getenv("GNRE_AUTO_CONSULTA") == "1",
        "metodo_calculo": "base_dupla" if base_dupla.aplica(nota.uf_origem, nota.uf_destino) else "declarado",
        "pode_recalcular": guia.status in _STATUS_RECALCULAVEIS and not guia.protocolo_lote,
        "mensagem_erro": guia.mensagem_erro,
        "criado_em": guia.criado_em.isoformat(),
        "atualizado_em": guia.atualizado_em.isoformat(),
        "nota_fiscal": {
            "id": nota.id,
            "chave_acesso": nota.chave_acesso,
            "numero": nota.numero,
            "serie": nota.serie,
            "destinatario_nome": nota.destinatario_nome,
            "destinatario_doc": nota.destinatario_doc,
            "uf_destino": nota.uf_destino,
        },
    }


@router.get("")
def listar_guias(
    uf: str | None = None,
    status: str | None = None,
    busca: str | None = None,
    db: Session = Depends(get_db),
):
    query = db.query(Guia).join(Guia.nota_fiscal)
    if uf:
        query = query.filter(Guia.uf_favorecida == uf)
    if status:
        query = query.filter(Guia.status == status)
    if busca:
        from app.models import NotaFiscal

        termo = f"%{busca}%"
        query = query.filter(
            (NotaFiscal.destinatario_nome.ilike(termo))
            | (NotaFiscal.chave_acesso.ilike(termo))
            | (Guia.numero_guia.ilike(termo))
        )

    guias = query.order_by(Guia.criado_em.desc()).all()
    return {"guias": [_serializar_guia(g) for g in guias], "total": len(guias)}


@router.get("/{guia_id}")
def detalhe_guia(guia_id: int, db: Session = Depends(get_db)):
    guia = db.get(Guia, guia_id)
    if guia is None:
        raise HTTPException(404, "Guia nao encontrada.")
    return _serializar_guia(guia)


def _carregar_cert_da_empresa(db: Session) -> tuple[bytes, bytes]:
    empresa = get_or_create_empresa(db)
    if empresa.certificado is None:
        raise ValueError("Nenhum certificado digital cadastrado. Configure em Certificado antes de emitir guias.")
    conteudo, senha = certificado_manager.carregar_certificado(empresa.certificado)
    return certificado_manager.pfx_para_pem(conteudo, senha)


@router.post("/{guia_id}/confirmar")
def confirmar_e_emitir(guia_id: int, db: Session = Depends(get_db)):
    """Gate de seguranca do fluxo: so a partir daqui um debito fiscal real e
    registrado perante a SEFAZ. O usuario ja viu o valor calculado na tela de
    revisao antes de chegar aqui."""
    guia = db.get(Guia, guia_id)
    if guia is None:
        raise HTTPException(404, "Guia nao encontrada.")
    # "enviada" sem protocolo_lote e um estado travado: o envio anterior nao
    # levantou excecao mas nao conseguimos extrair o numeroRecibo da resposta
    # -- permite tentar de novo nesse caso especifico.
    preso_sem_protocolo = guia.status == "enviada" and not guia.protocolo_lote
    # "enviando" que ficou parado (programa fechado no meio do envio) pode ser retomado.
    enviando_parado = (
        guia.status == "enviando" and (datetime.utcnow() - guia.atualizado_em).total_seconds() > _ENVIANDO_PARADO_SEGUNDOS
    )
    bloqueio = mensagem_uf_sem_gnre_online(guia.uf_favorecida)
    if bloqueio:
        raise HTTPException(400, bloqueio)
    if guia.status not in ("aguardando_confirmacao", "aguardando_reenvio", "erro") and not preso_sem_protocolo and not enviando_parado:
        if guia.status == "enviando":
            raise HTTPException(409, "Esta guia ja esta sendo enviada ao GNRE. Aguarde.")
        raise HTTPException(400, f"Guia em status '{guia.status}' nao pode ser confirmada/reenviada.")

    # Reserva atomica: so UMA requisicao consegue passar de status X para "enviando".
    # Sem isso, um duplo clique envia o lote duas vezes ao GNRE (aconteceu de verdade).
    reservada = db.execute(
        update(Guia).where(Guia.id == guia_id, Guia.status == guia.status).values(status="enviando", protocolo_lote=None)
    )
    db.commit()
    if reservada.rowcount != 1:
        raise HTTPException(409, "Esta guia ja esta sendo enviada ao GNRE. Aguarde.")
    db.refresh(guia)

    empresa = get_or_create_empresa(db)
    nota = guia.nota_fiscal

    try:
        cert_pem, key_pem = _carregar_cert_da_empresa(db)

        # A guia sai em nome de quem emitiu a NF-e (a filial), nao do CNPJ do
        # certificado. Se a nota nao trouxer os dados, cai na empresa cadastrada.
        empresa_builder = gnre_xml_builder.contribuinte_emitente_da_nfe(
            parse_nfe_xml(nota.xml_raw.encode("utf-8"))
        ) or gnre_xml_builder.ContribuinteEmitente(
            cnpj=empresa.cnpj,
            razao_social=empresa.razao_social,
            endereco=empresa.endereco,
            municipio_ibge=empresa.municipio_ibge,
            uf=empresa.uf,
            cep=empresa.cep,
            telefone=empresa.telefone,
        )
        regras_difal = gnre_regras.obter_regras(
            guia.uf_favorecida, gnre_xml_builder.RECEITA_DIFAL_POR_OPERACAO, cert_pem, key_pem
        )[0]
        guia_builder = gnre_xml_builder.GuiaParaEmitir(
            uf_destino=guia.uf_favorecida,
            chave_nfe=nota.chave_acesso,
            valor_difal=guia.valor_difal,
            valor_fcp=guia.valor_fcp,
            destinatario=gnre_xml_builder.ContribuinteDestinatario(
                documento=nota.destinatario_doc,
                nome=nota.destinatario_nome,
                municipio_ibge=nota.municipio_destino_ibge,
            ),
            data_vencimento=guia.data_vencimento,
            numero_controle=f"{nota.numero or ''}{nota.serie or ''}"[:20] or None,
            data_emissao=nota.data_emissao.date() if nota.data_emissao else None,
            numero_documento=nota.numero,
            # Vencimento = data da operacao; a data prevista de pagamento (hoje)
            # permite ao GNRE calcular juros/multa de guia paga em atraso.
            data_pagamento=_hoje_brasilia(),
            regras=regras_difal,
        )

        xml_lote = gnre_xml_builder.montar_lote_xml(empresa_builder, [guia_builder])
        resultado = gnre_client.enviar_lote(xml_lote, cert_pem, key_pem)

        if resultado.protocolo:
            guia.status = "enviada"
            guia.protocolo_lote = resultado.protocolo
            guia.mensagem_erro = None
        elif resultado.mensagem_rejeicao:
            # GNRE respondeu e recusou o lote (ex.: CNPJ do certificado nao
            # habilitado para o servico) -- nao foi aceito, entao "erro" (nao
            # "enviada") e mais correto; da pra tentar de novo via Reemitir.
            guia.status = "erro"
            guia.mensagem_erro = resultado.mensagem_rejeicao
        else:
            # O envio nao levantou excecao e nao veio nem numeroRecibo nem
            # mensagem de rejeicao reconhecida -- guarda a resposta bruta em
            # vez de descartar, senao fica impossivel diagnosticar o formato
            # real sem acesso ao ambiente de producao.
            guia.status = "enviada"
            guia.protocolo_lote = None
            guia.mensagem_erro = f"Enviado, mas sem numeroRecibo na resposta. Resposta bruta: {resultado.resposta_bruta[:1500]}"
    except (gnre_client.GnreLimiteRequisicoesError, gnre_regras.RegrasIndisponiveisError) as exc:
        # 429 (no envio ou na consulta das regras da UF): o GNRE barrou o pedido antes de
        # processar -- nenhum lote foi criado. Regras indisponiveis tambem nao enviam nada.
        # No programa instalado, tenta de novo sozinho de tempos em tempos.
        if consulta_automatica.ativa():
            guia.status = "aguardando_reenvio"
            guia.mensagem_erro = f"{exc} O programa tentara enviar de novo sozinho a cada 10 minutos."
            consulta_automatica.marcar_envio_barrado(guia.id)
        else:
            guia.status = "erro"
            guia.mensagem_erro = str(exc)
    except Exception as exc:  # noqa: BLE001 -- superficie de erro fiscal, precisa chegar ate o usuario
        guia.status = "erro"
        guia.mensagem_erro = str(exc)

    db.commit()
    db.refresh(guia)
    return _serializar_guia(guia)


_LOCK_CONSULTA = threading.Lock()  # uma consulta ao GNRE por vez (manual ou automatica)


def _receitas_esperadas(guia: Guia, qtd: int) -> list[str]:
    """Receita de cada guia devolvida, na ordem do envio (DIFAL e depois FCP)."""
    difal, fcp = gnre_xml_builder.RECEITA_DIFAL_POR_OPERACAO, gnre_xml_builder.RECEITA_FCP_POR_OPERACAO
    if qtd >= 2:
        return [difal, fcp] + [difal] * (qtd - 2)
    return [fcp if guia.valor_difal <= 0 and guia.valor_fcp > 0 else difal]


def _aplicar_resultado(guia: Guia, resultados: list) -> None:
    """Grava o retorno do GNRE. Uma guia por receita: a primeira (DIFAL) nos campos da Guia, a
    segunda (FCP a parte) em BoletoExtra. So fica 'emitida' quando TODAS foram processadas."""
    receitas = _receitas_esperadas(guia, len(resultados))
    guia.boletos_extras.clear()
    problemas: list[str] = []
    valores: list[float] = []
    for pos, res in enumerate(resultados):
        receita = res.receita or receitas[pos]
        nome = DESCRICAO_RECEITA.get(receita, receita)
        if res.situacao != gnre_client.SITUACAO_GUIA_PROCESSADA:
            motivos = "; ".join(f"{m['codigo']}: {m['descricao']}" for m in res.motivos_rejeicao)
            problemas.append(
                (f"[{nome}] " if len(resultados) > 1 else "") + (motivos or "Guia invalidada pelo Portal/UF ou erro de comunicacao.")
            )
            continue
        valor = res.valor_gnre or (guia.valor_fcp if receita == gnre_xml_builder.RECEITA_FCP_POR_OPERACAO and len(resultados) > 1 else guia.valor_difal)
        valores.append(valor)
        limite = date.fromisoformat(res.data_limite_pagamento) if res.data_limite_pagamento else None
        if pos == 0:
            guia.linha_digitavel = res.linha_digitavel
            if res.nosso_numero:
                guia.numero_guia = res.nosso_numero
            alvo = None
        else:
            alvo = BoletoExtra(ordem=pos, receita=receita, valor=valor, numero_guia=res.nosso_numero, linha_digitavel=res.linha_digitavel)
            guia.boletos_extras.append(alvo)
        try:
            pdf = gnre_boleto.gerar_pdf(
                _dados_boleto(
                    guia, limite, res.nosso_numero, res.informacoes, extra=alvo, receita=receita, valor=valor,
                    separado=len(resultados) > 1,
                )
            )
            codificado = base64.b64encode(pdf).decode("ascii")
            if alvo is None:
                guia.pdf_base64 = codificado
            else:
                alvo.pdf_base64 = codificado
        except Exception as exc_pdf:  # noqa: BLE001 -- a guia ja esta emitida; o PDF pode ser refeito depois
            problemas.append(f"Guia emitida, mas nao foi possivel montar o PDF: {exc_pdf}")

    todas_ok = len(valores) == len(resultados)
    if todas_ok:
        guia.status = "emitida"
        guia.valor_total = round(sum(valores), 2)  # inclui juros/multa se houver
    else:
        guia.status = "erro"
        if valores:
            problemas.append("Atencao: a outra guia deste lote foi emitida; confira antes de reenviar para nao duplicar.")
    guia.mensagem_erro = "; ".join(problemas) or None


def consultar_e_atualizar(db: Session, guia: Guia) -> None:
    """Consulta o resultado do lote no GNRE e atualiza a guia (emitida/erro/aviso).
    Usada pelo botao "Atualizar Status" e pela consulta automatica."""
    with _LOCK_CONSULTA:
        try:
            cert_pem, key_pem = _carregar_cert_da_empresa(db)
            resultado = gnre_client.consultar_resultado_lote(guia.protocolo_lote, cert_pem, key_pem)

            if not resultado.guias:
                if resultado.situacao_processo_codigo == "404":
                    # GNRE: "Erro no processamento do lote. Enviar o lote novamente." -- definitivo:
                    # o lote nao gerou guia. Libera para recalcular/reemitir em vez de consultar para sempre.
                    guia.status = "erro"
                    guia.mensagem_erro = (
                        f"O GNRE recusou o lote {guia.protocolo_lote} no processamento (codigo 404: "
                        f"{resultado.situacao_processo_descricao or 'Erro no processamento do lote'}). "
                        "Nenhuma guia foi gerada: use Reemitir (novo envio)."
                    )
                    guia.protocolo_lote = None
                elif resultado.situacao_processo_descricao:
                    guia.mensagem_erro = (
                        f"Sem guia no retorno ainda (codigo {resultado.situacao_processo_codigo}: "
                        f"{resultado.situacao_processo_descricao})."
                    )
                else:
                    # Formato de resposta nao reconhecido -- mostra o bruto pra diagnosticar.
                    guia.mensagem_erro = f"Resposta da consulta nao reconhecida. Resposta bruta: {resultado.resposta_bruta[:1200]}"
            else:
                _aplicar_resultado(guia, resultado.guias)
        except Exception as exc:  # noqa: BLE001
            guia.mensagem_erro = str(exc)

    db.commit()
    db.refresh(guia)


@router.post("/{guia_id}/atualizar-status")
def atualizar_status(guia_id: int, db: Session = Depends(get_db)):
    guia = db.get(Guia, guia_id)
    if guia is None:
        raise HTTPException(404, "Guia nao encontrada.")
    # Tambem permite consultar guia em "erro" que tem protocolo: o lote pode ter
    # sido aceito pelo GNRE mesmo que a tela tenha ficado em erro (ex.: timeout na consulta).
    if guia.status not in ("enviada", "erro") or not guia.protocolo_lote:
        raise HTTPException(400, "Guia ainda nao foi enviada ao GNRE (sem protocolo de lote).")

    consultar_e_atualizar(db, guia)
    return _serializar_guia(guia)


@router.post("/{guia_id}/reemitir")
def reemitir(guia_id: int, db: Session = Depends(get_db)):
    guia = db.get(Guia, guia_id)
    if guia is None:
        raise HTTPException(404, "Guia nao encontrada.")
    if guia.status != "erro":
        raise HTTPException(400, "So e possivel reemitir guias em status de erro.")
    guia.status = "aguardando_confirmacao"
    guia.mensagem_erro = None
    db.commit()
    db.refresh(guia)
    return _serializar_guia(guia)


@router.post("/{guia_id}/recalcular")
def recalcular(guia_id: int, db: Session = Depends(get_db)):
    """Refaz o valor da guia a partir do XML guardado, com as regras de calculo atuais
    (ex.: base dupla para notas de SP e CE). So vale para guia que o GNRE ainda nao aceitou."""
    guia = db.get(Guia, guia_id)
    if guia is None:
        raise HTTPException(404, "Guia nao encontrada.")
    if guia.status not in _STATUS_RECALCULAVEIS or guia.protocolo_lote:
        raise HTTPException(400, "So e possivel recalcular guias que ainda nao foram enviadas e aceitas pelo GNRE.")
    nota = guia.nota_fiscal
    nfe = parse_nfe_xml(nota.xml_raw.encode("utf-8"))
    validacao = validar_nota(nfe)
    for item in list(nota.itens):
        db.delete(item)
    db.flush()
    gravar_itens(db, nota, nfe, validacao)

    bloqueio = bloqueio_da_guia(nota.uf_destino, validacao)
    guia.valor_difal = validacao.valor_difal_total
    guia.valor_fcp = validacao.valor_fcp_total
    guia.valor_total = round(validacao.valor_difal_total + validacao.valor_fcp_total, 2)
    guia.codigo_receita_difal = gnre_xml_builder.RECEITA_DIFAL_POR_OPERACAO if guia.valor_difal > 0 else None
    guia.codigo_receita_fcp = gnre_xml_builder.RECEITA_FCP_POR_OPERACAO if guia.valor_fcp > 0 else None
    guia.status = "erro" if bloqueio else "aguardando_confirmacao"
    guia.mensagem_erro = bloqueio
    db.commit()
    db.refresh(guia)
    resposta = _serializar_guia(guia)
    resposta["avisos"] = validacao.avisos + [a for i in validacao.itens for a in i.avisos]
    return resposta


@router.get("/{guia_id}/pdf")
@router.get("/{guia_id}/pdf/{ordem}")
def baixar_pdf(guia_id: int, ordem: int = 0, db: Session = Depends(get_db)):
    """ordem 0 = boleto principal (DIFAL); 1 = segundo boleto do lote (FCP a parte)."""
    guia = db.get(Guia, guia_id)
    if guia is None:
        raise HTTPException(404, "Guia nao encontrada.")
    extra = next((b for b in guia.boletos_extras if b.ordem == ordem), None) if ordem else None
    if ordem and extra is None:
        raise HTTPException(404, "Esta guia nao tem esse boleto.")
    fonte = extra or guia
    if fonte.pdf_base64:
        conteudo = base64.b64decode(fonte.pdf_base64)
    elif fonte.linha_digitavel:
        try:
            conteudo = gnre_boleto.gerar_pdf(_dados_boleto(guia, extra=extra))
        except gnre_boleto.BoletoInvalidoError as exc:
            raise HTTPException(422, str(exc)) from exc
    else:
        raise HTTPException(404, "Boleto ainda nao disponivel: a guia ainda nao foi emitida pelo GNRE.")
    sufixo = f"-fcp" if extra else ""
    return Response(
        content=conteudo,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="gnre-{guia.uf_favorecida}-{guia.id}{sufixo}.pdf"'},
    )
