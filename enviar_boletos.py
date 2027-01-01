"""Lê boletos na label BOLETOS do Gmail e envia ao Telegram.

Uso: python enviar_boletos.py [novos|ultimos|seed|agendado]

"agendado" é o modo do cron diário: igual a "novos", mas as contas mensais
(Copasa, Algar e Cemig) só saem no dia 17; Bess e avisos saem na hora.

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

Os logs do Actions nunca recebem assunto, valores, nomes ou códigos de pagamento.
"""

from __future__ import annotations

import email
import email.utils
import hashlib
import html
import imaplib
import io
import itertools
import json
import multiprocessing
import os
import re
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.header import decode_header, make_header
from pathlib import Path

import pikepdf
import pypdf
import requests

LABEL = "BOLETOS"
STATE = Path(__file__).with_name("state.json")
MODOS = ("novos", "ultimos", "seed", "agendado")
DIA_MENSAL = 17
BRASILIA = timezone(timedelta(hours=-3))  # sem horário de verão desde 2019
LIMITE_ULTIMOS = 40  # quantos e-mails recentes o modo "ultimos" examina

# Também "BESS COMERCIO DE TECIDOS" e "BESS COM. DE TECIDOS"; aplicado ao texto normalizado.
BESS_NOME = re.compile(r"\bBESS (?:COM(?:ERCIO|\.)? (?:DE )?)?TECIDOS\b")
BESS_DOMINIO = "besstecidos.com.br"
BESS_BANCO, BESS_AGENCIA, BESS_CONTA = "341", "4459", "037554"  # Itaú 4459 / 03755-4
CEMIG_DOMINIO = "cemig.com.br"


@dataclass(frozen=True)
class Concessionaria:
    tipo: str
    titulo: str
    nome: str  # como aparece no texto da conta
    dominio: str
    recebedores: tuple[str, ...]  # aceitos na tag 59 do Pix
    segmento: str  # 2º dígito da linha de 48: 2 saneamento, 3 energia, 4 telecom
    destino: str


CONCESSIONARIAS = (
    Concessionaria("cemig", "⚡ Conta Cemig", "CEMIG", CEMIG_DOMINIO, ("CEMIG",), "3", "mae"),
    Concessionaria("copasa", "💧 Conta Copasa", "COPASA", "copasa.com.br",
                   ("COPASA", "SPPM"), "2", "willian"),
    Concessionaria("algar", "📞 Conta Algar", "ALGAR", "algar.com.br", ("ALGAR",), "4", "mae"),
)

MAX_PAGINAS = 50
MAX_SEGUNDOS_EMAIL = 60
MAX_TENTATIVAS_PIX = 20_000  # por documento; um PDF malicioso não pode travar a fila

LIMITE_LEGENDA = 1024


class ErroEnvio(Exception):
    """Falha no Telegram, com mensagem que não contém o token."""


# ---------------------------------------------------------------- configuração


@dataclass
class Config:
    gmail_user: str
    gmail_pass: str = field(repr=False)
    cemig_pass: str = field(repr=False)
    token: str = field(repr=False)
    chat_willian: str = field(repr=False)
    chat_mae: str = field(repr=False)
    chat_xml: str | None = field(default=None, repr=False)
    encaminhadores: frozenset[str] = frozenset()
    dominios_cemig: frozenset[str] = frozenset({CEMIG_DOMINIO})
    dominios_bess: frozenset[str] = frozenset({BESS_DOMINIO})

    def chat(self, destino: str) -> str:
        return self.chat_mae if destino == "mae" else self.chat_willian

    def dominios(self, c: Concessionaria) -> frozenset[str]:
        return self.dominios_cemig if c.tipo == "cemig" else frozenset({c.dominio})

    @classmethod
    def do_ambiente(cls, env=os.environ) -> Config:
        nomes = ("GMAIL_USER", "GMAIL_APP_PASSWORD", "CEMIG_PDF_PASS",
                 "TELEGRAM_BOT_TOKEN")
        faltam = [n for n in nomes if not env.get(n, "").strip()]
        reserva = env.get("TELEGRAM_CHAT_ID", "").strip()
        willian, mae = (env.get(n, "").strip() or reserva
                        for n in ("TELEGRAM_CHAT_WILLIAN", "TELEGRAM_CHAT_MAE"))
        faltam += [f"{n} (ou TELEGRAM_CHAT_ID)" for n, v in
                   (("TELEGRAM_CHAT_WILLIAN", willian), ("TELEGRAM_CHAT_MAE", mae)) if not v]
        if faltam:
            raise SystemExit("Variáveis de ambiente ausentes: " + ", ".join(faltam))
        usuario, senha, cemig, token = (env[n].strip() for n in nomes)

        def lista(nome: str) -> frozenset[str]:
            return frozenset(v.strip().lower() for v in env.get(nome, "").split(",") if v.strip())

        return cls(usuario, senha.replace(" ", ""), cemig, token, willian, mae,
                   env.get("TELEGRAM_CHAT_XML", "").strip() or None,
                   lista("ENCAMINHADORES") | {usuario.lower()},
                   lista("DOMINIOS_CEMIG") or frozenset({CEMIG_DOMINIO}),
                   lista("DOMINIOS_BESS") or frozenset({BESS_DOMINIO}))


# ---------------------------------------------------------------------- estado


def hash_id(message_id: str) -> str:
    return hashlib.sha256("".join(message_id.split()).encode()).hexdigest()


def carregar_state(caminho: Path) -> set[str] | None:
    """None quando o arquivo ainda não existe."""
    if not caminho.exists():
        return None
    return set(json.loads(caminho.read_text("utf-8")))


def salvar_state(caminho: Path, vistos: set[str]) -> None:
    tmp = caminho.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(vistos), indent=0) + "\n", "utf-8", newline="\n")
    tmp.replace(caminho)


# ------------------------------------------------------------------------ IMAP


class Caixa:
    """Acesso somente leitura à label; não altera o estado lido/não lido."""

    def __init__(self, cfg: Config):
        self.imap = imaplib.IMAP4_SSL("imap.gmail.com", timeout=60)
        self.imap.login(cfg.gmail_user, cfg.gmail_pass)
        status, _ = self.imap.select(f'"{LABEL}"', readonly=True)
        if status != "OK":
            raise SystemExit(f"Label {LABEL} não encontrada (confira 'Mostrar no IMAP' no Gmail).")

    def _uid(self, *args):
        status, dados = self.imap.uid(*args)
        if status != "OK":
            raise RuntimeError("Comando IMAP recusado")
        return dados

    def listar(self) -> list[tuple[str, str | None]]:
        """(uid, hash do Message-ID), do mais antigo para o mais recente."""
        uids = (self._uid("SEARCH", "ALL")[0] or b"").split()
        achados = []
        for i in range(0, len(uids), 200):
            dados = self._uid("FETCH", b",".join(uids[i:i + 200]).decode(),
                              "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            for n, item in enumerate(dados):
                if not isinstance(item, tuple):
                    continue
                # Atributos podem vir antes ou depois do literal.
                resto = dados[n + 1] if n + 1 < len(dados) else b""
                meta = item[0] + b" " + (resto if isinstance(resto, bytes) else b"")
                uid = re.search(rb"\bUID (\d+)", meta).group(1).decode()
                quando = imaplib.Internaldate2tuple(meta)
                mid = str(email.message_from_bytes(item[1]).get("Message-ID") or "").strip()
                achados.append((time.mktime(quando) if quando else 0, int(uid),
                                hash_id(mid) if mid else None))
        return [(str(uid), h) for _, uid, h in sorted(achados, key=lambda a: a[:2])]

    def baixar(self, uid: str) -> email.message.Message:
        for item in self._uid("FETCH", uid, "(BODY.PEEK[])"):
            if isinstance(item, tuple):
                return email.message_from_bytes(item[1])
        raise RuntimeError("E-mail não retornado pelo IMAP")

    def fechar(self) -> None:
        try:
            self.imap.logout()
        except (OSError, imaplib.IMAP4.error):
            pass


# ---------------------------------------------------------------- autenticação


@dataclass
class Auth:
    status: str  # "ok", "encaminhado_por_voce", "arc" ou "nao_verificado"
    dominio: str
    texto: str

    @property
    def confiavel(self) -> bool:
        return self.status in ("ok", "encaminhado_por_voce")

    def comprova(self, dominios) -> bool:
        """Autenticado E de um domínio esperado, ou encaminhado por você."""
        return self.status == "encaminhado_por_voce" or (self.status == "ok" and any(
            self.dominio == d or self.dominio.endswith("." + d) for d in dominios))


def mesmo_dominio(a: str, b: str) -> bool:
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


def avaliar_autenticacao(msg, encaminhadores=frozenset()) -> Auth:
    """Interpreta o Authentication-Results mais recente, escrito pelo próprio Gmail.

    Só o primeiro cabeçalho vale: os de baixo vieram de servidores anteriores ou
    do remetente e podem ser forjados. No encaminhamento automático o SPF costuma
    falhar, pois quem entrega é outro servidor, mas o DKIM original sobrevive.
    """
    endereco = email.utils.parseaddr(str(msg.get("From", "")))[1].lower()
    dominio = endereco.rpartition("@")[2]
    falha = Auth("nao_verificado", dominio, "⚠️ remetente NÃO verificado")

    cabecalhos = msg.get_all("Authentication-Results") or []
    if not cabecalhos or len(msg.get_all("From") or []) != 1:
        return falha
    bruto = " ".join(str(cabecalhos[0]).split())
    bruto = re.sub(r'header\.b="[A-Za-z0-9+/=]*"', "", bruto)
    if '"' in bruto:  # texto entre aspas pode esconder resultados falsos
        return falha
    anterior = None
    while anterior != bruto:
        anterior, bruto = bruto, re.sub(r"\([^()]*\)", " ", bruto)
    servidor, *resultados = [p.strip().lower() for p in bruto.split(";")]
    if servidor.split()[:1] != ["mx.google.com"]:
        return falha

    dkim = spf = dmarc = arc = spf_ruim = False
    for r in resultados:
        metodo = re.match(r"(\w+)\s*=\s*(\w+)", r)
        if not metodo:
            continue
        nome, valor = metodo.groups()
        props = {k: v.rpartition("@")[2]
                 for k, v in re.findall(r"\b(header\.\w+|smtp\.\w+)=(\S+)", r)}
        passou = valor == "pass"
        if nome == "dkim" and passou:
            dkim |= any(mesmo_dominio(props.get(k, ""), dominio) for k in ("header.i", "header.d"))
        elif nome == "spf":
            spf |= passou and mesmo_dominio(props.get("smtp.mailfrom", ""), dominio)
            spf_ruim |= not passou
        elif nome == "dmarc" and passou:
            dmarc |= props.get("header.from") == dominio
        elif nome == "arc":
            arc |= passou

    if dkim or spf or dmarc:
        if endereco in encaminhadores:
            return Auth("encaminhado_por_voce", dominio, "encaminhado por você (autenticado)")
        # SPF reprovado ou de outro domínio, com DKIM válido: foi reencaminhado.
        extra = " (DKIM, encaminhado)" if dkim and spf_ruim else ""
        return Auth("ok", dominio, f"✅ {cortar(dominio, 60)}{extra}")
    if arc:
        return Auth("arc", dominio,
                    "⚠️ encaminhado: só o ARC é válido, remetente original não confirmado")
    return falha


# ------------------------------------------------------------------------- Pix


def crc16(texto: str) -> str:
    """CRC-16/CCITT-FALSE, usado no campo 63 do BR Code."""
    crc = 0xFFFF
    for byte in texto.encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1) & 0xFFFF
    return f"{crc:04X}"


def ler_tlv(texto: str, parar_em: str | None = None) -> tuple[dict[str, str], int] | None:
    """Lê campos EMV (id, tamanho, valor). Devolve (campos, posição final)."""
    campos: dict[str, str] = {}
    pos = 0
    while pos < len(texto):
        cab = texto[pos:pos + 4]
        if not re.fullmatch(r"[0-9]{4}", cab):
            return None
        tag, tam = cab[:2], int(cab[2:])
        valor = texto[pos + 4:pos + 4 + tam]
        if len(valor) != tam or tag in campos:
            return None
        campos[tag] = valor
        pos += 4 + tam
        if tag == parar_em:
            return campos, pos
    return None if parar_em else (campos, pos)


@dataclass
class Pix:
    payload: str
    nome: str  # tag 59
    valor: str | None  # tag 54


def validar_pix(texto: str) -> Pix | None:
    """Valida o Pix no início do texto; ignora o que vier depois do CRC."""
    lido = ler_tlv(texto, parar_em="63")
    if not lido:
        return None
    campos, fim = lido
    payload = texto[:fim]
    if campos.get("00") != "01" or crc16(payload[:-4]) != campos["63"].upper():
        return None
    nome = campos.get("59", "")
    if not nome.strip():
        return None
    for tag in range(26, 52):
        conta = ler_tlv(campos.get(str(tag), ""))
        if conta and conta[0].get("00", "").lower() == "br.gov.bcb.pix":
            return Pix(payload, nome, campos.get("54"))
    return None


def extrair_pix(texto: str) -> tuple[list[Pix], bool]:
    """Acha Pix no texto. O segundo valor indica se havia algum inválido.

    Espaços fazem parte do código e são mantidos. Já uma quebra de linha do PDF
    pode estar no lugar de um espaço ou no meio de uma palavra: testamos as duas
    hipóteses e o CRC decide.
    """
    achados: list[Pix] = []
    invalido = False
    tentativas = 0
    texto = texto.replace("\xa0", " ").replace("\r", "")
    for m in re.finditer("000201", texto):
        linhas = texto[m.start():m.start() + 900].split("\n")[:12]
        validos: dict[str, Pix] = {}
        for n in range(1, len(linhas) + 1):
            for juntas in itertools.product(("", " "), repeat=n - 1):
                tentativas += 1
                if tentativas > MAX_TENTATIVAS_PIX:
                    return achados, True
                tentativa = linhas[0] + "".join(j + l for j, l in zip(juntas, linhas[1:n]))
                if pix := validar_pix(tentativa):
                    validos[pix.payload] = pix
            if validos:
                break
        if len(validos) != 1:  # nenhum, ou ambíguo
            invalido = True
            continue
        pix = next(iter(validos.values()))
        if all(p.payload != pix.payload for p in achados):
            achados.append(pix)
    return achados, invalido


# ------------------------------------------------------------- linha digitável


def mod10(numero: str) -> int:
    soma = 0
    for i, d in enumerate(reversed(numero)):
        p = int(d) * (2 if i % 2 == 0 else 1)
        soma += p // 10 + p % 10
    return -soma % 10


def _resto11(numero: str) -> int:
    return sum(int(d) * (2 + i % 8) for i, d in enumerate(reversed(numero))) % 11


def dac_boleto(numero: str) -> int:
    dv = 11 - _resto11(numero)
    return 1 if dv in (10, 11) else dv


def mod11_arrecadacao(numero: str) -> int:
    dv = 11 - _resto11(numero)
    return 0 if dv in (10, 11) else dv


@dataclass
class Linha:
    digitos: str
    valor: str | None
    vencimento: date | None = None
    conta_bess: bool = False


def vencimento_do_fator(fator: int, referencia: date) -> date | None:
    """O fator voltou a 1000 em 22/02/2025; escolhe o ciclo mais próximo da referência."""
    if fator < 1000:
        return None
    base = date(1997, 10, 7) + timedelta(days=fator)
    return min((base + timedelta(days=9000 * c) for c in range(3)),
               key=lambda d: abs(d - referencia))


def ler_boleto(digitos: str, referencia: date) -> Linha | None:
    """Linha digitável bancária (47 dígitos), com todos os DACs conferidos."""
    if not re.fullmatch(r"[0-9]{47}", digitos):
        return None
    for ini, fim in ((0, 9), (10, 20), (21, 31)):
        if mod10(digitos[ini:fim]) != int(digitos[fim]):
            return None
    livre = digitos[4:9] + digitos[10:20] + digitos[21:31]
    if dac_boleto(digitos[:4] + digitos[33:] + livre) != int(digitos[32]):
        return None
    centavos = int(digitos[37:])
    # Campo livre do Itaú: carteira(3) nosso número(8) DAC agência(4) conta(5) DAC 000
    bess = (digitos[:4] == BESS_BANCO + "9" and livre[12:16] == BESS_AGENCIA
            and livre[16:22] == BESS_CONTA and livre[22:] == "000")
    return Linha(digitos, f"{centavos / 100:.2f}" if centavos else None,
                 vencimento_do_fator(int(digitos[33:37]), referencia), bess)


def ler_arrecadacao(digitos: str, segmento: str) -> Linha | None:
    """Linha de concessionária (48 dígitos: produto 8 e o segmento esperado)."""
    if not re.fullmatch(rf"8{segmento}[6-9][0-9]{{45}}", digitos):
        return None
    dv = mod10 if digitos[2] in "67" else mod11_arrecadacao
    blocos = [digitos[i:i + 12] for i in range(0, 48, 12)]
    if any(dv(b[:11]) != int(b[11]) for b in blocos):
        return None
    barra = "".join(b[:11] for b in blocos)
    if dv(barra[:3] + barra[4:]) != int(barra[3]):
        return None
    centavos = int(barra[4:15])
    return Linha(digitos, f"{centavos / 100:.2f}" if centavos and digitos[2] in "68" else None)


_E = r"[.\s]{0,5}"
RE_BOLETO = re.compile(
    rf"(?<!\d)(?=(\d{{5}}{_E}\d{{5}}{_E}\d{{5}}{_E}\d{{6}}{_E}\d{{5}}{_E}\d{{6}}{_E}\d{_E}\d{{14}})(?!\d))",
    re.ASCII)
RE_ARRECADACAO = re.compile(
    r"(?<!\d)(?=(8\d{10}[-.\s]{0,3}\d(?:\s{0,5}\d{11}[-.\s]{0,3}\d){3})(?!\d))", re.ASCII)


def _linhas(regex, ler, texto: str) -> list[Linha]:
    achadas: dict[str, Linha] = {}
    for m in regex.finditer(texto):
        digitos = re.sub(r"\D", "", m.group(1))
        if linha := ler(digitos):
            achadas.setdefault(digitos, linha)
    return list(achadas.values())


def extrair_boletos(texto: str, referencia: date) -> list[Linha]:
    return _linhas(RE_BOLETO, lambda d: ler_boleto(d, referencia), texto)


def extrair_arrecadacao(texto: str, segmento: str) -> list[Linha]:
    return _linhas(RE_ARRECADACAO, lambda d: ler_arrecadacao(d, segmento), texto)


# ------------------------------------------------------------------ documentos


@dataclass
class Doc:
    tipo: str  # cemig, copasa, algar, boleto, danfe, outro, xml
    titulo: str
    nome: str
    dados: bytes = field(repr=False)
    campos: list[tuple[str, str, int]] = field(default_factory=list, repr=False)
    codigos: list[str] = field(default_factory=list, repr=False)
    avisos: list[str] = field(default_factory=list)
    referencia: str | None = None  # MM/AAAA
    vencimento: str | None = None
    destino: str = "willian"  # só vai para "mae" o que é dela E teve a origem comprovada


PAGAVEIS = (*(c.tipo for c in CONCESSIONARIAS), "boleto")
ORDEM = {tipo: i for i, tipo in enumerate((*PAGAVEIS, "danfe", "outro", "xml"))}


def normalizar(texto: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return " ".join(sem_acento.upper().split())


_MESES = ("JAN(?:EIRO)?", "FEV(?:EREIRO)?", "MAR(?:CO)?", "ABR(?:IL)?", "MAIO?", "JUN(?:HO)?",
          "JUL(?:HO)?", "AGO(?:STO)?", "SET(?:EMBRO)?", "OUT(?:UBRO)?", "NOV(?:EMBRO)?",
          "DEZ(?:EMBRO)?")
_NOME_MES = "|".join(_MESES)
RE_DATA = re.compile(
    rf"(?<![\d/.-])(\d{{1,2}})(?:([/.-])(\d{{1,2}})\2(20\d\d)|/(\d{{1,2}})/(\d\d)"
    rf"|O? DE ({_NOME_MES}) DE (20\d\d))(?![\d/])", re.ASCII)
RE_MES_ANO = re.compile(
    rf"(?<![\d/.-])(?<!\d DE )(?:(0?[1-9]|1[0-2]) ?/ ?(20\d\d)"
    rf"|\b({_NOME_MES})(?: ?[/-] ?(20\d\d|\d\d)| (?:DE )?(20\d\d)))(?![\d/])", re.ASCII)

RE_VENCIMENTO = re.compile(r"\b(?:VENCIMENTO|VENCTO|VENC|VENCE (?:EM|DIA))\b")
RE_VALIDADE = re.compile(r"\b(?:DATA DE VALIDADE|VALID[AO] ATE|PAG(?:AR|UE|AVEL) ATE)\b")
RE_REFERENCIA = re.compile(r"\b(?:REFERENCIA|REFERENTE|REF|MES ?/ ?ANO|COMPETENCIA)\b")
# Rótulos de outras datas, que podem dividir a linha com o vencimento.
RE_OUTRAS_DATAS = re.compile(
    r"\b(?:EMISSAO|LEITURA|APRESENTACAO|CORTE|PROCESSAMENTO|DATA D[EO] (?:PAGAMENTO|DOCUMENTO))\b")
RE_NADA = re.compile(r"(?!)")
RE_FRASE_VENCIMENTO = re.compile(
    r"\b(?:APOS|ATE|ANTES|DEPOIS|PARTIR) (?:[OA] |D[OAE] )?(?:DATA D[EO] )?VENCIMENTO\b")
RE_CONTA_ANTIGA = re.compile(r"\b(?:ANTERIOR(?:ES)?|EM ABERTO|EM ATRASO|VENCID[AO]S?)\b")


def _numero_mes(nome: str) -> int:
    return next(i for i, m in enumerate(_MESES, 1) if re.fullmatch(m, nome))


def _datas(linha: str) -> list[tuple[int, str]]:
    achadas = []
    for m in RE_DATA.finditer(linha):
        dia, _, mes, ano, mes_curto, ano_curto, nome, ano_extenso = m.groups()
        try:
            d = date(int(ano or ano_extenso or "20" + ano_curto),
                     _numero_mes(nome) if nome else int(mes or mes_curto), int(dia))
        except ValueError:
            continue
        achadas.append((m.start(), f"{d:%d/%m/%Y}"))
    return achadas


def _meses_ano(linha: str) -> list[tuple[int, str]]:
    achados = []
    for m in RE_MES_ANO.finditer(linha):
        mes, ano, nome, ano_nome, ano_de = m.groups()
        numero = int(mes) if mes else _numero_mes(nome)
        ano = ano or ano_nome or ano_de
        achados.append((m.start(), f"{numero:02d}/{ano if len(ano) == 4 else '20' + ano}"))
    return achados


def _so_valores(linha: str) -> bool:
    return not re.search(r"[A-Z]{3,}", RE_MES_ANO.sub("", RE_DATA.sub("", linha)))


def _valor_rotulado(linhas: list[str], rotulo, ler, outros) -> str | None:
    """Valor ao lado do rótulo ou logo abaixo dele; None se faltar ou houver conflito.

    Abaixo do rótulo só vale uma linha formada por valores. Se o cabeçalho tiver
    vários rótulos de data, a quantidade de datas precisa bater, para casar por posição.
    """
    achados = set()
    for i, linha in enumerate(linhas):
        for m in rotulo.finditer(linha):
            resto = linha[m.end():]
            if valores := ler(resto):
                pos, valor = valores[0]
                if pos <= 60 and not outros.search(resto[:pos]):
                    achados.add(valor)
                continue
            if ler(linha) or (i and outros.search(linhas[i - 1]) and not ler(linhas[i - 1])):
                continue
            posicao = len(outros.findall(linha[:m.start()]))
            total = len(outros.findall(linha)) + 1
            for abaixo in linhas[i + 1:i + 5]:
                if valores := ler(abaixo):
                    if len(valores) == total and _so_valores(abaixo):
                        achados.add(valores[posicao][1])
                    break
                if outros.search(abaixo):
                    break
    return achados.pop() if len(achados) == 1 else None


def extrair_vencimento(texto: str) -> str | None:
    linhas = [RE_FRASE_VENCIMENTO.sub("", n) for l in texto.splitlines()
              if (n := normalizar(l)) and not RE_CONTA_ANTIGA.search(n)]
    if any(_datas(l) for l in linhas) and any(RE_VENCIMENTO.search(l) for l in linhas):
        return _valor_rotulado(linhas, RE_VENCIMENTO, _datas, RE_OUTRAS_DATAS)
    return _valor_rotulado(linhas, RE_VALIDADE, _datas, RE_OUTRAS_DATAS)


def extrair_referencia(texto: str) -> str | None:
    """Mês de referência (MM/AAAA), só quando o texto o declara."""
    linhas = [n for l in texto.splitlines()
              if (n := normalizar(l)) and not RE_CONTA_ANTIGA.search(n)]
    return _valor_rotulado(linhas, RE_REFERENCIA, _meses_ano, RE_NADA)


def reais(valor: str | None) -> str | None:
    try:
        return "R$ " + f"{float(valor):,.2f}".translate(str.maketrans(",.", ".,"))
    except (TypeError, ValueError):
        return None


def destrancar(dados: bytes, senha: str) -> bytes:
    """Remove a criptografia do PDF em memória."""
    try:
        with pikepdf.open(io.BytesIO(dados)) as pdf:
            if not pdf.is_encrypted:
                return dados
            return _salvar(pdf)  # só restrições, sem senha de abertura
    except pikepdf.PasswordError:
        with pikepdf.open(io.BytesIO(dados), password=senha) as pdf:
            return _salvar(pdf)


def _salvar(pdf: pikepdf.Pdf) -> bytes:
    saida = io.BytesIO()
    pdf.save(saida, encryption=False)
    return saida.getvalue()


def textos_das_paginas(dados: bytes) -> list[str]:
    paginas = pypdf.PdfReader(io.BytesIO(dados)).pages
    if len(paginas) > MAX_PAGINAS:
        raise ValueError("PDF com páginas demais")
    return [p.extract_text() or "" for p in paginas]


def recortar(dados: bytes, paginas: list[int]) -> bytes:
    with pikepdf.open(io.BytesIO(dados)) as origem, pikepdf.new() as novo:
        for i in paginas:
            novo.pages.append(origem.pages[i])
        return _salvar(novo)


def tipo_da_pagina(texto: str) -> str | None:
    n = normalizar(texto)
    if (RE_BOLETO.search(texto) or "FICHA DE COMPENSACAO" in n
            or "RECIBO DO PAGADOR" in n or "LINHA DIGITAVEL" in n):
        return "boleto"
    if re.search(r"\bDANFE\b", n) or "DOCUMENTO AUXILIAR DA NOTA FISCAL ELETRONICA" in n:
        return "danfe"
    return None


def _nome_confere(pix: Pix, esperados: tuple[str, ...]) -> bool:
    return re.search(rf"\b(?:{'|'.join(esperados)})\b", normalizar(pix.nome)) is not None


def _pix_conferido(doc: Doc, texto: str, esperados: tuple[str, ...]) -> list[Pix]:
    todos, invalido = extrair_pix(texto)
    bons = [p for p in todos if _nome_confere(p, esperados)]
    if invalido:
        doc.avisos.append("Há um Pix inválido no PDF (CRC ou estrutura); não enviado.")
    if len(bons) < len(todos):
        doc.avisos.append(f"Há um Pix com recebedor diferente de {' ou '.join(esperados)}; "
                          "não enviado.")
    return bons


def identificar_concessionaria(texto: str, auth: Auth, cfg: Config) -> Concessionaria | None:
    """Pelo nome no texto. Se houver mais de um, decide o remetente; depois, o mais citado."""
    citadas = [(len(re.findall(rf"\b{c.nome}\b", texto)), c) for c in CONCESSIONARIAS]
    citadas = [(n, c) for n, c in citadas if n]
    if not citadas:
        return None
    return max(citadas, key=lambda x: (
        auth.status == "ok" and auth.comprova(cfg.dominios(x[1])), x[0]))[1]


def doc_concessionaria(c: Concessionaria, dados: bytes, nome: str, texto: str,
                       oficial: bool) -> Doc:
    doc = Doc(c.tipo, c.titulo, nome, dados, referencia=extrair_referencia(texto),
              vencimento=extrair_vencimento(texto))
    if oficial:
        doc.destino = c.destino
    else:
        doc.titulo += " NÃO conferida"
    pix = _pix_conferido(doc, texto, c.recebedores)
    linhas = extrair_arrecadacao(texto, c.segmento)
    valor = next((v for v in [*(p.valor for p in pix), *(l.valor for l in linhas)] if v), None)
    if reais(valor):
        doc.campos.append(("Valor", reais(valor), 30))
    if pix:
        doc.campos.append(("Recebedor Pix", pix[0].nome, 40))
    if not oficial:
        # O nome na tag 59 é texto livre e a senha do PDF pode ter vazado:
        # só o remetente autenticado comprova a origem.
        doc.avisos.append(f"Origem não comprovada como {c.nome.title()}: códigos de pagamento "
                          "NÃO enviados. Pode ser golpe; confira antes de pagar.")
        return doc
    doc.codigos = [p.payload for p in pix] + [l.digitos for l in linhas]
    if not doc.codigos:
        doc.avisos.append("Nenhum Pix ou linha digitável válido no texto; use o PDF.")
    return doc


def doc_boleto(dados: bytes, nome: str, texto: str, referencia: date, oficial: bool) -> Doc:
    doc = Doc("boleto", "🧾 Boleto Bess Tecidos", nome, dados,
              referencia=extrair_referencia(texto), vencimento=extrair_vencimento(texto))
    linhas = extrair_boletos(texto, referencia)
    boas = [l for l in linhas if l.conta_bess]
    if len(boas) < len(linhas) or not linhas:
        doc.avisos.append("🚨 Linha digitável de outra conta (esperado Itaú 4459 / 03755-4); "
                          "não enviada. Não pague sem conferir." if linhas else
                          "Nenhuma linha digitável válida no texto; confira o PDF.")
    if not boas:
        doc.titulo = "🧾 Boleto NÃO conferido"
        return doc
    doc.campos.append(("Conta", "Itaú 4459 / 03755-4 ✔", 40))
    # O fator de vencimento da linha digitável é mais seguro que o texto do PDF.
    if len(boas) == 1:
        if boas[0].vencimento:
            doc.vencimento = f"{boas[0].vencimento:%d/%m/%Y}"
        if boas[0].valor:
            doc.campos.append(("Valor", reais(boas[0].valor), 30))
    else:
        doc.vencimento = "; ".join(
            (f"{l.vencimento:%d/%m/%Y}" if l.vencimento else "sem data")
            + f" ({reais(l.valor) or 'sem valor'})" for l in boas)
    # A linha digitável contém a conta conferida; o Pix não, então depende do remetente.
    pix = _pix_conferido(doc, texto, ("BESS",))
    if pix and not oficial:
        doc.avisos.append("Pix não enviado: remetente não confirmado como Bess. "
                          "Use a linha digitável, que foi conferida.")
        pix = []
    doc.codigos = [p.payload for p in pix]
    doc.codigos += [l.digitos for l in boas]
    # A linha conferida não garante o resto do PDF: um QR Code em imagem não é lido.
    if oficial:
        doc.destino = "mae"
    else:
        doc.avisos.append("Origem não comprovada como Bess Tecidos. Pague só pela linha "
                          "digitável enviada aqui, nunca pelo QR Code ou pelas barras do PDF.")
    return doc


def docs_do_pdf(dados: bytes, nome: str, cfg: Config, auth: Auth, referencia: date) -> list[Doc]:
    dados = destrancar(dados, cfg.cemig_pass)
    paginas = textos_das_paginas(dados)
    texto = "\n".join(paginas)
    n = normalizar(texto)
    c = None if BESS_NOME.search(n) else identificar_concessionaria(n, auth, cfg)
    if c:
        return [doc_concessionaria(c, dados, nome, texto, auth.comprova(cfg.dominios(c)))]

    # Um mesmo PDF pode trazer DANFE e boleto: separa por página. Página sem
    # marca própria acompanha a anterior (ou a primeira identificada).
    tipos = [tipo_da_pagina(p) for p in paginas]
    atual = next((t for t in tipos if t), None)
    if atual is None:
        return [Doc("outro", "📄 Documento não identificado", nome, dados,
                    avisos=["Não reconheci o emissor; nenhum código extraído."])]
    grupos: dict[str, list[int]] = {}
    for i, t in enumerate(tipos):
        atual = t or atual
        grupos.setdefault(atual, []).append(i)

    oficial = auth.comprova(cfg.dominios_bess)
    docs = []
    for tipo, indices in grupos.items():
        parte = dados if len(grupos) == 1 else recortar(dados, indices)
        nome_parte = nome if len(grupos) == 1 else f"{tipo}-{nome}"
        texto_parte = "\n".join(paginas[i] for i in indices)
        if tipo == "boleto":
            docs.append(doc_boleto(parte, nome_parte, texto_parte, referencia, oficial))
        elif BESS_NOME.search(normalizar(texto_parte)):
            danfe = Doc("danfe", "📦 DANFE Bess Tecidos", nome_parte, parte)
            if oficial:
                danfe.destino = "mae"
            else:
                danfe.avisos.append("Origem não comprovada como Bess Tecidos.")
            docs.append(danfe)
        else:
            docs.append(Doc("outro", "📄 DANFE de outro emitente", nome_parte, parte))
    return docs


def doc_xml(dados: bytes, nome: str) -> Doc | None:
    """NF-e emitida pela Bess, ou None se for outro XML."""
    if b"<!DOCTYPE" in dados or b"<!ENTITY" in dados:
        return None
    try:
        raiz = ET.fromstring(dados)
    except (ET.ParseError, ValueError, LookupError):
        return None
    ns = "{http://www.portalfiscal.inf.br/nfe}"
    if raiz.tag not in (ns + "nfeProc", ns + "NFe"):
        return None
    if not BESS_NOME.search(normalizar(raiz.findtext(f".//{ns}emit/{ns}xNome") or "")):
        return None
    numero = raiz.findtext(f".//{ns}ide/{ns}nNF") or "?"
    return Doc("xml", "🗂️ XML NF-e Bess Tecidos", nome, dados, campos=[("NF-e", numero, 20)])


# ---------------------------------------------------------------------- e-mail


def decodificar(valor) -> str:
    try:
        texto = str(make_header(decode_header(str(valor or ""))))
    except (ValueError, LookupError):
        texto = str(valor or "")
    return " ".join(texto.split())


def nome_seguro(nome: str, extensao: str) -> str:
    base = re.sub(r"[^\w.-]+", "_", re.split(r"[\\/]", nome)[-1])
    base = re.sub(rf"{re.escape(extensao)}$", "", base, flags=re.I).strip("._") or "documento"
    return base[:60] + extensao


def corpo_do_email(msg) -> str:
    """Texto do corpo (sem anexos), com o HTML convertido em linhas."""
    textos = []
    for parte in msg.walk():
        if parte.get_content_maintype() != "text" or parte.get_filename():
            continue
        bruto = (parte.get_payload(decode=True) or b"")[:300_000]
        try:
            texto = bruto.decode(parte.get_content_charset() or "utf-8", "replace")
        except LookupError:
            texto = bruto.decode("utf-8", "replace")
        if parte.get_content_subtype() == "html":
            texto = " ".join(texto.split())
            texto = re.sub(r"(?i)<(script|style)\b.*?</\1>", " ", texto)
            texto = re.sub(r"(?i)</?(?:b|strong|span|font|a|i|em|u)\b[^<>]*>", " ", texto)
            texto = html.unescape(re.sub(r"<[^<>]*>", "\n", texto))
        textos.append(texto)
    return "\n".join(textos)


def completar_copasa(docs: list[Doc], msg) -> None:
    """Busca no corpo do e-mail o que faltou no PDF da Copasa."""
    contas = [d for d in docs if d.tipo == "copasa"]
    if len(contas) != 1:  # com duas contas, não dá para saber de qual o corpo fala
        return
    doc = contas[0]
    if doc.referencia and doc.vencimento:
        return
    corpo = corpo_do_email(msg)
    if not doc.referencia and (valor := extrair_referencia(corpo)):
        doc.referencia = f"{valor} (do e-mail)"
    if not doc.vencimento and (valor := extrair_vencimento(corpo)):
        doc.vencimento = f"{valor} (do e-mail)"


@dataclass
class Preparado:
    assunto: str
    auth: Auth
    docs: list[Doc]
    falhas: list[str]


def preparar(msg, cfg: Config, hoje: date | None = None) -> Preparado:
    auth = avaliar_autenticacao(msg, cfg.encaminhadores)
    try:
        referencia = email.utils.parsedate_to_datetime(str(msg["Date"])).date()
    except (TypeError, ValueError):
        referencia = hoje or date.today()
    docs: list[Doc] = []
    falhas: list[str] = []
    vistos: set[bytes] = set()
    for parte in msg.walk():  # walk() também entra em e-mails anexados (.eml)
        if parte.is_multipart():
            continue
        dados = parte.get_payload(decode=True) or b""
        nome = decodificar(parte.get_filename())
        resumo = hashlib.sha256(dados).digest()
        if not dados or resumo in vistos:
            continue
        vistos.add(resumo)
        if b"%PDF-" in dados[:1024]:
            try:
                docs += docs_do_pdf(dados, nome_seguro(nome, ".pdf"), cfg, auth, referencia)
            except pikepdf.PasswordError:
                falhas.append(f"{cortar(nome, 60)}: a senha não abre o PDF")
            except Exception as e:  # um PDF corrompido não pode derrubar os demais
                falhas.append(f"{cortar(nome, 60)}: PDF ilegível ({type(e).__name__})")
        elif nome.lower().endswith(".pdf"):
            falhas.append(f"{cortar(nome, 60)}: não é um PDF válido")
        elif nome.lower().endswith(".xml") or parte.get_content_subtype() == "xml":
            if doc := doc_xml(dados, nome_seguro(nome, ".xml")):
                docs.append(doc)
            elif cfg.chat_xml:
                falhas.append(f"{cortar(nome, 60)}: XML não é NF-e da Bess Tecidos; não enviado")
    completar_copasa(docs, msg)
    docs.sort(key=lambda d: ORDEM[d.tipo])
    return Preparado(decodificar(msg["Subject"]), auth, docs, falhas)


def _preparar_no_filho(canal, msg, cfg: Config) -> None:
    try:
        resultado = preparar(msg, cfg)
    except Exception as e:  # só o tipo: um traceback exporia dados no log
        resultado = type(e).__name__
    canal.send(resultado)


def preparar_isolado(msg, cfg: Config, limite: float = MAX_SEGUNDOS_EMAIL) -> Preparado | None:
    """preparar() em outro processo. None se ele travar ou morrer (ex.: sem memória)."""
    ctx = multiprocessing.get_context("spawn")
    leitura, escrita = ctx.Pipe(duplex=False)
    filho = ctx.Process(target=_preparar_no_filho, args=(escrita, msg, cfg), daemon=True)
    filho.start()
    escrita.close()  # assim a morte do filho encerra o canal
    try:
        resultado = leitura.recv() if leitura.poll(limite) else None
    except EOFError:
        resultado = None
    finally:
        filho.kill()
        filho.join()
        leitura.close()
    if isinstance(resultado, str):
        raise RuntimeError(resultado)
    return resultado


# -------------------------------------------------------------------- Telegram


def tamanho(texto: str) -> int:
    """Comprimento em unidades UTF-16, como o Telegram conta."""
    return len(texto.encode("utf-16-le", "surrogatepass")) // 2


def cortar(texto: str, limite: int) -> str:
    texto = " ".join(texto.split())
    if tamanho(texto) <= limite:
        return texto
    while texto and tamanho(texto) > limite - 1:
        texto = texto[:-1]
    return texto.rstrip() + "…" if limite > 0 else ""


def montar_legenda(titulo: str, campos: list[tuple[str, str, int]],
                   avisos: list[str] = ()) -> str:
    """Legenda HTML com no máximo 1024 caracteres visíveis.

    Cada campo é cortado ANTES do escape e das tags, então o corte nunca parte
    uma entidade (&amp;) ou tag. Avisos entram antes dos campos para não sumirem.
    """
    titulo = cortar(titulo, 100)
    partes = [f"<b>{html.escape(titulo, quote=False)}</b>"]
    resta = LIMITE_LEGENDA - tamanho(titulo)
    for rotulo, valor, limite in [*(("", a, 200) for a in avisos), *campos]:
        prefixo = f"{rotulo}: " if rotulo else "⚠️ "
        espaco = resta - tamanho(prefixo) - 1  # 1 = quebra de linha
        if espaco < 10:
            break
        valor = cortar(valor, min(limite, espaco))
        resta = espaco - tamanho(valor)
        escapado = html.escape(valor, quote=False)
        partes.append(f"<b>{rotulo}:</b> {escapado}" if rotulo else prefixo + escapado)
    return "\n".join(partes)


class Telegram:
    def __init__(self, cfg: Config):
        self._base = f"https://api.telegram.org/bot{cfg.token}/"

    def _post(self, metodo: str, dados: dict, arquivo=None) -> None:
        for tentativa in range(4):
            try:
                r = requests.post(self._base + metodo, data=dados, timeout=60,
                                  files={"document": arquivo} if arquivo else None)
            except requests.RequestException as e:
                # A mensagem original contém a URL com o token: não propagar.
                raise ErroEnvio(f"{metodo}: {type(e).__name__}") from None
            try:
                corpo = r.json()
            except ValueError:
                corpo = {}
            if r.ok and corpo.get("ok"):
                return
            if r.status_code == 429 and tentativa < 3:
                espera = (corpo.get("parameters") or {}).get("retry_after", 5)
                time.sleep(min(int(espera), 60) + 1)
                continue
            raise ErroEnvio(f"{metodo}: HTTP {r.status_code} {corpo.get('description', '')}")

    def documento(self, chat: str, nome: str, dados: bytes, legenda: str) -> None:
        self._post("sendDocument", {"chat_id": chat, "caption": legenda, "parse_mode": "HTML"},
                   (nome, dados))

    def mensagem(self, chat: str, texto_html: str) -> None:
        self._post("sendMessage", {"chat_id": chat, "text": texto_html, "parse_mode": "HTML"})

    def codigo(self, chat: str, codigo: str) -> None:
        """Só o código na mensagem: um toque no celular copia tudo."""
        self.mensagem(chat, f"<code>{html.escape(codigo, quote=False)}</code>")


# ----------------------------------------------------------------------- fluxo


def enviar(p: Preparado, cfg: Config, tg, definitivo: bool = False) -> bool:
    """Envia os documentos. Devolve True se o e-mail pode ser marcado como visto.

    Cada documento vai para o chat do seu destino; avisos sobre o e-mail, para o
    Willian. Erro nesses chats sobe como ErroEnvio: o e-mail fica para a próxima.
    """
    origem = [("Remetente", p.auth.texto, 120), ("Assunto", p.assunto or "(sem assunto)", 150)]
    enviados = 0
    for doc in p.docs:
        if doc.tipo == "xml":
            if cfg.chat_xml:
                try:
                    tg.documento(cfg.chat_xml, doc.nome, doc.dados,
                                 montar_legenda(doc.titulo, doc.campos))
                except ErroEnvio as e:
                    p.falhas.append(f"XML não enviado ({e})")
            continue
        chat = cfg.chat(doc.destino)
        datas = [("Referência", doc.referencia or "não identificado", 40),
                 ("Vencimento", doc.vencimento or "não identificado", 200)
                 ] if doc.tipo in PAGAVEIS else []
        tg.documento(chat, doc.nome, doc.dados,
                     montar_legenda(doc.titulo, datas + doc.campos + origem, doc.avisos))
        enviados += 1
        for codigo in doc.codigos:
            tg.codigo(chat, codigo)
    if p.falhas:
        if not enviados and not definitivo:
            p.falhas.append("Vou tentar de novo nas próximas execuções; para parar, "
                            f"tire o e-mail da label {LABEL}.")
        tg.mensagem(cfg.chat_willian, montar_legenda("🚨 Falha em anexos do e-mail", origem, p.falhas))
    elif not p.docs:
        tg.mensagem(cfg.chat_willian, montar_legenda(
            "✉️ E-mail sem boleto reconhecido", origem, ["Nenhum PDF ou NF-e em anexo."]))
    return enviados > 0 or not p.falhas


def espera_dia_mensal(p: Preparado, cfg: Config) -> bool:
    """Conta mensal, pelo documento ou, se ele não foi reconhecido, pelo remetente."""
    tipos = {d.tipo for d in p.docs}
    if tipos & {"boleto", "danfe", "xml"}:  # Bess é imediato, mesmo junto de outra conta
        return False
    return any(c.tipo in tipos or any(mesmo_dominio(p.auth.dominio, d) for d in cfg.dominios(c))
               for c in CONCESSIONARIAS)


def executar(modo: str, cfg: Config, caixa, tg, caminho: Path = STATE,
             hoje: date | None = None) -> int:
    hoje = hoje or datetime.now(BRASILIA).date()
    so_imediatos = modo == "agendado" and hoje.day != DIA_MENSAL
    vistos = carregar_state(caminho)
    if modo in ("novos", "agendado") and vistos is None:
        print("state.json não existe. Rode o modo 'seed' uma vez, para não enviar "
              "todos os boletos antigos.", file=sys.stderr)
        return 1

    mensagens = caixa.listar()
    if modo == "seed":
        hashes = {h for _, h in mensagens if h}
        salvar_state(caminho, hashes | (vistos or set()))
        print(f"seed: {len(hashes)} e-mail(s) marcados como vistos.")
        return 0

    erros = enviados = aguardando = 0
    faltam = set(PAGAVEIS)  # só para o modo "ultimos"
    fila = mensagens[::-1][:LIMITE_ULTIMOS] if modo == "ultimos" else mensagens
    processados: set[str] = set()
    for uid, h in fila:
        if modo == "ultimos" and not faltam:
            break
        if h is None:
            print(f"uid {uid}: sem Message-ID, ignorado.", file=sys.stderr)
            erros += 1
            continue
        if h in processados or (modo != "ultimos" and h in vistos):
            continue
        processados.add(h)
        try:
            msg = caixa.baixar(uid)
            p = preparar_isolado(msg, cfg)
            travou = p is None
            if travou:
                if modo == "ultimos":
                    print(f"{h[:8]}: leitura travou, ignorado.", file=sys.stderr)
                    erros += 1
                    continue
                p = Preparado(decodificar(msg["Subject"]),
                              avaliar_autenticacao(msg, cfg.encaminhadores), [],
                              ["A leitura dos anexos travou. Este e-mail não será tentado "
                               "de novo; abra-o no Gmail."])
            elif so_imediatos and espera_dia_mensal(p, cfg):
                aguardando += 1
                continue
            if modo == "ultimos":
                tipos = faltam & {d.tipo for d in p.docs}
                if not tipos:
                    continue
                faltam -= tipos
            # Avisado no Telegram, o e-mail que trava sai da fila para não bloquear os demais.
            marcar = enviar(p, cfg, tg, definitivo=travou) or travou
        except ErroEnvio as e:
            print(f"{h[:8]}: {e}", file=sys.stderr)
            erros += 1
            continue
        except Exception as e:  # sem traceback: poderia expor dados do e-mail no log
            print(f"{h[:8]}: erro inesperado ({type(e).__name__})", file=sys.stderr)
            erros += 1
            continue
        erros += bool(p.falhas)
        enviados += 1
        # Sem state.json, "ultimos" não cria um parcial: o próximo "novos" mandaria o histórico.
        if marcar and vistos is not None:
            vistos.add(h)
            salvar_state(caminho, vistos)
        print(f"{h[:8]}: {', '.join(d.tipo for d in p.docs) or 'sem documentos'}")
    if modo == "ultimos" and faltam:
        print("ultimos: não encontrado: " + ", ".join(sorted(faltam)))
    if aguardando:
        print(f"{aguardando} e-mail(s) de contas mensais aguardando o dia {DIA_MENSAL}.")
    print(f"{modo}: {enviados} e-mail(s) processados, {erros} com erro.")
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
