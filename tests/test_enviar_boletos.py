"""Todos os dados são fictícios; PDFs, Pix e linhas digitáveis são gerados na hora."""

import email
import html
import imaplib
import io
import json
import re
import tempfile
from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path

import pikepdf
import pytest
import requests
from conftest import SENHA

import enviar_boletos as eb
import parsers
import telegram_client as tc
from state import Estado, hash_id

HOJE = date(2026, 3, 1)


def brt(ano, mes, dia, hora=9):
    return datetime(ano, mes, dia, hora, 15, tzinfo=eb.FUSO)


DIA_17 = brt(2026, 3, 17)


# ------------------------------------------------------------------- geradores


def tlv(tag, valor):
    return f"{tag}{len(valor):02d}{valor}"


def gerar_pix(nome="CEMIG DISTRIBUICAO SA", valor="123.45"):
    conta = tlv("00", "br.gov.bcb.pix") + tlv("25", "pix.exemplo.com/qr/abc123")
    corpo = (
        tlv("00", "01")
        + tlv("01", "12")
        + tlv("26", conta)
        + tlv("52", "0000")
        + tlv("53", "986")
        + tlv("54", valor)
        + tlv("58", "BR")
        + tlv("59", nome)
        + tlv("60", "BELO HORIZONTE")
        + tlv("62", tlv("05", "FICTICIO1"))
        + "6304"
    )
    return corpo + parsers.crc16(corpo)


def gerar_boleto(agencia="4459", conta="037554", banco="341", fator="1399", valor="0000015075"):
    livre = "109" + "12345678" + "0" + agencia + conta + "000"
    dac = parsers.dac_boleto(banco + "9" + fator + valor + livre)
    c1, c2, c3 = banco + "9" + livre[:5], livre[5:15], livre[15:]
    return (
        f"{c1}{parsers.mod10(c1)}{c2}{parsers.mod10(c2)}{c3}{parsers.mod10(c3)}{dac}{fator}{valor}"
    )


def formatar(l):
    return f"{l[:5]}.{l[5:10]} {l[10:15]}.{l[15:21]} {l[21:26]}.{l[26:32]} {l[32]} {l[33:]}"


def gerar_arrecadacao(valor="00000012345", segmento="3"):
    resto = valor + "9999" + "0" * 25
    inicio = f"8{segmento}6"
    barra = inicio + str(parsers.mod10(inicio + resto)) + resto
    blocos = [barra[i : i + 11] for i in range(0, 44, 11)]
    return " ".join(f"{b}-{parsers.mod10(b)}" for b in blocos)


def gerar_pdf(*paginas, senha=None):
    pdf = pikepdf.new()
    for texto in paginas:
        pagina = pdf.add_blank_page(page_size=(900, 800))
        fonte = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Courier,
                Encoding=pikepdf.Name.WinAnsiEncoding,
            )
        )
        pagina.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=fonte))
        linhas = [re.sub(r"([\\()])", r"\\\1", l) for l in texto.split("\n")]
        ops = "BT /F1 8 Tf 12 TL 20 760 Td " + " ".join(f"({l}) Tj T*" for l in linhas) + " ET"
        pagina.Contents = pdf.make_stream(ops.encode("latin-1"))
    saida = io.BytesIO()
    cripto = pikepdf.Encryption(owner="dono-ficticio", user=senha, R=6) if senha else False
    pdf.save(saida, encryption=cripto)
    return saida.getvalue()


def gerar_xml(emitente="BESS TECIDOS LTDA"):
    return (
        f'<?xml version="1.0"?><nfeProc xmlns="http://www.portalfiscal.inf.br/nfe"><NFe>'
        f"<infNFe><ide><nNF>4321</nNF></ide><emit><xNome>{emitente}</xNome></emit></infNFe>"
        f"</NFe></nfeProc>"
    ).encode()


AR_OK = (
    'mx.google.com; dkim=pass header.i=@cemig.com.br header.s=s1 header.b="aB/c+d"; '
    "spf=pass (google.com: domain of x@cemig.com.br designates 192.0.2.1 as permitted "
    "sender) smtp.mailfrom=x@cemig.com.br; dmarc=pass (p=NONE) header.from=cemig.com.br"
)


def gerar_email(
    anexos=(),
    de="Conta <conta@cemig.com.br>",
    ar=AR_OK,
    mid="<a@exemplo.com>",
    assunto="Sua fatura",
    data="Sun, 01 Mar 2026 10:00:00 -0300",
):
    m = EmailMessage()
    if ar:
        m["Authentication-Results"] = ar
    m["From"], m["Subject"], m["Message-ID"] = de, assunto, mid
    m["Date"] = data
    m.set_content("corpo")
    for nome, dados in anexos:
        m.add_attachment(dados, maintype="application", subtype="octet-stream", filename=nome)
    return email.message_from_bytes(m.as_bytes())


class FakeTelegram(tc.Telegram):
    """Telegram de verdade até a chamada HTTP, que é registrada em vez de enviada."""

    def __init__(self, falhar=False, updates=()):
        self.silencioso, self.falhar, self.updates = False, falhar, list(updates)
        self.docs, self.msgs, self.chamadas = [], [], []
        self.erros = {}  # método -> ErroEnvio
        self.proximo_id = 100

    def _post(self, metodo, dados, arquivo=None):
        if self.falhar and metodo.startswith("send"):
            raise tc.ErroEnvio(f"{metodo}: HTTP 500", 500)
        self.chamadas.append((metodo, dados))
        if metodo in self.erros:
            raise self.erros[metodo]
        if metodo == "getUpdates":
            return [u for u in self.updates if u["update_id"] >= dados.get("offset", 0)]
        if metodo == "sendDocument":
            self.docs.append((dados["chat_id"], *arquivo, dados["caption"]))
        elif metodo == "sendMessage":
            self.msgs.append((dados["chat_id"], dados["text"]))
        else:
            return True
        self.proximo_id += 1
        return {"message_id": self.proximo_id}

    def de(self, metodo):
        return [d for m, d in self.chamadas if m == metodo]


def enviar(p, cfg, tg, agora=DIA_17):
    estado = Estado(Path(tempfile.mkdtemp()) / "state.json")
    return eb.processar_email(p, "a" * 64, estado, cfg, tg, agora)


class FakeCaixa:
    def __init__(self, *emails):
        self.emails = {str(i): m for i, m in enumerate(emails, 1)}

    def listar(self):
        return [(u, hash_id(m["Message-ID"])) for u, m in self.emails.items()]

    def baixar(self, uid):
        return self.emails[uid]


# ------------------------------------------------------------------------- Pix


def test_crc16_vetor_padrao():
    assert parsers.crc16("123456789") == "29B1"


def test_pix_valido_preserva_espacos():
    payload = gerar_pix("CEMIG  DISTRIBUICAO SA")  # dois espaços seguidos
    pix = parsers.validar_pix(payload + " texto depois")
    assert pix.payload == payload
    assert pix.nome == "CEMIG  DISTRIBUICAO SA"


def test_pix_adulterado_ou_sem_nome():
    bom = gerar_pix()
    assert parsers.validar_pix(bom.replace("123.45", "923.45")) is None
    assert parsers.validar_pix(bom.replace("CEMIG D", "CEMIGD ")) is None
    assert parsers.validar_pix(gerar_pix(nome=" ")) is None
    assert parsers.validar_pix(bom[:40]) is None


@pytest.mark.parametrize("no_espaco", [True, False])
def test_pix_quebrado_em_linhas(no_espaco):
    payload = gerar_pix()
    i = payload.index("CEMIG") + 5
    # A quebra substitui o espaço, ou cai no meio de uma palavra.
    quebrado = (
        payload[:i] + "\n" + payload[i + 1 :]
        if no_espaco
        else payload[: i - 2] + "\n" + payload[i - 2 :]
    )
    achados, invalido = parsers.extrair_pix("Pague:\n" + quebrado + "\nObrigado")
    assert [p.payload for p in achados] == [payload]
    assert not invalido


def test_pix_invalido_e_sinalizado():
    assert parsers.extrair_pix(gerar_pix()[:-4] + "0000")[1] is True


# ------------------------------------------------------------- linha digitável


def test_dac_conta_bess_calculado_a_mao():
    assert parsers.mod10("445903755") == 4


def test_boleto_bess():
    l = parsers.ler_boleto(gerar_boleto(), HOJE)
    assert (l.valor, l.conta_bess) == ("150.75", True)
    assert l.vencimento == date(2026, 3, 28)  # 22/02/2025 (fator 1000) + 399 dias


@pytest.mark.parametrize("troca", [{"agencia": "4458"}, {"conta": "037555"}, {"banco": "237"}])
def test_boleto_de_outra_conta(troca):
    assert parsers.ler_boleto(gerar_boleto(**troca), HOJE).conta_bess is False


def test_boleto_com_digito_trocado():
    l = gerar_boleto()
    for i in range(47):
        assert parsers.ler_boleto(l[:i] + str((int(l[i]) + 1) % 10) + l[i + 1 :], HOJE) is None


def test_fator_de_vencimento_reiniciado():
    assert parsers.vencimento_do_fator(1000, date(2025, 2, 1)) == date(2025, 2, 22)
    assert parsers.vencimento_do_fator(9999, date(2025, 2, 1)) == date(2025, 2, 21)
    assert parsers.vencimento_do_fator(0, HOJE) is None


def test_arrecadacao():
    linha = gerar_arrecadacao()
    (l,) = parsers.extrair_arrecadacao(f"Codigo: {linha}\n", "3")
    assert l.valor == "123.45" and len(l.digitos) == 48
    for i in range(48):
        trocado = l.digitos[:i] + str((int(l.digitos[i]) + 1) % 10) + l.digitos[i + 1 :]
        assert parsers.ler_arrecadacao(trocado, "3") is None


# ---------------------------------------------------------------- autenticação


def test_autenticacao_direta():
    a = parsers.avaliar_autenticacao(gerar_email())
    assert a.confiavel and a.dominio == "cemig.com.br"


def test_encaminhamento_automatico_mantem_dkim():
    ar = (
        "mx.google.com; dkim=pass header.i=@cemig.com.br; arc=pass (i=1 dkim=pass); "
        "spf=fail (google.com: nope) smtp.mailfrom=x@cemig.com.br"
    )
    a = parsers.avaliar_autenticacao(gerar_email(ar=ar))
    assert a.status == "ok" and "encaminhado" in a.texto


def test_encaminhado_com_dkim_quebrado_so_arc():
    ar = (
        "mx.google.com; dkim=fail header.i=@cemig.com.br; "
        "arc=pass (i=1 dkim=pass dkdomain=cemig.com.br); spf=pass smtp.mailfrom=r@lista.example"
    )
    a = parsers.avaliar_autenticacao(gerar_email(ar=ar))
    assert a.status == "arc" and not a.confiavel


def test_encaminhado_manualmente_por_voce():
    ar = "mx.google.com; dkim=pass header.i=@exemplo.com; spf=pass smtp.mailfrom=eu@exemplo.com"
    a = parsers.avaliar_autenticacao(gerar_email(de="eu@exemplo.com", ar=ar), {"eu@exemplo.com"})
    assert a.status == "encaminhado_por_voce"


@pytest.mark.parametrize(
    "ar",
    [
        None,
        "mx.falso.example; dkim=pass header.i=@cemig.com.br",
        "mx.google.com; dkim=pass header.i=@golpe.example; spf=pass smtp.mailfrom=a@golpe.example",
        "mx.google.com; spf=fail (x; dkim=pass header.i=@cemig.com.br) smtp.mailfrom=a@golpe.example",
        'mx.google.com; spf=fail smtp.mailfrom="a; dkim=pass header.i=@cemig.com.br "@golpe.example',
        "mx.google.com; dkim=pass header.i=@fakecemig.com.br",
    ],
)
def test_autenticacao_forjada(ar):
    assert parsers.avaliar_autenticacao(gerar_email(ar=ar)).status == "nao_verificado"


def test_so_vale_o_primeiro_cabecalho():
    m = gerar_email(ar="mx.google.com; dkim=none")
    m["Authentication-Results"] = AR_OK  # entra abaixo do verdadeiro
    assert not parsers.avaliar_autenticacao(m).confiavel


# ------------------------------------------------------------------ documentos


def test_cemig_encriptada(cfg):
    pix, linha = gerar_pix(), gerar_arrecadacao()
    pdf = gerar_pdf(f"CEMIG DISTRIBUICAO\n{linha}\n{pix}", senha=SENHA)
    with pytest.raises(pikepdf.PasswordError):
        pikepdf.open(io.BytesIO(pdf))
    (doc,) = parsers.preparar(gerar_email([("conta.pdf", pdf)]), cfg).docs
    assert doc.tipo == "cemig"
    assert doc.codigos == [pix, re.sub(r"\D", "", linha)]
    with pikepdf.open(io.BytesIO(doc.dados)) as aberto:
        assert not aberto.is_encrypted


def test_senha_errada_vira_falha(cfg):
    p = parsers.preparar(gerar_email([("conta.pdf", gerar_pdf("CEMIG", senha="outra"))]), cfg)
    assert p.docs == [] and "senha" in p.falhas[0]
    tg = FakeTelegram()
    assert enviar(p, cfg, tg) is False
    assert [c for c, _ in tg.msgs] == ["willian"]


def test_pix_de_outro_recebedor_nao_e_enviado(cfg):
    pdf = gerar_pdf("CEMIG DISTRIBUICAO\n" + gerar_pix("FULANO FICTICIO"), senha=SENHA)
    (doc,) = parsers.preparar(gerar_email([("c.pdf", pdf)]), cfg).docs
    assert doc.codigos == [] and any("recebedor" in a for a in doc.avisos)


AR_GOLPE = "mx.google.com; dkim=pass header.i=@golpe.example"


@pytest.mark.parametrize("senha", [None, SENHA])
@pytest.mark.parametrize("de, ar", [("x@cemig.com.br", None), ("x@golpe.example", AR_GOLPE)])
def test_cemig_sem_prova_de_origem_nao_envia_codigos(cfg, senha, de, ar):
    pdf = gerar_pdf("CEMIG DISTRIBUICAO\n" + gerar_pix(), senha=senha)
    (doc,) = parsers.preparar(gerar_email([("c.pdf", pdf)], de=de, ar=ar), cfg).docs
    assert doc.codigos == [] and "Origem não comprovada" in doc.avisos[0]


def test_bess_separa_danfe_boleto_e_xml(cfg):
    boleto = gerar_boleto()
    junto = gerar_pdf(
        "DANFE\nBESS TECIDOS LTDA",
        "continuacao dos itens",
        "BESS TECIDOS LTDA\nRecibo do Pagador\n" + formatar(boleto),
    )
    p = parsers.preparar(
        gerar_email(
            [("n.xml", gerar_xml()), ("nota.pdf", junto)],
            de="nf@besstecidos.com.br",
            ar="mx.google.com; dkim=pass header.i=@besstecidos.com.br",
        ),
        cfg,
    )
    assert [d.tipo for d in p.docs] == ["boleto", "danfe", "xml"]
    assert [len(pikepdf.open(io.BytesIO(d.dados)).pages) for d in p.docs[:2]] == [1, 2]
    assert p.docs[0].codigos == [boleto]
    tg = FakeTelegram()
    assert enviar(p, cfg, tg)
    assert [d[0] for d in tg.docs] == ["mae", "mae", "chat-xml"]
    assert tg.msgs == [("mae", f"<code>{boleto}</code>")]


@pytest.mark.parametrize("dominio, envia_pix", [("bess.example", True), ("golpe.example", False)])
def test_pix_da_bess_exige_dominio_configurado(cfg, dominio, envia_pix):
    cfg.dominios_bess = frozenset({"bess.example"})
    boleto, pix = gerar_boleto(), gerar_pix("BESS TECIDOS LTDA")
    pdf = gerar_pdf(f"BESS TECIDOS\n{formatar(boleto)}\n{pix}")
    ar = f"mx.google.com; dkim=pass header.i=@{dominio}"
    (doc,) = parsers.preparar(gerar_email([("b.pdf", pdf)], de=f"nf@{dominio}", ar=ar), cfg).docs
    assert doc.codigos == ([pix, boleto] if envia_pix else [boleto])


def test_pix_malicioso_tem_limite_de_tentativas(monkeypatch):
    chamadas = []
    monkeypatch.setattr(parsers, "validar_pix", lambda t: chamadas.append(1))
    assert parsers.extrair_pix("000201\n" * 5000) == ([], True)
    assert len(chamadas) == parsers.MAX_TENTATIVAS_PIX


def test_pdf_com_paginas_demais_vira_falha(cfg):
    pdf = gerar_pdf(*["x"] * (parsers.MAX_PAGINAS + 1))
    assert parsers.preparar(gerar_email([("g.pdf", pdf)]), cfg).falhas


AMBIENTE = {
    "GMAIL_USER": "Eu@exemplo.com",
    "GMAIL_APP_PASSWORD": "x",
    "CEMIG_PDF_PASS": "x",
    "TELEGRAM_BOT_TOKEN": "x",
}


def test_config_do_ambiente():
    c = parsers.Config.do_ambiente(
        AMBIENTE
        | {
            "ENCAMINHADORES": "b@exemplo.com, ",
            "TELEGRAM_CHAT_XML": "",
            "DOMINIOS_CEMIG": "",
            "TELEGRAM_CHAT_WILLIAN": "w",
            "TELEGRAM_CHAT_MAE": "m",
            "TELEGRAM_CHAT_ID": "reserva",
        }
    )
    assert c.encaminhadores == {"eu@exemplo.com", "b@exemplo.com"}
    assert c.dominios_cemig == {"cemig.com.br"} and c.dominios_bess == {"besstecidos.com.br"}
    assert (c.chat_willian, c.chat_mae, c.chat_xml) == ("w", "m", None)


@pytest.mark.parametrize(
    "chats, esperado",
    [
        ({"TELEGRAM_CHAT_ID": "r"}, ("r", "r")),
        (
            {"TELEGRAM_CHAT_ID": "r", "TELEGRAM_CHAT_MAE": "m", "TELEGRAM_CHAT_WILLIAN": ""},
            ("r", "m"),
        ),
        ({"TELEGRAM_CHAT_WILLIAN": "w", "TELEGRAM_CHAT_MAE": "m"}, ("w", "m")),
    ],
)
def test_chat_id_e_so_reserva(chats, esperado):
    c = parsers.Config.do_ambiente(AMBIENTE | chats)
    assert (c.chat_willian, c.chat_mae) == esperado


def test_sem_destino_e_erro():
    with pytest.raises(SystemExit, match="TELEGRAM_CHAT_MAE"):
        parsers.Config.do_ambiente(AMBIENTE | {"TELEGRAM_CHAT_WILLIAN": "w"})


def email_de(dominio, pdf, **kw):
    return gerar_email(
        [("conta.pdf", pdf)],
        de=f"conta@{dominio}",
        ar=f"mx.google.com; dkim=pass header.i=@{dominio}",
        **kw,
    )


@pytest.mark.parametrize(
    "tipo, dominio, recebedor, segmento, chat",
    [
        ("copasa", "copasa.com.br", "COPASA MG", "2", "willian"),
        ("copasa", "copasa.com.br", "SPPM ARRECADACAO", "2", "willian"),
        ("algar", "algar.com.br", "ALGAR TELECOM SA", "4", "mae"),
        ("cemig", "cemig.com.br", "CEMIG DISTRIBUICAO SA", "3", "mae"),
    ],
)
def test_concessionarias_e_destinos(cfg, tipo, dominio, recebedor, segmento, chat):
    pix, linha = gerar_pix(recebedor), gerar_arrecadacao(segmento=segmento)
    pdf = gerar_pdf(f"{tipo.upper()}\n{linha}\n{pix}")
    p = parsers.preparar(email_de(dominio, pdf), cfg)
    assert [d.tipo for d in p.docs] == [tipo]
    assert p.docs[0].codigos == [pix, re.sub(r"\D", "", linha)] and not p.docs[0].avisos
    tg = FakeTelegram()
    assert enviar(p, cfg, tg)
    assert {d[0] for d in tg.docs} | {m[0] for m in tg.msgs} == {chat}
    # O mesmo PDF vindo de outro domínio não leva códigos.
    (falso,) = parsers.preparar(email_de("golpe.example", pdf), cfg).docs
    assert (falso.codigos, falso.destino) == ([], "willian")
    tg = FakeTelegram()
    enviar(parsers.preparar(email_de("golpe.example", pdf), cfg), cfg, tg)
    assert tg.docs[0][0] == "willian" and "NÃO conferida" in tg.docs[0][3] and tg.msgs == []


@pytest.mark.parametrize("tipo", ["copasa", "algar"])
def test_recebedor_e_segmento_de_outra_empresa_sao_recusados(cfg, tipo):
    pdf = gerar_pdf(f"{tipo.upper()}\n{gerar_arrecadacao(segmento='3')}\n{gerar_pix('CEMIG SA')}")
    (doc,) = parsers.preparar(email_de(f"{tipo}.com.br", pdf), cfg).docs
    assert doc.codigos == [] and any("recebedor" in a for a in doc.avisos)


def test_conta_que_cita_outra_empresa_segue_o_remetente(cfg):
    pdf = gerar_pdf("COPASA\nAviso: CEMIG CEMIG CEMIG")
    assert parsers.preparar(email_de("copasa.com.br", pdf), cfg).docs[0].tipo == "copasa"


@pytest.mark.parametrize(
    "nome", ["BESS TECIDOS LTDA", "Bess Comércio de Tecidos Ltda", "BESS COM. DE TECIDOS"]
)
def test_nomes_da_bess(cfg, nome):
    assert parsers.doc_xml(gerar_xml(nome), "a.xml") is not None
    for dominio, destino in (("besstecidos.com.br", "mae"), ("golpe.example", "willian")):
        (doc,) = parsers.preparar(email_de(dominio, gerar_pdf(f"DANFE\n{nome}")), cfg).docs
        assert (doc.tipo, doc.destino) == ("danfe", destino)


def test_boleto_bess_sem_remetente_comprovado(cfg):
    bom = f"BESS TECIDOS\n{formatar(gerar_boleto())}"
    for extra in (
        "",
        "\n" + gerar_pix("BESS TECIDOS"),
        "\n" + formatar(gerar_boleto(conta="999997")),
    ):
        (doc,) = parsers.preparar(email_de("golpe.example", gerar_pdf(bom + extra)), cfg).docs
        assert (doc.codigos, doc.destino) == ([gerar_boleto()], "willian")
        assert any("Origem não comprovada" in a for a in doc.avisos)
    outra = gerar_pdf("BESS TECIDOS\n" + formatar(gerar_boleto(conta="999997")))
    assert parsers.preparar(email_de("besstecidos.com.br", outra), cfg).docs[0].destino == "willian"


def test_pix_da_bess_com_dominio_padrao(cfg):
    boleto, pix = gerar_boleto(), gerar_pix("BESS COMERCIO DE TECIDOS")
    pdf = gerar_pdf(f"BESS COMERCIO DE TECIDOS\n{formatar(boleto)}\n{pix}")
    assert parsers.preparar(email_de("besstecidos.com.br", pdf), cfg).docs[0].codigos == [
        pix,
        boleto,
    ]


@pytest.mark.parametrize(
    "texto",
    [
        "Loja Ficticia",
        "DANFE\nLoja Ficticia",
        "Loja Ficticia\n" + formatar(gerar_boleto(conta="999997")),
    ],
)
def test_nao_identificado_vai_para_willian(cfg, texto):
    tg = FakeTelegram()
    enviar(parsers.preparar(gerar_email([("x.pdf", gerar_pdf(texto))]), cfg), cfg, tg)
    assert [d[0] for d in tg.docs] == ["willian"] and tg.msgs == []


def test_xml_ignorado_sem_chat_xml(cfg):
    cfg.chat_xml = None
    p = parsers.preparar(gerar_email([("n.xml", gerar_xml())]), cfg)
    tg = FakeTelegram()
    assert enviar(p, cfg, tg)
    assert tg.docs == [] and tg.msgs == []


def test_boleto_de_outra_conta_nao_envia_linha(cfg):
    pdf = gerar_pdf("BESS TECIDOS\nFicha de Compensacao\n" + formatar(gerar_boleto(conta="999997")))
    (doc,) = parsers.preparar(gerar_email([("b.pdf", pdf)]), cfg).docs
    assert doc.codigos == [] and "outra conta" in doc.avisos[0]


def test_xml_de_terceiro_ou_com_entidade():
    assert parsers.doc_xml(gerar_xml("OUTRA EMPRESA"), "a.xml") is None
    assert parsers.doc_xml(b'<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>', "a.xml") is None
    assert parsers.doc_xml(b"<quebrado", "a.xml") is None


# --------------------------------------------------------------------- legenda


def test_legenda_corta_antes_do_html():
    veneno = '<b>&"😀' * 400
    legenda = tc.montar_legenda(veneno, [("A & B", veneno, 900), ("C", veneno, 900)], [veneno] * 9)
    visivel = html.unescape(re.sub(r"</?b>", "", legenda))
    assert parsers.tamanho(visivel) <= 1024
    assert re.sub(r"</?b>|&(amp|lt|gt);", "", legenda).count("<") == 0
    assert legenda.count("<b>") == legenda.count("</b>")
    assert not re.search(r"&(?!(amp|lt|gt);)", legenda)


def test_codigo_isolado_preserva_espacos(monkeypatch, cfg):
    enviados = []
    tg = tc.Telegram(cfg)
    monkeypatch.setattr(
        tg, "_post", lambda metodo, dados, arquivo=None: enviados.append(dados) or {"message_id": 1}
    )
    payload = gerar_pix("CEMIG  A & B")
    tg.codigo("chat", payload)
    texto = enviados[0]["text"]
    assert html.unescape(texto.removeprefix("<code>").removesuffix("</code>")) == payload


def test_erro_de_rede_nao_vaza_token(monkeypatch, cfg):
    def explode(url, **_):
        raise requests.ConnectionError(url)

    monkeypatch.setattr(requests, "post", explode)
    with pytest.raises(tc.ErroEnvio) as e:
        tc.Telegram(cfg).mensagem("chat", "oi")
    assert "TOKEN-FICTICIO" not in str(e.value)


# ----------------------------------------------------------------------- fluxo


def email_cemig(mid, **kw):
    return gerar_email([("c.pdf", gerar_pdf("CEMIG\n" + gerar_pix(), senha=SENHA))], mid=mid, **kw)


def test_novos_deduplica(tmp_path, cfg):
    state = tmp_path / "state.json"
    state.write_text("[]")
    caixa, tg = (
        FakeCaixa(email_cemig("<1@x>"), email_cemig("<1@x>"), email_cemig("<2@x>")),
        FakeTelegram(),
    )
    assert eb.executar("novos", cfg, caixa, tg, state, DIA_17) == 0
    assert eb.executar("novos", cfg, caixa, tg, state, DIA_17) == 0
    assert len(tg.docs) == 2
    assert json.loads(state.read_text("utf-8"))["vistos"] == sorted(
        [hash_id("<1@x>"), hash_id("<2@x>")]
    )


def test_email_que_trava_e_avisado_e_nao_bloqueia_a_fila(tmp_path, cfg, monkeypatch):
    state, tg = tmp_path / "state.json", FakeTelegram()
    state.write_text("[]")
    original = eb.preparar_isolado
    monkeypatch.setattr(
        eb,
        "preparar_isolado",
        lambda m, c: original(m, c, 0 if m["Message-ID"] == "<trava@x>" else 60),
    )
    caixa = FakeCaixa(email_cemig("<trava@x>"), email_cemig("<bom@x>"))
    for _ in range(2):
        assert eb.executar("novos", cfg, caixa, tg, state, DIA_17) == 0
    assert len(tg.docs) == 1 and sum("travou" in t for _, t in tg.msgs) == 1


def test_falha_no_telegram_nao_marca_como_visto(tmp_path, cfg):
    state, caixa = tmp_path / "state.json", FakeCaixa(email_cemig("<1@x>"))
    state.write_text("[]")
    assert eb.executar("novos", cfg, caixa, FakeTelegram(True), state, DIA_17) == 1
    assert json.loads(state.read_text("utf-8"))["vistos"] == []
    tg = FakeTelegram()  # no dia seguinte, recupera sozinho
    assert eb.executar("novos", cfg, caixa, tg, state, brt(2026, 3, 18)) == 0
    assert len(tg.docs) == 1


def test_senha_errada_avisa_uma_vez_e_se_recupera(tmp_path, cfg):
    state, tg, caixa = tmp_path / "state.json", FakeTelegram(), FakeCaixa(email_cemig("<1@x>"))
    state.write_text("[]")
    cfg.cemig_pass = "errada"
    for dia in (17, 18):
        assert eb.executar("novos", cfg, caixa, tg, state, brt(2026, 3, dia)) == 0
    assert sum("Falha em anexos" in t for _, t in tg.msgs) == 1 and tg.docs == []
    cfg.cemig_pass = SENHA
    eb.executar("novos", cfg, caixa, tg, state, brt(2026, 3, 19))
    assert len(tg.docs) == 1


def test_novos_sem_seed_nao_envia_historico(tmp_path, cfg):
    tg = FakeTelegram()
    assert (
        eb.executar("novos", cfg, FakeCaixa(email_cemig("<1@x>")), tg, tmp_path / "s.json", DIA_17)
        == 1
    )
    assert tg.docs == []


def test_ultimos_antes_do_seed_nao_libera_o_historico(tmp_path, cfg):
    state, tg = tmp_path / "state.json", FakeTelegram()
    caixa = FakeCaixa(email_cemig("<1@x>"), email_cemig("<2@x>"))
    assert eb.executar("ultimos", cfg, caixa, tg, state, DIA_17) == 0
    assert eb.executar("novos", cfg, caixa, tg, state, DIA_17) == 1
    assert len(tg.docs) == 1


def test_ultimos_reenvia_o_mais_recente_de_cada(tmp_path, cfg):
    state, tg = tmp_path / "state.json", FakeTelegram()
    bess = gerar_email(
        [("b.pdf", gerar_pdf("BESS TECIDOS\n" + formatar(gerar_boleto())))], mid="<b@x>"
    )
    velha, nova = email_cemig("<1@x>"), email_cemig("<2@x>")
    caixa = FakeCaixa(velha, bess, nova)
    eb.executar("seed", cfg, caixa, tg, state, DIA_17)
    assert tg.chamadas == []
    assert eb.executar("ultimos", cfg, caixa, tg, state, DIA_17) == 0
    assert len(tg.docs) == 2
    registrados = {b["hash_msg"] for b in Estado.carregar(state).boletos.values()}
    assert registrados == {hash_id("<b@x>"), hash_id("<2@x>")}


def test_imap_somente_leitura_e_sem_unseen(monkeypatch, cfg):
    comandos = []

    class FakeIMAP:
        def __init__(self, *a, **k):
            pass

        def login(self, *a):
            pass

        def select(self, label, readonly):
            comandos.append((label, readonly))
            return "OK", [b"2"]

        def uid(self, *args):
            comandos.append(args)
            if args[0] == "SEARCH":
                return "OK", [b"7 9"]
            return "OK", [
                (
                    b'1 (UID 7 INTERNALDATE "02-Mar-2026 10:00:00 +0000" BODY[] {9}',
                    b"Message-ID:\r\n <novo@x>\r\n\r\n",
                ),
                b")",
                (b"2 (BODY[] {9}", b"Message-ID: <velho@x>\r\n\r\n"),
                b' UID 9 INTERNALDATE "01-Mar-2026 10:00:00 +0000")',
            ]

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)
    assert eb.Caixa(cfg).listar() == [("9", hash_id("<velho@x>")), ("7", hash_id("<novo@x>"))]
    assert comandos[0] == ('"BOLETOS"', True)
    assert "UNSEEN" not in str(comandos) and "BODY.PEEK" in str(comandos)


# ----------------------------------------------------- vencimento e referência


@pytest.mark.parametrize(
    "texto, esperado",
    [
        ("Vencimento: 17/01/2027", "17/01/2027"),
        ("Data de Vencimento\n17/01/2027", "17/01/2027"),
        ("Referente a  Vencimento  Valor a pagar\nDEZ/2026 17/01/2027 R$ 123,45", "17/01/2027"),
        ("Emissão Vencimento\n20/12/2026 17/01/2027", "17/01/2027"),
        ("Vencimento Emissão\n17/01/2027 20/12/2026", "17/01/2027"),
        ("Emissão: 20/12/2026 Vencimento: 17/01/27", "17/01/2027"),
        ("Referência\nVencimento\nValor\n12/2026\n17/01/2027\n123,45", "17/01/2027"),
        ("Sua conta vence em 17 de janeiro de 2027", "17/01/2027"),
        ("Válido até 17/01/2027", "17/01/2027"),
        ("Vencimento 17/01/2027\nConta anterior vencimento 17/12/2026", "17/01/2027"),
        ("Vencimento 17/01/2027\nMulta após o vencimento\n05/02/2027", "17/01/2027"),
        # Sem certeza, não chuta:
        ("Emissão 20/12/2026", None),
        ("Emissão\nVencimento\n20/12/2026\n17/01/2027", None),
        ("Vencimento\n20/12/2026 17/01/2027", None),
        ("Vencimento 17/01/2027\nVencimento 18/01/2027", None),
        ("Vencimento\nProtocolo de 05/12/2026", None),
        ("Vencimento 31/02/2027", None),
    ],
)
def test_extrair_vencimento(texto, esperado):
    assert parsers.extrair_vencimento(texto) == esperado


@pytest.mark.parametrize(
    "texto, esperado",
    [
        ("Referência: 12/2026", "12/2026"),
        ("Mês de referência\nDezembro/2026", "12/2026"),
        ("Mês/Ano: DEZ/26", "12/2026"),
        ("Referente a março de 2026", "03/2026"),
        ("Referente a  Vencimento\nDEZ/2026 17/01/2027", "12/2026"),
        ("Vencimento 17/01/2027", None),
        ("Referência: 01/12/2026 a 31/12/2026", None),
        ("Referência 12/2026\nReferência 11/2026", None),
        ("Emitida em 12/2026", None),
    ],
)
def test_extrair_referencia(texto, esperado):
    assert parsers.extrair_referencia(texto) == esperado


@pytest.mark.parametrize(
    "nome, dominio",
    [("COPASA", "copasa.com.br"), ("ALGAR", "algar.com.br"), ("CEMIG", "cemig.com.br")],
)
def test_legenda_mostra_referencia_e_vencimento(cfg, nome, dominio):
    for extra, ref, venc in (
        ("Referência: 12/2026\nVencimento: 17/01/2027", "12/2026", "17/01/2027"),
        ("sem datas", "não identificado", "não identificado"),
    ):
        tg = FakeTelegram()
        enviar(parsers.preparar(email_de(dominio, gerar_pdf(f"{nome}\n{extra}")), cfg), cfg, tg)
        assert f"<b>Referência:</b> {ref}\n<b>Vencimento:</b> {venc}\n" in tg.docs[0][3]


def test_legenda_da_bess_usa_a_linha_digitavel(cfg):
    pdf = gerar_pdf("BESS TECIDOS\nVencimento 01/01/2030\n" + formatar(gerar_boleto()))
    tg = FakeTelegram()
    enviar(parsers.preparar(email_de("besstecidos.com.br", pdf), cfg), cfg, tg)
    legenda = tg.docs[0][3]
    assert "<b>Referência:</b> não identificado\n<b>Vencimento:</b> 28/03/2026\n" in legenda
    assert "R$ 150,75" in legenda


def com_corpo(nome, dominio, corpo_html, texto_pdf=""):
    m = EmailMessage()
    m["Authentication-Results"] = f"mx.google.com; dkim=pass header.i=@{dominio}"
    m["From"], m["Message-ID"] = f"x@{dominio}", "<corpo@x>"
    m.set_content(corpo_html, subtype="html")
    m.add_attachment(
        gerar_pdf(f"{nome}\n{texto_pdf}"), maintype="application", subtype="pdf", filename="c.pdf"
    )
    return email.message_from_bytes(m.as_bytes())


CORPO = (
    "<style>p{}</style><table><tr><td>Refer&ecirc;ncia</td><td><b>12/2026</b></td></tr>"
    "<tr><td>Vencimento:</td><td>17/01/2027</td></tr>"
    "<tr><td>Valor a pagar</td><td>R$ 1.234,56</td></tr></table>"
)


@pytest.mark.parametrize("nome", ["COPASA", "ALGAR", "CEMIG"])
def test_corpo_do_email_completa_o_pdf(cfg, nome):
    (doc,) = parsers.preparar(com_corpo(nome, f"{nome.lower()}.com.br", CORPO), cfg).docs
    assert (doc.referencia, doc.vencimento, doc.valor) == ("12/2026", "17/01/2027", 123456)
    assert "dados_email" in doc.alertas


def test_pdf_tem_prioridade_sobre_o_corpo(cfg):
    (doc,) = parsers.preparar(
        com_corpo("COPASA", "copasa.com.br", CORPO, "Vencimento 20/01/2027"), cfg
    ).docs
    assert doc.vencimento == "20/01/2027"


def test_copasa_sem_dados_em_lugar_nenhum(cfg):
    (doc,) = parsers.preparar(
        com_corpo("COPASA", "copasa.com.br", "<p>Sua conta chegou</p>"), cfg
    ).docs
    assert (doc.referencia, doc.vencimento, doc.valor) == (None, None, None)


@pytest.mark.parametrize(
    "texto, esperado",
    [
        ("Total a pagar: R$ 1.234,56", 123456),
        ("Valor da conta\n98,70", 9870),
        ("Valor do documento 10,00\nValor total 20,00", None),
        ("Consumo 120,00", None),
    ],
)
def test_extrair_valor(texto, esperado):
    assert parsers.extrair_valor(texto) == esperado
