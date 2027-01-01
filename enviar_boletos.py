"""Lê boletos na label BOLETOS do Gmail, envia ao Telegram e acompanha o pagamento.

Uso: python enviar_boletos.py [novos|ultimos|seed|sync|resumo]   (detalhes no README.md)

Variáveis de ambiente obrigatórias:
  GMAIL_USER, GMAIL_APP_PASSWORD, CEMIG_PDF_PASS, TELEGRAM_BOT_TOKEN
Destinos no Telegram:
  TELEGRAM_CHAT_WILLIAN  Copasa, avisos de falha e tudo que não foi identificado ou
                         não teve a origem comprovada (pode ser golpe)
  TELEGRAM_CHAT_MAE      Algar, Cemig e Bess Tecidos
  TELEGRAM_CHAT_ID       usado no lugar de qualquer uma das duas que não existir
Opcionais:
  TELEGRAM_CHAT_XML  chat que recebe os XML de NF-e (sem ela, os XML são ignorados)
  ENCAMINHADORES     seus outros endereços que encaminham boletos, separados por vírgula
  DOMINIOS_CEMIG     domínios de e-mail aceitos da Cemig (padrão: cemig.com.br)
  DOMINIOS_BESS      domínios de e-mail aceitos da Bess (padrão: besstecidos.com.br)
  DIA_ENVIO_MENSAIS, DIAS_RESUMO, ANTECEDENCIA_MINIMA_DIAS, PERCENTUAL_ANOMALIA,
  TELEGRAM_ALLOWED_USER_IDS

Os logs do Actions nunca recebem assunto, valores, nomes ou códigos de pagamento.
"""

from __future__ import annotations

import calendar
import email
import imaplib
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from parsers import (
    MENSAIS,
    Config,
    Doc,
    Preparado,
    avaliar_autenticacao,
    decodificar,
    preparar_isolado,
)
from state import Estado, chave_repetida, hash_id, registrar
from telegram_client import (
    FORNECEDORES,
    HORA_MINIMA,
    ErroEnvio,
    Telegram,
    atualizar_resumos,
    enviar_lembretes,
    enviar_resumo,
    legenda_boleto,
    montar_legenda,
    resumos_do_dia,
    sincronizar,
    teclado_boleto,
)

LABEL = "BOLETOS"
STATE = Path(__file__).with_name("state.json")
MODOS = ("novos", "ultimos", "seed", "sync", "resumo")
FUSO = ZoneInfo("America/Sao_Paulo")
LIMITE_ULTIMOS = 40  # quantos e-mails recentes o modo "ultimos" examina


# ------------------------------------------------------------------------ IMAP


class Caixa:
    """Acesso somente leitura à label; não altera o estado lido/não lido."""

    def __init__(self, cfg: Config):
        self._cfg, self.imap = cfg, None

    def _conectar(self) -> None:
        cfg = self._cfg
        self.imap = imaplib.IMAP4_SSL("imap.gmail.com", timeout=60)
        self.imap.login(cfg.gmail_user, cfg.gmail_pass)
        status, _ = self.imap.select(f'"{LABEL}"', readonly=True)
        if status != "OK":
            raise RuntimeError(
                f"Label {LABEL} não encontrada (confira 'Mostrar no IMAP' no Gmail)."
            )

    def _uid(self, *args):
        status, dados = self.imap.uid(*args)
        if status != "OK":
            raise RuntimeError("Comando IMAP recusado")
        return dados

    def listar(self) -> list[tuple[str, str | None]]:
        """(uid, hash do Message-ID), do mais antigo para o mais recente."""
        if self.imap is None:
            self._conectar()
        uids = (self._uid("SEARCH", "ALL")[0] or b"").split()
        achados = []
        for i in range(0, len(uids), 200):
            dados = self._uid(
                "FETCH",
                b",".join(uids[i : i + 200]).decode(),
                "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])",
            )
            for n, item in enumerate(dados):
                if not isinstance(item, tuple):
                    continue
                # Atributos podem vir antes ou depois do literal.
                resto = dados[n + 1] if n + 1 < len(dados) else b""
                meta = item[0] + b" " + (resto if isinstance(resto, bytes) else b"")
                uid = re.search(rb"\bUID (\d+)", meta).group(1).decode()
                quando = imaplib.Internaldate2tuple(meta)
                mid = str(email.message_from_bytes(item[1]).get("Message-ID") or "").strip()
                achados.append(
                    (time.mktime(quando) if quando else 0, int(uid), hash_id(mid) if mid else None)
                )
        return [(str(uid), h) for _, uid, h in sorted(achados, key=lambda a: a[:2])]

    def baixar(self, uid: str) -> email.message.Message:
        for item in self._uid("FETCH", uid, "(BODY.PEEK[])"):
            if isinstance(item, tuple):
                return email.message_from_bytes(item[1])
        raise RuntimeError("E-mail não retornado pelo IMAP")

    def fechar(self) -> None:
        if self.imap is None:
            return
        try:
            self.imap.logout()
        except (OSError, imaplib.IMAP4.error):
            pass


def pode_enviar(b: dict, agora: datetime, cfg: Config) -> bool:
    """Bess sai na hora. Conta mensal espera o dia de envio, salvo se for vencer antes."""
    if b["fornecedor"] not in MENSAIS:
        return True
    if agora.hour < HORA_MINIMA:
        return False
    hoje = agora.date()
    ultimo = calendar.monthrange(hoje.year, hoje.month)[1]
    if hoje.day >= min(cfg.dia_envio, ultimo):
        return True
    return (
        bool(b["vencimento"])
        and (date.fromisoformat(b["vencimento"]) - hoje).days <= cfg.antecedencia
    )


def enviar_boleto(b: dict, doc: Doc, estado: Estado, cfg: Config, tg, agora: datetime) -> None:
    """Envia o PDF com botão e os códigos. Um boleto já pago continua pago."""
    novo = dict(b)
    if b["status"] != "pago":
        novo["status"] = "pendente"
        chave = chave_repetida(b)
        irmao = next(
            (
                o
                for o in estado.boletos.values()
                if chave and o["status"] == "pago" and chave_repetida(o) == chave
            ),
            None,
        )
        if irmao:  # 2º aviso de uma conta já paga
            novo.update(status="pago", pago_em=irmao["pago_em"])
    chat = cfg.chat(b["chat_destino"])
    mensagem = tg.documento(chat, doc.nome, doc.dados, legenda_boleto(novo), teclado_boleto(novo))
    if novo["status"] != "pago":  # não convida a pagar duas vezes
        for codigo in doc.codigos:
            tg.codigo(chat, codigo)
    b.update(
        novo,
        enviado_em=agora.isoformat(timespec="minutes"),
        chat_id=str(chat),
        telegram_message_id=mensagem,
    )
    estado.mudou = True
    estado.salvar()


# ----------------------------------------------------------------------- fluxo


def enviar_extras(p: Preparado, cfg: Config, tg) -> None:
    """DANFE, XML e documentos não identificados: sem botão e sem status."""
    origem = [("Remetente", p.auth.texto, 120), ("Assunto", p.assunto or "(sem assunto)", 150)]
    for doc in p.docs:
        if doc.fornecedor:
            continue
        if doc.tipo != "xml":
            tg.documento(
                cfg.chat(doc.destino),
                doc.nome,
                doc.dados,
                montar_legenda(doc.titulo, doc.campos + origem, doc.avisos),
            )
        elif cfg.chat_xml:
            try:
                tg.documento(
                    cfg.chat_xml, doc.nome, doc.dados, montar_legenda(doc.titulo, doc.campos)
                )
            except ErroEnvio as e:
                p.falhas.append(f"XML não enviado ({e})")


def avisar_problemas(p: Preparado, cfg: Config, tg, definitivo: bool = False) -> None:
    origem = [("Remetente", p.auth.texto, 120), ("Assunto", p.assunto or "(sem assunto)", 150)]
    if p.falhas:
        falhas = list(p.falhas)
        if not p.docs and not definitivo:
            falhas.append("Vou tentar de novo em silêncio nas próximas execuções.")
        tg.mensagem(
            cfg.chat_willian, montar_legenda("🚨 Falha em anexos do e-mail", origem, falhas)
        )
    elif not p.docs:
        tg.mensagem(
            cfg.chat_willian,
            montar_legenda(
                "✉️ E-mail sem boleto reconhecido", origem, ["Nenhum PDF ou NF-e em anexo."]
            ),
        )


def processar_email(
    p: Preparado,
    h: str,
    estado: Estado,
    cfg: Config,
    tg,
    agora: datetime,
    forcar: bool = False,
    definitivo: bool = False,
) -> bool:
    """Envia o que já pode sair. Devolve True quando não resta nada a fazer no e-mail.

    Cada etapa concluída é salva: uma falha no meio não repete o que já foi enviado.
    """
    etapas = {} if forcar else estado.emails.setdefault(h, {})
    pares = registrar(p, h, estado, cfg)
    estado.salvar()
    for imediatos in (True, False):  # Bess primeiro; contas mensais depois dos extras
        for b, doc in pares:
            if (b["fornecedor"] not in MENSAIS) == imediatos and (
                forcar or (b["status"] == "aguardando_envio" and pode_enviar(b, agora, cfg))
            ):
                enviar_boleto(b, doc, estado, cfg, tg, agora)
        if imediatos and p.docs and not etapas.get("extras"):
            enviar_extras(p, cfg, tg)
            etapas["extras"] = True
            estado.salvar()
    if not etapas.get("avisado"):  # cada problema é avisado uma vez só
        avisar_problemas(p, cfg, tg, definitivo)
        etapas["avisado"] = True
    terminou = (bool(p.docs) or not p.falhas or definitivo) and not any(
        b["status"] == "aguardando_envio" for b, _ in pares
    )
    if terminou:
        estado.vistos.add(h)
        estado.emails.pop(h, None)
    estado.salvar()
    return terminou


def ler_email(caixa, uid: str, cfg: Config) -> tuple[Preparado, bool]:
    """(conteúdo, se a leitura travou)."""
    msg = caixa.baixar(uid)
    p = preparar_isolado(msg, cfg)
    if p is not None:
        return p, False
    return Preparado(
        decodificar(msg["Subject"]),
        avaliar_autenticacao(msg, cfg.encaminhadores),
        [],
        [("A leitura dos anexos travou. Este e-mail não será tentado de novo; abra-o no Gmail.")],
        date.today(),
    ), True


def processar_caixa(
    modo: str, mensagens, estado: Estado, cfg: Config, caixa, tg, agora: datetime
) -> int:
    """Percorre os e-mails nos modos "novos" e "ultimos". Devolve quantos deram erro."""
    ultimos = modo == "ultimos"
    faltam = set(FORNECEDORES)
    erros = feitos = aguardando = 0
    processados: set[str] = set()
    for uid, h in mensagens[::-1][:LIMITE_ULTIMOS] if ultimos else mensagens:
        h = h or hash_id(f"sem-message-id:{uid}")
        if h in processados or (not ultimos and h in estado.vistos):
            continue
        if ultimos and not faltam:
            break
        processados.add(h)
        conhecidos = estado.do_email(h)
        if (
            not ultimos
            and conhecidos
            and estado.emails.get(h, {}).get("avisado")
            and not any(
                b["status"] == "aguardando_envio" and pode_enviar(b, agora, cfg) for b in conhecidos
            )
        ):
            aguardando += 1  # já lido: só espera a data, sem baixar de novo
            continue
        try:
            p, travou = ler_email(caixa, uid, cfg)
            if ultimos:
                achados = faltam & {d.fornecedor for d in p.docs}
                erros += travou
                if not achados:
                    continue
                faltam -= achados
            if processar_email(p, h, estado, cfg, tg, agora, forcar=ultimos, definitivo=travou):
                feitos += 1
            elif p.docs:
                aguardando += 1
        except ErroEnvio as e:
            print(f"{h[:8]}: {e}", file=sys.stderr)
            erros += 1
        except Exception as e:  # noqa: BLE001 - sem traceback: poderia expor dados do e-mail no log
            print(f"{h[:8]}: erro inesperado ({type(e).__name__})", file=sys.stderr)
            erros += 1
        else:
            print(f"{h[:8]}: {', '.join(d.tipo for d in p.docs) or 'sem documentos'}")
    if ultimos and faltam:
        print("ultimos: não encontrado: " + ", ".join(sorted(faltam)))
    print(
        f"{modo}: {feitos} e-mail(s) concluídos, {aguardando} aguardando a data de envio, "
        f"{erros} com erro."
    )
    return erros


def semear(mensagens, estado: Estado) -> None:
    """Marca tudo como visto, menos contas já registradas que ainda aguardam envio."""
    aguardando = {
        b["hash_msg"] for b in estado.boletos.values() if b["status"] == "aguardando_envio"
    }
    hashes = {h or hash_id(f"sem-message-id:{uid}") for uid, h in mensagens} - aguardando
    estado.vistos |= hashes
    estado.emails = {h: e for h, e in estado.emails.items() if h in aguardando}
    estado.inicializado = True
    estado.salvar()
    print(
        f"seed: {len(hashes)} e-mail(s) marcados como vistos, {len(aguardando)} conta(s) "
        "seguem aguardando envio."
    )


def executar(
    modo: str, cfg: Config, caixa, tg, caminho: Path = STATE, agora: datetime | None = None
) -> int:
    agora = agora or datetime.now(FUSO)
    estado = Estado.carregar(caminho)
    erros = 0

    def etapa(acao, *args) -> None:
        """Uma etapa com falha não impede as seguintes."""
        nonlocal erros
        try:
            erros += acao(*args) or 0
        except ErroEnvio as e:
            print(f"{modo}: {e}", file=sys.stderr)
            erros += 1

    def ler_caixa():
        try:
            return caixa.listar()
        except (OSError, RuntimeError, imaplib.IMAP4.error) as e:
            print(
                f"Gmail: {e if isinstance(e, RuntimeError) else type(e).__name__}", file=sys.stderr
            )
            return None

    if modo == "seed":
        mensagens = ler_caixa()
        if mensagens is None:
            return 1
        semear(mensagens, estado)
        return 0

    tg.silencioso = modo == "novos" and agora.hour < HORA_MINIMA
    etapa(sincronizar, estado, cfg, tg, agora)
    if modo == "novos" and not estado.inicializado:
        print(
            "Rode o modo 'seed' uma vez, para não enviar todos os boletos antigos.", file=sys.stderr
        )
        return 1
    if modo in ("novos", "ultimos"):
        mensagens = ler_caixa()
        if mensagens is None:
            erros += 1
        else:
            etapa(processar_caixa, modo, mensagens, estado, cfg, caixa, tg, agora)
    if modo == "novos":
        etapa(enviar_lembretes, estado, tg, agora)
        etapa(resumos_do_dia, estado, cfg, tg, agora)
    if modo == "resumo":
        for visao in cfg.visoes():
            etapa(enviar_resumo, estado, cfg, tg, agora, visao)
    if estado.mudou or modo == "novos":  # no cron, "Pendente" também vira "Vencido"
        etapa(atualizar_resumos, estado, tg, agora)
    print(f"{modo}: terminou com {erros} erro(s).")
    return 1 if erros else 0


def main(argv: list[str]) -> int:
    modo = argv[0] if argv else "novos"
    if modo not in MODOS or len(argv) > 1:
        raise SystemExit(f"Uso: enviar_boletos.py [{'|'.join(MODOS)}]")
    cfg = Config.do_ambiente()
    caixa = Caixa(cfg)
    try:
        return executar(modo, cfg, caixa, Telegram(cfg))
    finally:
        caixa.fechar()


if __name__ == "__main__":
    for fluxo in (sys.stdout, sys.stderr):
        fluxo.reconfigure(encoding="utf-8")
    sys.exit(main(sys.argv[1:]))
