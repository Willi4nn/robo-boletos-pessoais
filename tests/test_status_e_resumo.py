"""Agendamento, status, resumos, lembretes e privacidade do state.json (dados fictícios)."""

import json
import re
from datetime import date

import pytest
from test_enviar_boletos import (
    SENHA,
    FakeCaixa,
    FakeTelegram,
    brt,
    email_de,
    formatar,
    gerar_arrecadacao,
    gerar_boleto,
    gerar_email,
    gerar_pdf,
    gerar_pix,
    gerar_xml,
)

import enviar_boletos as eb
import parsers
import telegram_client as tc
from state import CAMPOS_BOLETO, Estado, calcular_anomalia, hash_id

DOMINIOS = {
    "copasa": "copasa.com.br",
    "algar": "algar.com.br",
    "cemig": "cemig.com.br",
    "bess": "besstecidos.com.br",
}
PRIVADO = {"chat": {"id": "willian", "type": "private"}}


def conta(nome, mid, venc="25/01/2027", ref="12/2026", texto=""):
    pdf = gerar_pdf(f"{nome.upper()}\nReferência: {ref}\nVencimento: {venc}\n{texto}")
    return email_de(DOMINIOS[nome], pdf, mid=mid, data="Fri, 01 Jan 2027 10:00:00 -0300")


def bess(mid="<bess@x>", fator="1697"):  # 1697 = 20/01/2027
    return email_de(
        "besstecidos.com.br",
        gerar_pdf("BESS TECIDOS\n" + formatar(gerar_boleto(fator=fator))),
        mid=mid,
        data="Fri, 01 Jan 2027 10:00:00 -0300",
    )


@pytest.fixture
def state(tmp_path):
    caminho = tmp_path / "state.json"
    caminho.write_text("[]")
    return caminho


def boleto(
    estado, n, fornecedor="cemig", status="pendente", venc="2027-01-25", valor=10000, **extra
):
    id12 = f"{n:012x}"
    estado.boletos[id12] = (
        CAMPOS_BOLETO
        | {
            "id12": id12,
            "hash_msg": f"{n:064x}",
            "fornecedor": fornecedor,
            "status": status,
            "referencia": "2026-12",
            "vencimento": venc,
            "valor_centavos": valor,
            "recebido_em": "2027-01-05",
            "enviado_em": "2027-01-17T08:15-03:00",
            "pago_em": "2027-01-18" if status == "pago" else None,
            "chat_destino": "willian" if fornecedor == "copasa" else "mae",
            "chat_id": "willian" if fornecedor == "copasa" else "mae",
            "telegram_message_id": n,
        }
        | extra
    )
    return estado.boletos[id12]


@pytest.fixture
def estado(state):
    e = Estado.carregar(state)
    return e


def clique(uid, dados, chat="mae", usuario=7, mensagem=1):
    return {
        "update_id": uid,
        "callback_query": {
            "id": f"q{uid}",
            "from": {"id": usuario},
            "data": dados,
            "message": {"message_id": mensagem, "chat": {"id": chat}},
        },
    }


def reacao(uid, emoji, chat="mae", mensagem=1, usuario=7):
    return {
        "update_id": uid,
        "message_reaction": {
            "chat": {"id": chat, "type": "supergroup"},
            "message_id": mensagem,
            "user": {"id": usuario},
            "old_reaction": [],
            "new_reaction": [{"type": "emoji", "emoji": emoji}],
        },
    }


# ---------------------------------------------------------------- agendamento


def test_bess_imediato_e_mensais_a_partir_do_dia_17(state, cfg):
    caixa = FakeCaixa(conta("copasa", "<c@x>"), conta("algar", "<a@x>"), bess())
    tg = FakeTelegram()
    assert eb.executar("novos", cfg, caixa, tg, state, brt(2027, 1, 5, 2)) == 0
    assert [d[0] for d in tg.docs] == ["mae"] and "Bess" in tg.docs[0][3]
    assert all(d["disable_notification"] == "true" for d in tg.de("sendDocument"))  # madrugada
    status = {b["fornecedor"]: b["status"] for b in Estado.carregar(state).boletos.values()}
    assert status == {"bess": "pendente", "copasa": "aguardando_envio", "algar": "aguardando_envio"}

    caixa.baixar = None  # enquanto espera a data, não baixa o e-mail de novo
    assert eb.executar("novos", cfg, caixa, tg, state, brt(2027, 1, 16, 20)) == 0
    del caixa.baixar
    assert eb.executar("novos", cfg, caixa, tg, state, brt(2027, 1, 17, 2)) == 0  # antes das 8h
    assert len(tg.docs) == 1

    assert eb.executar("novos", cfg, caixa, tg, state, brt(2027, 1, 17, 8)) == 0
    assert sorted(d[0] for d in tg.docs[1:]) == ["mae", "willian"]
    eb.executar("novos", cfg, caixa, tg, state, brt(2027, 1, 17, 14))
    assert len(tg.docs) == 3


def test_falha_no_dia_17_sai_no_dia_18(state, cfg):
    caixa = FakeCaixa(conta("cemig", "<c@x>"))
    assert eb.executar("novos", cfg, caixa, FakeTelegram(falhar=True), state, brt(2027, 1, 17)) == 1
    tg = FakeTelegram()
    eb.executar("novos", cfg, caixa, tg, state, brt(2027, 1, 18))
    assert len(tg.docs) == 1


@pytest.mark.parametrize(
    "venc, hora, envia",
    [
        ("2027-01-08", 9, False),
        ("2027-01-07", 9, True),
        ("2027-01-05", 9, True),
        ("2027-01-02", 9, True),
        ("2027-01-07", 7, False),
        ("2027-01-07", 8, True),
        (None, 9, False),
    ],
)
def test_envio_antecipado_e_janela_silenciosa(estado, cfg, venc, hora, envia):
    b = boleto(estado, 1, status="aguardando_envio", venc=venc)
    assert eb.pode_enviar(b, brt(2027, 1, 5, hora), cfg) is envia


def test_dia_de_envio_31_vale_em_fevereiro(estado, cfg):
    cfg.dia_envio = 31
    b = boleto(estado, 1, status="aguardando_envio", venc="2027-04-01")
    assert eb.pode_enviar(b, brt(2027, 2, 28), cfg) and not eb.pode_enviar(b, brt(2027, 2, 27), cfg)


def test_gmail_fora_do_ar_nao_impede_lembrete(state, estado, cfg):
    boleto(estado, 1, venc="2027-01-25")
    estado.salvar()

    class Quebrada:
        def listar(self):
            raise OSError("sem rede")

    tg = FakeTelegram()
    assert eb.executar("novos", cfg, Quebrada(), tg, state, brt(2027, 1, 25)) == 1
    assert any("vence HOJE" in t for _, t in tg.msgs)


def test_configuracao_opcional_com_fallback():
    base = dict.fromkeys(
        (
            "GMAIL_USER",
            "GMAIL_APP_PASSWORD",
            "CEMIG_PDF_PASS",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
        ),
        "x",
    )
    c = parsers.Config.do_ambiente(
        base | {"DIA_ENVIO_MENSAIS": "", "DIAS_RESUMO": "abc", "PERCENTUAL_ANOMALIA": "-3"}
    )
    assert (c.dia_envio, c.dias_resumo, c.antecedencia, c.anomalia, c.usuarios) == (
        17,
        (17, 20),
        2,
        25,
        frozenset(),
    )
    c = parsers.Config.do_ambiente(
        base
        | {"DIA_ENVIO_MENSAIS": "10", "DIAS_RESUMO": "12, 10", "TELEGRAM_ALLOWED_USER_IDS": "7,8"}
    )
    assert (c.dia_envio, c.dias_resumo, c.usuarios) == (10, (10, 12), {"7", "8"})


# ----------------------------------------------------------- legenda e anomalia


def test_legenda_completa_e_botao_so_no_boleto(state, cfg):
    linha = gerar_arrecadacao()
    nota = email_de("besstecidos.com.br", b"", mid="<n@x>")
    nota = gerar_email(
        [
            ("n.xml", gerar_xml()),
            ("d.pdf", gerar_pdf("DANFE\nBESS TECIDOS")),
            ("b.pdf", gerar_pdf("BESS TECIDOS\n" + formatar(gerar_boleto(fator="1697")))),
        ],
        de="x@besstecidos.com.br",
        mid="<n@x>",
        ar="mx.google.com; dkim=pass header.i=@besstecidos.com.br",
    )
    tg = FakeTelegram()
    eb.executar(
        "novos",
        cfg,
        FakeCaixa(conta("cemig", "<c@x>", texto=linha), nota),
        tg,
        state,
        brt(2027, 1, 18),
    )
    com_botao = [d for d in tg.de("sendDocument") if "reply_markup" in d]
    assert len(tg.docs) == 4 and len(com_botao) == 2
    assert not any("reply_markup" in d for d in tg.de("sendMessage"))
    cemig = next(d["caption"] for d in com_botao if "Cemig" in d["caption"])
    assert (
        "<b>Referência:</b> 12/2026\n<b>Vencimento:</b> 25/01/2027\n"
        "<b>Valor:</b> R$ 123,45\n<b>Status:</b> ⏳ Pendente"
    ) in cemig
    assert any("NF 4321" in d["caption"] for d in com_botao)


def test_botoes_cabem_em_64_bytes(estado):
    for status, acao, texto in (
        ("pendente", "p", "✅ Marcar como pago"),
        ("pago", "d", "↩️ Desfazer (Pago)"),
    ):
        botao = tc.teclado_boleto(boleto(estado, 0xABCDEF, status=status))["inline_keyboard"][0][0]
        assert botao == {"text": texto, "callback_data": f"{acao}:000000abcdef"}
        assert len(botao["callback_data"].encode()) <= 64


def test_parcelas_no_mesmo_pdf_viram_boletos_separados(state, cfg):
    l1, l2 = gerar_boleto(fator="1697"), gerar_boleto(fator="1727")
    pdf = gerar_pdf(*(f"BESS TECIDOS\n{formatar(l)}" for l in (l1, l2)))
    tg = FakeTelegram()
    eb.executar(
        "novos", cfg, FakeCaixa(email_de("besstecidos.com.br", pdf)), tg, state, brt(2027, 1, 5)
    )
    assert ["20/01/2027" in tg.docs[0][3], "19/02/2027" in tg.docs[1][3]] == [True, True]
    assert [t for _, t in tg.msgs] == [f"<code>{l1}</code>", f"<code>{l2}</code>"]
    assert len(Estado.carregar(state).boletos) == 2


@pytest.mark.parametrize(
    "anteriores, valor, pct",
    [
        ([10000, 10000], 12500, None),
        ([10000, 10000], 12600, 26),
        ([10000], 90000, None),
        ([10000, 10000, None], 15000, 50),
    ],
)
def test_anomalia(estado, anteriores, valor, pct):
    for n, v in enumerate(anteriores, 1):
        boleto(estado, n, valor=v, venc=f"2026-1{n - 1}-20", recebido_em=f"2026-1{n - 1}-01")
    atual = boleto(estado, 99, valor=valor)
    assert calcular_anomalia(atual, estado, 25) == pct
    atual["anomalia_pct"] = pct
    assert (f"⚠️ Valor {pct}% acima da média recente" in tc.legenda_boleto(atual)) is bool(pct)


def test_anomalia_ignora_bess_e_contas_suspeitas(estado):
    for n in (1, 2):
        boleto(estado, n, recebido_em=f"2026-1{n}-01", venc=f"2026-1{n}-20", avisos=["origem"])
        boleto(estado, n + 10, "bess", recebido_em=f"2026-1{n}-01")
    assert calcular_anomalia(boleto(estado, 98, valor=99999), estado, 25) is None
    assert calcular_anomalia(boleto(estado, 99, "bess", valor=99999), estado, 25) is None


def test_legenda_com_todos_os_avisos_mantem_os_campos(estado):
    b = boleto(estado, 1, "bess", avisos=list(parsers.AVISOS), anomalia_pct=80)
    legenda = tc.legenda_boleto(b)
    assert parsers.tamanho(re.sub(r"</?b>", "", legenda)) <= 1024
    assert "Status:" in legenda and "Valor:" in legenda


# --------------------------------------------------------------------- status


def sincronizar(estado, cfg, tg, agora=None):
    tc.sincronizar(estado, cfg, tg, agora or brt(2027, 1, 18))


def test_clique_marca_desfaz_e_preserva_avisos(estado, cfg):
    b = boleto(estado, 1, avisos=["pix_recebedor"], anomalia_pct=40)
    tg = FakeTelegram(updates=[clique(5, "p:000000000001")])
    sincronizar(estado, cfg, tg)
    assert (b["status"], b["pago_em"]) == ("pago", "2027-01-18")
    (edicao,) = tg.de("editMessageCaption")
    assert (
        "✅ Pago em 18/01/2027" in edicao["caption"]
        and '"d:000000000001"' in edicao["reply_markup"]
    )
    assert "40% acima" in edicao["caption"] and "recebedor diferente" in edicao["caption"]
    tg = FakeTelegram(updates=[clique(6, "d:000000000001")])
    sincronizar(estado, cfg, tg)
    assert (b["status"], b["pago_em"]) == ("pendente", None)


def test_offset_idempotente(estado, state, cfg):
    b = boleto(estado, 1)
    tg = FakeTelegram(updates=[clique(5, "p:000000000001"), {"update_id": 6, "message": {}}])
    sincronizar(estado, cfg, tg)
    assert Estado.carregar(state).offset == 7
    b["status"] = "pendente"
    sincronizar(estado, cfg, tg)
    assert b["status"] == "pendente" and len(tg.de("editMessageCaption")) == 1
    pedido = tg.de("getUpdates")[-1]
    assert (pedido["offset"], pedido["timeout"]) == (7, 0)
    assert json.loads(pedido["allowed_updates"]) == [
        "callback_query",
        "message_reaction",
        "message",
    ]


def test_offset_velho_e_descartado(estado, cfg):
    boleto(estado, 1)
    estado.offset, estado.offset_em = 900, "2027-01-08T08:15-03:00"
    tg = FakeTelegram(updates=[clique(5, "p:000000000001")])  # o Telegram sorteou ids menores
    sincronizar(estado, cfg, tg)
    assert estado.boletos["000000000001"]["status"] == "pago" and estado.offset == 6


@pytest.mark.parametrize(
    "chat, usuario, permitidos, aceita",
    [
        ("mae", 7, (), True),
        ("intruso", 7, (), False),
        ("mae", 7, ("7",), True),
        ("mae", 8, ("7",), False),
    ],
)
@pytest.mark.parametrize("evento", ["clique", "reacao"])
def test_autorizacao(estado, cfg, chat, usuario, permitidos, aceita, evento):
    b = boleto(estado, 1, chat_id=chat)
    cfg.usuarios = frozenset(permitidos)
    u = (
        clique(5, "p:000000000001", chat, usuario)
        if evento == "clique"
        else reacao(5, "✅", chat, usuario=usuario)
    )
    tg = FakeTelegram(updates=[u])
    sincronizar(estado, cfg, tg)
    assert (b["status"] == "pago") is aceita and estado.offset == 6


@pytest.mark.parametrize(
    "metodo, texto",
    [
        ("answerCallbackQuery", "Bad Request: query is too old and response timeout expired"),
        ("editMessageCaption", "Bad Request: message is not modified"),
    ],
)
def test_erros_400_esperados_nao_interrompem(estado, cfg, metodo, texto):
    b = boleto(estado, 1)
    tg = FakeTelegram(updates=[clique(5, "p:000000000001")])
    tg.erros[metodo] = tc.ErroEnvio(f"{metodo}: HTTP 400 {texto}", 400)
    sincronizar(estado, cfg, tg)
    assert b["status"] == "pago" and estado.offset == 6
    assert len(tg.de("editMessageCaption")) == 1


@pytest.mark.parametrize("codigo", [None, 500])
def test_falha_real_nao_avanca_o_offset(estado, cfg, codigo):
    b = boleto(estado, 1)
    tg = FakeTelegram(updates=[clique(5, "p:000000000001")])
    tg.erros["editMessageCaption"] = tc.ErroEnvio("editMessageCaption: falhou", codigo)
    with pytest.raises(tc.ErroEnvio):
        sincronizar(estado, cfg, tg)
    assert estado.offset is None
    tg.erros.clear()
    sincronizar(estado, cfg, tg)
    assert b["status"] == "pago" and estado.offset == 6


def test_reacao_em_grupo(estado, cfg):
    b = boleto(estado, 1)
    sincronizar(estado, cfg, FakeTelegram(updates=[reacao(5, "👀"), reacao(6, "✅", mensagem=99)]))
    assert b["status"] == "pendente"
    sincronizar(estado, cfg, FakeTelegram(updates=[reacao(7, "✅")]))
    assert b["status"] == "pago"


def test_evento_malformado_nao_trava_os_seguintes(estado, cfg):
    b = boleto(estado, 1)
    tg = FakeTelegram(
        updates=[{"update_id": 4, "callback_query": "lixo"}, clique(5, "p:000000000001")]
    )
    sincronizar(estado, cfg, tg)
    assert b["status"] == "pago"


def test_ultimos_nao_desfaz_pago_nem_reenvia_codigo(state, cfg):
    caixa = FakeCaixa(conta("cemig", "<c@x>", texto=gerar_arrecadacao()))
    eb.executar("novos", cfg, caixa, FakeTelegram(), state, brt(2027, 1, 18))
    ((id12, b),) = Estado.carregar(state).boletos.items()
    tg = FakeTelegram(updates=[clique(5, f"p:{id12}")])
    assert eb.executar("ultimos", cfg, caixa, tg, state, brt(2027, 1, 19)) == 0
    novo = Estado.carregar(state).boletos[id12]
    assert (novo["status"], novo["pago_em"]) == ("pago", "2027-01-19")
    assert "✅ Pago em 19/01/2027" in tg.docs[0][3] and tg.msgs == []
    # Clicar na mensagem antiga atualiza as duas.
    antiga = b["telegram_message_id"]
    novo_id = novo["telegram_message_id"] = 555
    e = Estado.carregar(state)
    e.boletos[id12]["telegram_message_id"] = novo_id
    tg = FakeTelegram(updates=[clique(6, f"d:{id12}", mensagem=antiga)])
    sincronizar(e, cfg, tg, brt(2027, 1, 19))
    assert {d["message_id"] for d in tg.de("editMessageCaption")} == {antiga, 555}


def test_segundo_aviso_de_conta_paga_nao_volta_a_cobrar(state, cfg):
    linha = gerar_arrecadacao()
    caixa = FakeCaixa(conta("cemig", "<c1@x>", texto=linha), conta("cemig", "<c2@x>", texto=linha))
    e = Estado.carregar(state)
    boleto(e, 1, status="pago", valor=12345)
    e.salvar()
    tg = FakeTelegram()
    eb.executar("novos", cfg, caixa, tg, state, brt(2027, 1, 18))
    assert all("✅ Pago" in d[3] for d in tg.docs) and tg.msgs == []
    assert (
        tc.montar_resumo(Estado.carregar(state), "2027-01", "mae", False, date(2027, 1, 18)).count(
            "Cemig"
        )
        == 1
    )


# --------------------------------------------------------------------- resumo


def test_resumo_separa_willian_e_mae(estado):
    boleto(estado, 1, "copasa", valor=5000)
    boleto(estado, 2, "cemig", status="pago", valor=10000)
    boleto(estado, 3, "bess", valor=2050, venc="2027-01-10", rotulo_curto="4321")
    boleto(
        estado, 4, "bess", valor=7777, venc="2026-11-10", recebido_em="2026-11-01", status="pago"
    )
    w = tc.montar_resumo(estado, "2027-01", "willian", False, date(2027, 1, 17))
    m = tc.montar_resumo(estado, "2027-01", "mae", False, date(2027, 1, 17))
    assert "Copasa" in w and "Copasa" not in m and "77,77" not in w
    assert "Total:</b> R$ 170,50" in w and "Falta pagar:</b> R$ 70,50" in w
    assert "Total:</b> R$ 120,50" in m and "Pago:</b> R$ 100,00" in m
    for texto in (w, m):
        assert "❓ Algar — não chegou este mês (conferir spam/portal)" in texto
        assert "Bess Tecidos NF 4321</b> — ⚠️ Vencido" in texto and "✅ Pago" in texto


def test_numero_de_nf_malicioso_nao_injeta_html(state, cfg):
    xml = gerar_xml().replace(b"4321", b"&lt;a href='https://golpe.example'&gt;1&lt;/a&gt;")
    nota = gerar_email(
        [
            ("n.xml", xml),
            ("b.pdf", gerar_pdf("BESS TECIDOS\n" + formatar(gerar_boleto(fator="1697")))),
        ],
        de="x@besstecidos.com.br",
        ar="mx.google.com; dkim=pass header.i=@besstecidos.com.br",
    )
    tg = FakeTelegram()
    eb.executar("novos", cfg, FakeCaixa(nota), tg, state, brt(2027, 1, 17))
    assert sum("Contas" in t for _, t in tg.msgs) == 2
    assert not any("<a" in t for t in [t for _, t in tg.msgs] + [d[3] for d in tg.docs])


def test_conta_suspeita_nao_esconde_a_que_falta(estado):
    for n, f in enumerate(("copasa", "algar"), 1):
        boleto(estado, n, f, status="pago")
    falsa = boleto(estado, 3, "cemig", avisos=["origem"], chat_destino="willian")
    for visao in ("willian", "mae"):
        for foco in (False, True):
            texto = tc.montar_resumo(estado, "2027-01", visao, foco, date(2027, 1, 20))
            assert (
                "❓ Cemig — só chegou conta de origem não comprovada" in texto and "🎉" not in texto
            )
    falsa["status"] = "pago"  # confirmada por quem paga
    assert "🎉" in tc.montar_resumo(estado, "2027-01", "willian", True, date(2027, 1, 20))


def test_resumo_leva_atrasada_do_mes_anterior(estado):
    boleto(estado, 1, venc="2026-12-20", recebido_em="2026-12-01")
    texto = tc.montar_resumo(estado, "2027-01", "mae", False, date(2027, 1, 17))
    assert "⚠️ Vencido" in texto and "❓ Cemig" in texto


def test_resumo_dia_20_pendencias_ou_tudo_pago(estado):
    for n, f in enumerate(("copasa", "algar", "cemig"), 1):
        boleto(estado, n, f, status="pago")
    for visao in ("willian", "mae"):
        assert tc.montar_resumo(estado, "2027-01", visao, True, date(2027, 1, 20)).startswith(
            "🎉 Tudo pago neste mês!"
        )
    estado.boletos["000000000002"]["status"] = "pendente"
    texto = tc.montar_resumo(estado, "2027-01", "willian", True, date(2027, 1, 20))
    assert "Algar" in texto and "Cemig" not in texto and "🎉" not in texto


def test_resumo_uma_vez_por_dia_fixado_e_editado(state, estado, cfg):
    for n, f in enumerate(("copasa", "algar", "cemig"), 1):
        boleto(estado, n, f)
    estado.salvar()
    tg, caixa = FakeTelegram(), FakeCaixa()
    eb.executar("novos", cfg, caixa, tg, state, brt(2027, 1, 17, 2))
    assert tg.msgs == []
    for hora in (8, 14, 20):
        assert eb.executar("novos", cfg, caixa, tg, state, brt(2027, 1, 17, hora)) == 0
    assert [c for c, _ in tg.msgs] == ["willian", "mae"]
    fixadas = tg.de("pinChatMessage")
    assert len(fixadas) == 2 and all(f["disable_notification"] == "true" for f in fixadas)

    tg = FakeTelegram(updates=[clique(5, "p:000000000003")])
    assert eb.executar("sync", cfg, None, tg, state, brt(2027, 1, 18, 2)) == 0
    edicoes = tg.de("editMessageText")
    assert {e["message_id"] for e in edicoes} == {f["message_id"] for f in fixadas}
    assert all("✅ Pago" in e["text"] for e in edicoes)
    tg = FakeTelegram()
    eb.executar("sync", cfg, None, tg, state, brt(2027, 1, 18))  # nada mudou
    assert tg.de("editMessageText") == []

    eb.executar("novos", cfg, caixa, tg, state, brt(2027, 1, 20))
    assert all("Falta resolver" in t for _, t in tg.msgs) and len(tg.msgs) == 2
    assert tg.de("pinChatMessage") == []  # o fixado segue sendo o placar completo


def test_resumo_unico_quando_os_chats_sao_iguais(state, cfg):
    cfg.chat_mae = cfg.chat_willian
    tg = FakeTelegram()
    eb.executar("novos", cfg, FakeCaixa(), tg, state, brt(2027, 1, 17))
    assert len(tg.msgs) == 1 and "Copasa" in tg.msgs[0][1]


def test_sem_permissao_para_fixar_nao_quebra(state, cfg):
    tg = FakeTelegram()
    tg.erros["pinChatMessage"] = tc.ErroEnvio("pinChatMessage: HTTP 400 not enough rights", 400)
    assert eb.executar("resumo", cfg, None, tg, state, brt(2027, 1, 3, 23)) == 0
    assert len(tg.msgs) == 2
    assert eb.executar("resumo", cfg, None, FakeTelegram(), state, brt(2027, 1, 3, 23)) == 0
    assert Estado.carregar(state).resumos["2027-01"]["enviados"] == []  # o do dia 17 ainda sai


def test_resumo_com_muitos_boletos_cabe_na_mensagem(estado):
    for n in range(1, 80):
        boleto(estado, n, "bess", rotulo_curto="123456789", avisos=["origem_bess"])
    texto = tc.montar_resumo(estado, "2027-01", "willian", False, date(2027, 1, 17))
    assert parsers.tamanho(texto) <= 4096 and "… e mais 54" in texto


# ------------------------------------------------------------------ lembretes


def test_lembretes_de_vespera_e_dia_sem_repetir(estado):
    boleto(estado, 1, venc="2027-01-25")
    boleto(estado, 2, "algar", venc="2027-01-25", status="pago")
    boleto(estado, 3, "copasa", venc=None)
    tg = FakeTelegram()
    for dia, hora in ((23, 9), (24, 2), (24, 8), (24, 14), (25, 8), (25, 20), (26, 8)):
        tc.enviar_lembretes(estado, tg, brt(2027, 1, dia, hora))
    assert ["amanhã" in tg.msgs[0][1], "HOJE" in tg.msgs[1][1], len(tg.msgs)] == [True, True, 2]
    assert all(json.loads(d["reply_parameters"])["message_id"] == 1 for d in tg.de("sendMessage"))


# --------------------------------------------------------- state.json e workflow


@pytest.mark.parametrize(
    "formato",
    [lambda h: [h], lambda h: {h: True}, lambda h: {"vistos": [h]}, lambda h: {"<id>": h}],
)
def test_migracao_nao_reenvia(tmp_path, cfg, formato):
    state = tmp_path / "state.json"
    state.write_text(json.dumps(formato(hash_id("<c@x>"))))
    tg = FakeTelegram()
    assert (
        eb.executar("novos", cfg, FakeCaixa(conta("cemig", "<c@x>")), tg, state, brt(2027, 1, 18))
        == 0
    )
    assert tg.docs == []
    salvo = json.loads(state.read_text("utf-8"))
    assert salvo["versao"] == 2 and salvo["vistos"] == [hash_id("<c@x>")]


def test_state_corrompido_para_sem_sobrescrever(state, cfg):
    state.write_text("{quebrado")
    with pytest.raises(SystemExit):
        eb.executar("novos", cfg, FakeCaixa(), FakeTelegram(), state, brt(2027, 1, 18))
    assert state.read_text() == "{quebrado"


def test_seed_preserva_status_e_contas_aguardando(state, cfg):
    caixa = FakeCaixa(conta("cemig", "<c@x>"), conta("algar", "<a@x>", venc="06/01/2027"))
    eb.executar("novos", cfg, caixa, FakeTelegram(), state, brt(2027, 1, 5))
    antes = Estado.carregar(state)
    eb.executar("seed", cfg, caixa, FakeTelegram(), state, brt(2027, 1, 5))
    assert Estado.carregar(state).boletos == antes.boletos
    tg = FakeTelegram()
    eb.executar("novos", cfg, caixa, tg, state, brt(2027, 1, 18))
    assert len(tg.docs) == 1 and "Cemig" in tg.docs[0][3]  # a que aguardava não se perdeu


def test_state_nao_guarda_dados_proibidos(state, cfg):
    pix, linha, boleto_bess = gerar_pix(), gerar_arrecadacao(), gerar_boleto(fator="1697")
    segredos = "Fulano Ficticio\nCPF 111.222.333-44\nRua Inventada 10\nfulano@exemplo.com"
    cemig = gerar_email(
        [
            (
                "c.pdf",
                gerar_pdf(
                    f"CEMIG\nVencimento: 25/01/2027\n{segredos}\n{linha}\n{pix}", senha=SENHA
                ),
            )
        ],
        mid="<segredo@exemplo.com>",
        assunto="Conta de Fulano Ficticio",
    )
    nota = email_de(
        "besstecidos.com.br",
        gerar_pdf(f"BESS TECIDOS\n{segredos}\n{formatar(boleto_bess)}"),
        mid="<b@x>",
    )
    tg = FakeTelegram()
    eb.executar("novos", cfg, FakeCaixa(cemig, nota), tg, state, brt(2027, 1, 20))
    texto = state.read_text("utf-8")
    dados = json.loads(texto)
    assert len(dados["boletos"]) == 2 and len(tg.msgs) >= 3
    for proibido in (
        pix,
        re.sub(r"\D", "", linha),
        linha,
        boleto_bess,
        formatar(boleto_bess),
        "Fulano",
        "111.222",
        "11122233344",
        "Inventada",
        "@",
        "TOKEN",
        "000201",
        "<b>",
        "br.gov.bcb",
    ):
        assert proibido not in texto
    for b in dados["boletos"].values():
        assert set(b) == set(CAMPOS_BOLETO)


def test_campos_desconhecidos_sao_descartados_ao_salvar(estado, state):
    boleto(
        estado, 1, pix="000201...", rotulo_curto="111.222.333-44", avisos=["texto livre", "origem"]
    )
    estado.salvar()
    b = json.loads(state.read_text("utf-8"))["boletos"]["000000000001"]
    assert "pix" not in b and b["rotulo_curto"] is None and b["avisos"] == ["origem"]


def test_workflow():
    yml = (eb.STATE.parent / ".github/workflows/enviar-boletos.yml").read_text("utf-8")
    assert "cron: '15 5,11,17,23 * * *'" in yml and "inputs.modo || 'novos'" in yml
    for modo in eb.MODOS:
        assert f"          - {modo}\n" in yml
    assert "if: failure()" in yml and "if: ${{ !cancelled() }}" in yml
    assert yml.index("git pull --rebase") < yml.index("git push")
    for bloco in re.findall(r"run: \|\n((?: {10}.*\n| *\n)+)", yml):
        assert "${{" not in bloco
