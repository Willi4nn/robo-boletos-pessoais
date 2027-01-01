"""Telegram: API, legendas, botões, leitura dos cliques, resumos e lembretes."""

from __future__ import annotations

import html
import json
import re
import sys
import time
from datetime import date, datetime, timedelta

import requests

from parsers import MENSAIS, Config, cortar, origem_suspeita, tamanho, texto_aviso
from state import Estado, unicos

HORA_MINIMA = 8  # contas mensais, lembretes e resumos não saem antes disso
LIMITE_LEGENDA = 1024
RESERVA_CAMPOS = 400  # parte da legenda que os avisos não podem ocupar
LIMITE_UPDATES = 100

FORNECEDORES = {
    "copasa": ("💧", "Copasa"),
    "algar": ("📞", "Algar"),
    "cemig": ("⚡", "Cemig"),
    "bess": ("🧾", "Bess Tecidos"),
}
NAO_IDENTIFICADO = "não identificado"


class ErroEnvio(Exception):
    """Falha no Telegram, com mensagem que não contém o token."""

    def __init__(self, mensagem: str, codigo: int | None = None):
        super().__init__(mensagem)
        self.codigo = codigo  # status HTTP; None em falha de rede

    @property
    def definitivo(self) -> bool:
        """Repetir não adianta: mensagem apagada, clique expirado, bot sem permissão..."""
        return self.codigo in (400, 403)


def montar_legenda(titulo: str, campos: list[tuple[str, str, int]], avisos: list[str] = ()) -> str:
    """Legenda HTML com no máximo 1024 caracteres visíveis.

    Cada campo é cortado ANTES do escape e das tags, então o corte nunca parte
    uma entidade (&amp;) ou tag. Avisos entram antes dos campos para não sumirem.
    """
    titulo = cortar(titulo, 100)
    partes = [f"<b>{html.escape(titulo, quote=False)}</b>"]
    resta = LIMITE_LEGENDA - tamanho(titulo)
    reserva = min(RESERVA_CAMPOS, sum(limite + 20 for _, _, limite in campos))
    for rotulo, valor, limite in [*(("", a, 200) for a in avisos), *campos]:
        prefixo = f"{rotulo}: " if rotulo else "⚠️ "
        espaco = resta - tamanho(prefixo) - 1  # 1 = quebra de linha
        if not rotulo:
            espaco -= reserva
            if espaco < 10:
                continue  # não cabe mais aviso, mas os campos ainda cabem
            valor = cortar(valor, min(limite, espaco))
            espaco += reserva
        if espaco < 10:
            break
        valor = cortar(valor, min(limite, espaco))
        resta = espaco - tamanho(valor)
        escapado = html.escape(valor, quote=False)
        partes.append(
            f"<b>{html.escape(rotulo, quote=False)}:</b> {escapado}"
            if rotulo
            else prefixo + escapado
        )
    return "\n".join(partes)


class Telegram:
    def __init__(self, cfg: Config):
        self._base = f"https://api.telegram.org/bot{cfg.token}/"
        self.silencioso = False  # entrega sem tocar o celular (madrugada)

    def _post(self, metodo: str, dados: dict, arquivo=None):
        for tentativa in range(4):
            try:
                r = requests.post(
                    self._base + metodo,
                    data=dados,
                    timeout=60,
                    files={"document": arquivo} if arquivo else None,
                )
            except requests.RequestException as e:
                # A mensagem original contém a URL com o token: não propagar.
                raise ErroEnvio(f"{metodo}: {type(e).__name__}") from None
            try:
                corpo = r.json()
            except ValueError:
                corpo = {}
            if r.ok and corpo.get("ok"):
                return corpo.get("result")
            if r.status_code == 429 and tentativa < 3:
                espera = (corpo.get("parameters") or {}).get("retry_after", 5)
                time.sleep(min(int(espera), 60) + 1)
                continue
            raise ErroEnvio(
                f"{metodo}: HTTP {r.status_code} {corpo.get('description', '')}", r.status_code
            )

    def _enviar(self, metodo: str, dados: dict, arquivo=None) -> int:
        dados |= {"parse_mode": "HTML", "disable_notification": json.dumps(self.silencioso)}
        return self._post(metodo, dados, arquivo)["message_id"]

    def documento(
        self, chat: str, nome: str, dados: bytes, legenda: str, teclado: dict | None = None
    ) -> int:
        campos = {"chat_id": chat, "caption": legenda}
        if teclado:
            campos["reply_markup"] = json.dumps(teclado)
        return self._enviar("sendDocument", campos, (nome, dados))

    def mensagem(self, chat: str, texto_html: str, responder_a: int | None = None) -> int:
        campos = {"chat_id": chat, "text": texto_html}
        if responder_a:
            campos["reply_parameters"] = json.dumps(
                {"message_id": responder_a, "allow_sending_without_reply": True}
            )
        return self._enviar("sendMessage", campos)

    def codigo(self, chat: str, codigo: str) -> None:
        """Só o código na mensagem: um toque no celular copia tudo."""
        self.mensagem(chat, f"<code>{html.escape(codigo, quote=False)}</code>")

    def atualizacoes(self, offset: int | None) -> list[dict]:
        campos = {
            "timeout": 0,
            "limit": LIMITE_UPDATES,
            "allowed_updates": json.dumps(["callback_query", "message_reaction", "message"]),
        }
        if offset is not None:
            campos["offset"] = offset
        return self._post("getUpdates", campos)

    def responder_clique(self, id_clique: str, texto: str) -> None:
        self._post("answerCallbackQuery", {"callback_query_id": id_clique, "text": texto})

    def editar_legenda(self, chat: str, mensagem: int, legenda: str, teclado: dict) -> None:
        # Legenda e botão vão juntos: editar só a legenda removeria o botão.
        self._post(
            "editMessageCaption",
            {
                "chat_id": chat,
                "message_id": mensagem,
                "caption": legenda,
                "parse_mode": "HTML",
                "reply_markup": json.dumps(teclado),
            },
        )

    def editar_texto(self, chat: str, mensagem: int, texto_html: str) -> None:
        self._post(
            "editMessageText",
            {"chat_id": chat, "message_id": mensagem, "text": texto_html, "parse_mode": "HTML"},
        )

    def fixar(self, chat: str, mensagem: int) -> None:
        self._post(
            "pinChatMessage",
            {"chat_id": chat, "message_id": mensagem, "disable_notification": "true"},
        )

    def desafixar(self, chat: str, mensagem: int) -> None:
        self._post("unpinChatMessage", {"chat_id": chat, "message_id": mensagem})


def tolerar(acao, *args) -> None:
    """Executa e ignora erros definitivos (400/403); falha de rede ou da API sobe."""
    try:
        acao(*args)
    except ErroEnvio as e:
        if not e.definitivo:
            raise
        if "message is not modified" not in str(e):
            print(f"ignorado: {e}", file=sys.stderr)


# --------------------------------------------------------------------- boletos


def data_br(iso: str | None) -> str:
    return f"{date.fromisoformat(iso[:10]):%d/%m/%Y}" if iso else NAO_IDENTIFICADO


def mes_br(mes: str | None) -> str:
    return f"{mes[5:]}/{mes[:4]}" if mes else NAO_IDENTIFICADO


def reais(valor: int | None) -> str:
    if valor is None:
        return NAO_IDENTIFICADO
    return "R$ " + f"{valor / 100:,.2f}".translate(str.maketrans(",.", ".,"))


def legenda_boleto(b: dict) -> str:
    """Sempre montada a partir dos campos salvos, para poder ser refeita após um clique."""
    emoji, nome = FORNECEDORES[b["fornecedor"]]
    titulo = f"{emoji} {'Boleto' if b['fornecedor'] == 'bess' else 'Conta'} {nome}"
    if b["rotulo_curto"]:
        titulo += f" · NF {b['rotulo_curto']}"
    if origem_suspeita(b["avisos"]):
        titulo += " · NÃO " + ("conferido" if b["fornecedor"] == "bess" else "conferida")
    avisos = [texto_aviso(a, b["fornecedor"]) for a in b["avisos"]]
    if b["anomalia_pct"]:
        avisos.insert(0, f"Valor {b['anomalia_pct']}% acima da média recente")
    status = f"✅ Pago em {data_br(b['pago_em'])}" if b["status"] == "pago" else "⏳ Pendente"
    campos = [
        ("Referência", mes_br(b["referencia"]), 40),
        ("Vencimento", data_br(b["vencimento"]), 40),
        ("Valor", reais(b["valor_centavos"]), 40),
        ("Status", status, 40),
    ]
    if b["fornecedor"] == "bess" and "sem_linha" not in b["avisos"]:
        campos.append(("Conta", "Itaú 4459 / 03755-4 ✔", 40))
    return montar_legenda(titulo, campos, avisos)


def teclado_boleto(b: dict) -> dict:
    texto, acao = (
        ("↩️ Desfazer (Pago)", "d") if b["status"] == "pago" else ("✅ Marcar como pago", "p")
    )
    return {"inline_keyboard": [[{"text": texto, "callback_data": f"{acao}:{b['id12']}"}]]}


# ----------------------------------------------------- status vindo do Telegram

REACOES_PAGO = {"✅"}


def mudar_status(
    b: dict,
    status: str,
    estado: Estado,
    tg,
    agora: datetime,
    clicada: tuple[str, int] | None = None,
) -> None:
    if b["status"] != status:
        b["status"] = status
        b["pago_em"] = agora.date().isoformat() if status == "pago" else None
    estado.mudou = True
    estado.salvar()
    # O modo "ultimos" cria outra mensagem; quem clica na antiga também vê o resultado.
    mensagens = dict.fromkeys([(b["chat_id"], b["telegram_message_id"]), clicada])
    for chat, mensagem in filter(None, mensagens):
        if mensagem:
            tolerar(tg.editar_legenda, chat, mensagem, legenda_boleto(b), teclado_boleto(b))


def processar_update(u: dict, estado: Estado, cfg: Config, tg, agora: datetime) -> None:
    clique, reacao = u.get("callback_query"), u.get("message_reaction")
    evento = clique or reacao
    if not evento:
        return
    origem = (clique.get("message") or {}) if clique else reacao
    chat = str((origem.get("chat") or {}).get("id", ""))
    usuario = str((evento.get("from" if clique else "user") or {}).get("id", ""))
    if chat not in (cfg.chat_willian, cfg.chat_mae) or (
        cfg.usuarios and usuario not in cfg.usuarios
    ):
        print("evento do Telegram ignorado: chat ou usuário não autorizado", file=sys.stderr)
        return
    mensagem = origem.get("message_id")

    if reacao:
        if REACOES_PAGO & {r.get("emoji") for r in reacao.get("new_reaction") or []}:
            for b in estado.boletos.values():
                if (b["chat_id"], b["telegram_message_id"]) == (chat, mensagem):
                    mudar_status(b, "pago", estado, tg, agora)
        return

    m = re.fullmatch(r"([pd]):([0-9a-f]{12})", clique.get("data") or "")
    b = estado.boletos.get(m.group(2)) if m else None
    if not b or b["status"] == "aguardando_envio":
        return
    status = "pago" if m.group(1) == "p" else "pendente"
    # Com o polling, o clique quase sempre já expirou: o erro 400 é esperado.
    tolerar(
        tg.responder_clique,
        clique.get("id"),
        "✅ Marcado como pago" if status == "pago" else "↩️ Voltou para pendente",
    )
    mudar_status(b, status, estado, tg, agora, (chat, mensagem))


def sincronizar(estado: Estado, cfg: Config, tg, agora: datetime) -> None:
    """Aplica cliques e reações. O offset só avança depois de cada evento tratado."""
    offset = estado.offset
    # Após uma semana sem eventos o Telegram sorteia novos ids, que podem ser menores.
    # Como ele só guarda 24h, um offset com mais de 2 dias já não protege de nada.
    if estado.offset_em and agora - datetime.fromisoformat(estado.offset_em) > timedelta(days=2):
        offset = None
    while True:
        updates = tg.atualizacoes(offset)
        for u in sorted(updates, key=lambda u: u["update_id"]):
            if offset is not None and u["update_id"] < offset:
                continue
            try:
                processar_update(u, estado, cfg, tg, agora)
            except ErroEnvio:
                raise
            except Exception as e:  # noqa: BLE001 - um evento malformado não pode travar os demais
                print(f"evento do Telegram ignorado ({type(e).__name__})", file=sys.stderr)
            offset = estado.offset = u["update_id"] + 1
            estado.offset_em = agora.isoformat(timespec="minutes")
            estado.salvar()
        # Nova chamada confirma (apaga) os eventos no servidor; só se houver mais páginas.
        if len(updates) < LIMITE_UPDATES:
            return


# --------------------------------------------------------------------- resumos


def faz_parte_do_mes(b: dict, mes: str) -> bool:
    """Vence no mês, chegou no mês, ou ficou sem pagar de um mês anterior."""
    venc = b["vencimento"] or ""
    return (
        venc[:7] == mes
        or (b["recebido_em"] or "")[:7] == mes
        or (b["status"] != "pago" and bool(venc) and venc[:7] < mes)
    )


def montar_resumo(estado: Estado, mes: str, visao: str, foco: bool, hoje: date) -> str:
    """Placar do mês. Com foco=True (2º dia de resumo), só o que falta resolver."""
    fornecedores = [f for f in FORNECEDORES if visao == "willian" or f != "copasa"]
    do_mes = [b for b in estado.boletos.values() if faz_parte_do_mes(b, mes)]
    contas = sorted(
        (
            b
            for b in unicos(do_mes)
            if b["fornecedor"] in fornecedores
            and (visao == "willian" or b["chat_destino"] == "mae")
        ),
        key=lambda b: (b["vencimento"] or "9999", b["fornecedor"]),
    )
    # Uma conta suspeita não prova que a verdadeira chegou, salvo se alguém a marcou como paga.
    recebidas = [
        b for b in do_mes if mes in ((b["vencimento"] or "")[:7], (b["recebido_em"] or "")[:7])
    ]
    chegaram = {
        b["fornecedor"]
        for b in recebidas
        if b["status"] == "pago" or not origem_suspeita(b["avisos"])
    }
    suspeitas = {b["fornecedor"] for b in recebidas} - chegaram
    faltantes = [f for f in fornecedores if f in MENSAIS and f not in chegaram]
    abertas = [b for b in contas if b["status"] != "pago"]
    if foco and not abertas and not faltantes:
        return f"🎉 Tudo pago neste mês! ({mes_br(mes)})"

    partes = [f"<b>{'🔎 Falta resolver' if foco else '📋 Contas'} · {mes_br(mes)}</b>"]
    listadas = abertas if foco else contas
    for b in listadas[:25]:
        emoji, nome = FORNECEDORES[b["fornecedor"]]
        if b["status"] == "pago":
            status = "✅ Pago"
        elif b["vencimento"] and b["vencimento"] < hoje.isoformat():
            status = "⚠️ Vencido"
        else:
            status = "⏳ Pendente"
        nf = f" NF {html.escape(b['rotulo_curto'])}" if b["rotulo_curto"] else ""
        suspeita = "\n🚨 origem não comprovada" if origem_suspeita(b["avisos"]) else ""
        partes.append(
            f"{emoji} <b>{nome}{nf}</b> — {status}\n"
            f"Ref.: {mes_br(b['referencia'])} · Venc.: {data_br(b['vencimento'])}\n"
            f"Valor: {reais(b['valor_centavos'])}{suspeita}"
        )
    if len(listadas) > 25:
        partes.append(f"… e mais {len(listadas) - 25}")
    partes += [
        f"❓ {FORNECEDORES[f][1]} — "
        + ("só chegou conta de origem não comprovada" if f in suspeitas else "não chegou este mês")
        + " (conferir spam/portal)"
        for f in faltantes
    ]

    def soma(boletos) -> str:
        return reais(sum(b["valor_centavos"] or 0 for b in boletos))

    totais = [f"<b>Falta pagar:</b> {soma(abertas)}"]
    if not foco:
        pagas = [b for b in contas if b["status"] == "pago"]
        totais = [f"<b>Total:</b> {soma(contas)}", f"<b>Pago:</b> {soma(pagas)}", *totais]
    sem_valor = sum(not b["valor_centavos"] for b in listadas)
    if sem_valor:
        totais.append(f"({sem_valor} sem valor identificado, fora da soma)")
    return "\n\n".join([*partes, "\n".join(totais)])


def enviar_resumo(
    estado: Estado, cfg: Config, tg, agora: datetime, visao: str, foco: bool = False
) -> None:
    mes = f"{agora:%Y-%m}"
    chat = cfg.chat(visao)
    mensagem = tg.mensagem(chat, montar_resumo(estado, mes, visao, foco, agora.date()))
    salvas = estado.resumos.setdefault(mes, {"enviados": [], "mensagens": {}})["mensagens"]
    salvas = salvas.setdefault(visao, {})
    tipo = "foco" if foco else "completo"
    anterior = salvas.get(tipo)
    salvas[tipo] = {"chat_id": str(chat), "message_id": mensagem}
    estado.salvar()
    if not foco or "completo" not in salvas:  # o fixado é sempre o placar completo, se houver
        tolerar(tg.fixar, chat, mensagem)
        if anterior:
            tolerar(tg.desafixar, anterior["chat_id"], anterior["message_id"])


def resumos_do_dia(estado: Estado, cfg: Config, tg, agora: datetime) -> None:
    """Uma vez por dia-alvo e por chat; se um chat falhar, o outro não é repetido."""
    if agora.day not in cfg.dias_resumo or agora.hour < HORA_MINIMA:
        return
    registro = estado.resumos.setdefault(f"{agora:%Y-%m}", {"enviados": [], "mensagens": {}})
    for visao in cfg.visoes():
        marca = f"{visao}:{agora.day}"
        if marca not in registro["enviados"]:
            enviar_resumo(estado, cfg, tg, agora, visao, foco=agora.day != cfg.dias_resumo[0])
            registro["enviados"].append(marca)
            estado.salvar()


def atualizar_resumos(estado: Estado, tg, agora: datetime) -> None:
    """Edita os resumos já enviados dos dois últimos meses."""
    for mes in sorted(estado.resumos)[-2:]:
        for visao, tipos in estado.resumos[mes]["mensagens"].items():
            for tipo, m in tipos.items():
                tolerar(
                    tg.editar_texto,
                    m["chat_id"],
                    m["message_id"],
                    montar_resumo(estado, mes, visao, tipo == "foco", agora.date()),
                )


def enviar_lembretes(estado: Estado, tg, agora: datetime) -> None:
    if agora.hour < HORA_MINIMA:
        return
    for b in unicos(estado.boletos.values()):
        if b["status"] != "pendente" or not b["vencimento"]:
            continue
        dias = (date.fromisoformat(b["vencimento"]) - agora.date()).days
        if dias not in (0, 1):
            continue
        flag, quando = (
            ("lembrete_dia_enviado", "vence HOJE")
            if dias == 0
            else ("lembrete_vespera_enviado", "vence amanhã")
        )
        if b[flag]:
            continue
        emoji, nome = FORNECEDORES[b["fornecedor"]]
        texto = (
            f"⏰ {emoji} <b>{nome}</b> {quando} ({data_br(b['vencimento'])})\n"
            f"Valor: {reais(b['valor_centavos'])}"
        )
        if origem_suspeita(b["avisos"]):
            texto += "\n🚨 Origem não comprovada: confira antes de pagar."
        tg.mensagem(b["chat_id"], texto, b["telegram_message_id"])
        b[flag] = True
        estado.salvar()
