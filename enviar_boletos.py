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
from datetime import date, datetime, timedelta
from email.header import decode_header, make_header
from pathlib import Path
from zoneinfo import ZoneInfo

import pikepdf
import pypdf
import requests

LABEL = "BOLETOS"
STATE = Path(__file__).with_name("state.json")
MODOS = ("novos", "ultimos", "seed", "sync", "resumo")
FUSO = ZoneInfo("America/Sao_Paulo")
HORA_MINIMA = 8  # contas mensais, lembretes e resumos não saem antes disso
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
RESERVA_CAMPOS = 400  # parte da legenda que os avisos não podem ocupar

MENSAIS = tuple(c.tipo for c in CONCESSIONARIAS)
FORNECEDORES = {"copasa": ("💧", "Copasa"), "algar": ("📞", "Algar"),
                "cemig": ("⚡", "Cemig"), "bess": ("🧾", "Bess Tecidos")}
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
    dia_envio: int = 17
    dias_resumo: tuple[int, ...] = (17, 20)
    antecedencia: int = 2
    anomalia: int = 25
    usuarios: frozenset[str] = frozenset()  # vazio = qualquer membro dos chats

    def visoes(self) -> tuple[str, ...]:
        return ("willian",) if self.chat_willian == self.chat_mae else ("willian", "mae")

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

        def inteiro(nome: str, padrao: int, minimo: int, maximo: int) -> int:
            valor = env.get(nome, "").strip()
            if valor.isascii() and valor.isdigit() and minimo <= int(valor) <= maximo:
                return int(valor)
            if valor:
                print(f"{nome} inválida; usando {padrao}.", file=sys.stderr)
            return padrao

        dias = sorted({int(d) for d in lista("DIAS_RESUMO")
                       if d.isascii() and d.isdigit() and 1 <= int(d) <= 31})
        return cls(usuario, senha.replace(" ", ""), cemig, token, willian, mae,
                   env.get("TELEGRAM_CHAT_XML", "").strip() or None,
                   lista("ENCAMINHADORES") | {usuario.lower()},
                   lista("DOMINIOS_CEMIG") or frozenset({CEMIG_DOMINIO}),
                   lista("DOMINIOS_BESS") or frozenset({BESS_DOMINIO}),
                   inteiro("DIA_ENVIO_MENSAIS", 17, 1, 31), tuple(dias) or (17, 20),
                   inteiro("ANTECEDENCIA_MINIMA_DIAS", 2, 0, 31),
                   inteiro("PERCENTUAL_ANOMALIA", 25, 1, 1000),
                   lista("TELEGRAM_ALLOWED_USER_IDS"))


# ---------------------------------------------------------------------- estado


def hash_id(message_id: str) -> str:
    return hashlib.sha256("".join(message_id.split()).encode()).hexdigest()


# Únicos campos de um boleto que vão para o arquivo. Nada de Pix, linha digitável,
# documentos, e-mail ou nomes: o que não estiver aqui é descartado ao salvar.
CAMPOS_BOLETO = {
    "id12": "", "hash_msg": "", "fornecedor": "", "rotulo_curto": None,
    "referencia": None,  # AAAA-MM
    "vencimento": None,  # AAAA-MM-DD
    "valor_centavos": None,
    "status": "aguardando_envio",  # aguardando_envio | pendente | pago
    "recebido_em": None, "enviado_em": None, "pago_em": None,
    "chat_destino": "willian", "chat_id": None, "telegram_message_id": None,
    "avisos": (),  # códigos de AVISOS, nunca texto livre
    "anomalia_pct": None,
    "lembrete_vespera_enviado": False, "lembrete_dia_enviado": False,
}


def rotulo_valido(rotulo: str | None) -> str | None:
    """Só número de NF: o valor vem de um XML ou PDF recebido por e-mail."""
    return rotulo if re.fullmatch(r"[0-9]{1,9}", rotulo or "") else None


_RE_HASH = re.compile(r"[0-9a-f]{64}")


class Estado:
    """state.json: e-mails vistos e metadados mínimos dos boletos."""

    def __init__(self, caminho: Path):
        self.caminho = caminho
        self.inicializado = False  # vira True com o seed
        self.vistos: set[str] = set()
        self.emails: dict[str, dict] = {}  # hash -> etapas feitas de e-mails inacabados
        self.boletos: dict[str, dict] = {}
        self.resumos: dict[str, dict] = {}  # AAAA-MM -> {enviados, mensagens}
        self.offset: int | None = None
        self.offset_em: str | None = None
        self.mudou = False  # algum boleto mudou nesta execução (não é salvo)

    @classmethod
    def carregar(cls, caminho: Path) -> Estado:
        estado = cls(caminho)
        if not caminho.exists():
            return estado
        try:
            dados = json.loads(caminho.read_text("utf-8"))
        except ValueError:
            # Recomeçar do zero reenviaria tudo: melhor parar.
            raise SystemExit("state.json corrompido; restaure a versão anterior pelo git.") from None
        if not (isinstance(dados, dict) and "versao" in dados):
            # Formato antigo: lista de hashes, ou dict simples com hashes nas chaves ou valores.
            itens = list(dados)
            if isinstance(dados, dict):
                itens += [i for v in dados.values() for i in (v if isinstance(v, list) else [v])]
            estado.vistos = {i for i in itens if isinstance(i, str) and _RE_HASH.fullmatch(i)}
            estado.inicializado = True
            estado.salvar()
            return estado
        estado.inicializado = bool(dados.get("inicializado"))
        estado.vistos = set(dados.get("vistos", []))
        estado.emails = dados.get("emails", {})
        estado.boletos = {i: CAMPOS_BOLETO | b for i, b in dados.get("boletos", {}).items()}
        estado.resumos = dados.get("resumos", {})
        estado.offset = dados.get("telegram_update_offset")
        estado.offset_em = dados.get("telegram_offset_em")
        return estado

    def salvar(self) -> None:
        boletos = {}
        for i, b in sorted(self.boletos.items()):
            limpo = {k: b.get(k, padrao) for k, padrao in CAMPOS_BOLETO.items()}
            limpo["avisos"] = [a for a in limpo["avisos"] if a in AVISOS]
            limpo["rotulo_curto"] = rotulo_valido(limpo["rotulo_curto"])
            boletos[i] = limpo
        dados = {
            "versao": 2, "inicializado": self.inicializado,
            "telegram_update_offset": self.offset, "telegram_offset_em": self.offset_em,
            "boletos": boletos, "resumos": self.resumos, "emails": self.emails,
            "vistos": sorted(self.vistos),
        }
        tmp = self.caminho.with_suffix(".tmp")
        tmp.write_text(json.dumps(dados, indent=1, ensure_ascii=False) + "\n", "utf-8",
                       newline="\n")
        tmp.replace(self.caminho)

    def do_email(self, h: str) -> list[dict]:
        return [b for b in self.boletos.values() if b["hash_msg"] == h]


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
            raise RuntimeError(f"Label {LABEL} não encontrada (confira 'Mostrar no IMAP' no Gmail).")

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
        if self.imap is None:
            return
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
    alertas: list[str] = field(default_factory=list)  # códigos de AVISOS
    referencia: str | None = None  # MM/AAAA
    vencimento: str | None = None  # DD/MM/AAAA
    valor: int | None = None  # em centavos
    rotulo: str | None = None  # número da NF
    destino: str = "willian"  # só vai para "mae" o que é dela E teve a origem comprovada


    @property
    def fornecedor(self) -> str | None:
        return "bess" if self.tipo == "boleto" else self.tipo if self.tipo in MENSAIS else None

    @property
    def avisos(self) -> list[str]:
        return [texto_aviso(a, self.fornecedor) for a in self.alertas]


# O state.json guarda só os códigos; o texto é remontado a cada edição da legenda.
AVISOS = {
    "pix_invalido": "Há um Pix inválido no PDF (CRC ou estrutura); não enviado.",
    "pix_recebedor": "Há um Pix com recebedor diferente de {recebedores}; não enviado.",
    "pix_ambiguo": "Vários boletos na mesma página: Pix não enviado, use a linha digitável.",
    "pix_origem": "Pix não enviado: remetente não confirmado como Bess. "
                  "Use a linha digitável, que foi conferida.",
    "origem": "Origem não comprovada como {nome}: códigos de pagamento NÃO enviados. "
              "Pode ser golpe; confira antes de pagar.",
    "origem_bess": "Origem não comprovada como Bess Tecidos. Pague só pela linha digitável "
                   "enviada aqui, nunca pelo QR Code ou pelas barras do PDF.",
    "origem_danfe": "Origem não comprovada como Bess Tecidos.",
    "sem_codigo": "Nenhum Pix ou linha digitável válido no texto; use o PDF.",
    "sem_linha": "Nenhuma linha digitável válida no texto; confira o PDF.",
    "outra_conta": "🚨 Linha digitável de outra conta (esperado Itaú 4459 / 03755-4); "
                   "não enviada. Não pague sem conferir.",
    "emissor": "Não reconheci o emissor; nenhum código extraído.",
    "dados_email": "Parte dos dados veio do corpo do e-mail, não do PDF.",
}


def texto_aviso(codigo: str, fornecedor: str | None) -> str:
    c = next((c for c in CONCESSIONARIAS if c.tipo == fornecedor), None)
    return AVISOS[codigo].format(nome=c.nome.title() if c else "Bess Tecidos",
                                 recebedores=" ou ".join(c.recebedores) if c else "BESS")


def origem_suspeita(alertas) -> bool:
    return any(a.startswith("origem") for a in alertas)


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


RE_ROTULO_VALOR = re.compile(
    r"\b(?:(?:VALOR|TOTAL)(?: TOTAL)? (?:A PAGAR|D[OAE] (?:DOCUMENTO|CONTA|FATURA|BOLETO))|VALOR TOTAL)\b")
RE_VALOR = re.compile(r"(?<![\d.,])(\d{1,3}(?:\.\d{3})+|\d{1,7}),(\d\d)(?![\d,%])", re.ASCII)


def _valores(linha: str) -> list[tuple[int, int]]:
    return [(m.start(), int(m.group(1).replace(".", "") + m.group(2)))
            for m in RE_VALOR.finditer(linha)]


def extrair_valor(texto: str) -> int | None:
    """Valor em centavos, só quando rotulado como total a pagar."""
    linhas = [n for l in texto.splitlines()
              if (n := normalizar(l)) and not RE_CONTA_ANTIGA.search(n)]
    return _valor_rotulado(linhas, RE_ROTULO_VALOR, _valores, RE_NADA) or None


def centavos(valor: str | None) -> int | None:
    """Converte "123.45" (Pix ou linha digitável); zero vira None."""
    if not re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,2})?", valor or ""):
        return None
    inteiro, _, fracao = valor.partition(".")
    return int(inteiro) * 100 + int(fracao.ljust(2, "0")) or None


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


def reais(valor: int | None) -> str:
    if valor is None:
        return NAO_IDENTIFICADO
    return "R$ " + f"{valor / 100:,.2f}".translate(str.maketrans(",.", ".,"))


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
        doc.alertas.append("pix_invalido")
    if len(bons) < len(todos):
        doc.alertas.append("pix_recebedor")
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
    pix = _pix_conferido(doc, texto, c.recebedores)
    linhas = extrair_arrecadacao(texto, c.segmento)
    doc.valor = next((v for x in [*pix, *linhas] if (v := centavos(x.valor))), None)
    doc.valor = doc.valor or extrair_valor(texto)
    if not oficial:
        # O nome na tag 59 é texto livre e a senha do PDF pode ter vazado:
        # só o remetente autenticado comprova a origem.
        doc.alertas.insert(0, "origem")
        return doc
    doc.destino = c.destino
    doc.codigos = [p.payload for p in pix] + [l.digitos for l in linhas]
    if not doc.codigos:
        doc.alertas.append("sem_codigo")
    return doc


def doc_boleto(dados: bytes, nome: str, texto: str, referencia: date, oficial: bool,
               eh_bess: bool, so: str | None = None) -> Doc:
    """Boleto com uma linha digitável; "so" escolhe qual, se a página tiver várias."""
    linhas = extrair_boletos(texto, referencia)
    boas = [l for l in linhas if l.conta_bess]
    if not boas and (linhas or not eh_bess):
        return Doc("outro", "🧾 Boleto NÃO conferido", nome, dados,
                   alertas=["outra_conta" if linhas else "sem_linha"])
    doc = Doc("boleto", "🧾 Boleto Bess Tecidos", nome, dados,
              referencia=extrair_referencia(texto), vencimento=extrair_vencimento(texto),
              valor=extrair_valor(texto))
    if len(boas) < len(linhas):
        doc.alertas.append("outra_conta")
    if not boas:
        doc.alertas.append("sem_linha")
        if not oficial:
            doc.alertas.insert(0, "origem_bess")
        return doc
    linha = next((l for l in boas if l.digitos == so), boas[0])
    # Os dados da linha digitável são mais seguros que o texto do PDF.
    if linha.vencimento:
        doc.vencimento = f"{linha.vencimento:%d/%m/%Y}"
    doc.valor = centavos(linha.valor) or doc.valor
    # A linha digitável contém a conta conferida; o Pix não, então depende do remetente.
    pix = _pix_conferido(doc, texto, ("BESS",))
    if pix and not oficial:
        doc.alertas.append("pix_origem")
        pix = []
    elif pix and len(boas) > 1:
        doc.alertas.append("pix_ambiguo")
        pix = []
    doc.codigos = [p.payload for p in pix] + [linha.digitos]
    # A linha conferida não garante o resto do PDF: um QR Code em imagem não é lido.
    if oficial:
        doc.destino = "mae"
    else:
        doc.alertas.insert(0, "origem_bess")
    return doc


def docs_boleto(dados: bytes, nome: str, textos: list[str], referencia: date, oficial: bool,
                eh_bess: bool) -> list[Doc]:
    """Um documento por boleto, para cada parcela ter vencimento, botão e status próprios."""
    paginas: dict[str, list[int]] = {}
    sem_linha: list[int] = []
    atual = None
    for i, texto in enumerate(textos):
        achadas = [l.digitos for l in extrair_boletos(texto, referencia) if l.conta_bess]
        for d in achadas:
            paginas.setdefault(d, []).append(i)
        if achadas:
            atual = achadas[-1]
        elif atual:
            paginas[atual].append(i)
        else:
            sem_linha.append(i)
    if len(paginas) <= 1:
        return [doc_boleto(dados, nome, "\n".join(textos), referencia, oficial, eh_bess)]
    primeira = next(iter(paginas))
    paginas[primeira] = sem_linha + paginas[primeira]
    return [doc_boleto(recortar(dados, ps), f"{n}-{nome}", "\n".join(textos[i] for i in ps),
                       referencia, oficial, eh_bess, so=d)
            for n, (d, ps) in enumerate(paginas.items(), 1)]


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
                    alertas=["emissor"])]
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
            docs += docs_boleto(parte, nome_parte, [paginas[i] for i in indices], referencia,
                                oficial, BESS_NOME.search(n) is not None)
        elif BESS_NOME.search(normalizar(texto_parte)):
            danfe = Doc("danfe", "📦 DANFE Bess Tecidos", nome_parte, parte,
                        rotulo=numero_nf(texto_parte))
            if oficial:
                danfe.destino = "mae"
            else:
                danfe.alertas.append("origem_danfe")
            docs.append(danfe)
        else:
            docs.append(Doc("outro", "📄 DANFE de outro emitente", nome_parte, parte))
    return docs


def numero_nf(texto: str) -> str | None:
    """Número da NF no DANFE (formato 000.004.321), se houver um só."""
    numeros = {m.replace(".", "").lstrip("0")
               for m in re.findall(r"(?<![\d.])\d{3}\.\d{3}\.\d{3}(?![\d.,-])", texto, re.ASCII)}
    return (numeros.pop() or None) if len(numeros) == 1 else None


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
    return Doc("xml", "🗂️ XML NF-e Bess Tecidos", nome, dados, campos=[("NF-e", numero, 20)],
               rotulo=numero)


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


def completar_pelo_corpo(docs: list[Doc], msg) -> None:
    """Busca no corpo do e-mail o que faltou no PDF."""
    pagaveis = [d for d in docs if d.fornecedor]
    if len(pagaveis) != 1:  # com dois boletos, não dá para saber de qual o corpo fala
        return
    doc = pagaveis[0]
    if doc.referencia and doc.vencimento and doc.valor:
        return
    corpo = corpo_do_email(msg)
    antes = (doc.referencia, doc.vencimento, doc.valor)
    doc.referencia = doc.referencia or extrair_referencia(corpo)
    doc.vencimento = doc.vencimento or extrair_vencimento(corpo)
    doc.valor = doc.valor or extrair_valor(corpo)
    if antes != (doc.referencia, doc.vencimento, doc.valor):
        doc.alertas.append("dados_email")


def rotular_boletos(docs: list[Doc]) -> None:
    """Põe o número da NF nos boletos da Bess, se o e-mail tratar de uma nota só."""
    for tipo in ("xml", "danfe"):
        numeros = {d.rotulo for d in docs if d.tipo == tipo and d.rotulo}
        if len(numeros) == 1:
            for d in docs:
                if d.tipo == "boleto":
                    d.rotulo = next(iter(numeros))
            return


@dataclass
class Preparado:
    assunto: str
    auth: Auth
    docs: list[Doc]
    falhas: list[str]
    data: date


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
    completar_pelo_corpo(docs, msg)
    rotular_boletos(docs)
    docs.sort(key=lambda d: ORDEM[d.tipo])
    return Preparado(decodificar(msg["Subject"]), auth, docs, falhas, referencia)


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
        partes.append(f"<b>{html.escape(rotulo, quote=False)}:</b> {escapado}" if rotulo else prefixo + escapado)
    return "\n".join(partes)


class Telegram:
    def __init__(self, cfg: Config):
        self._base = f"https://api.telegram.org/bot{cfg.token}/"
        self.silencioso = False  # entrega sem tocar o celular (madrugada)

    def _post(self, metodo: str, dados: dict, arquivo=None):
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
                return corpo.get("result")
            if r.status_code == 429 and tentativa < 3:
                espera = (corpo.get("parameters") or {}).get("retry_after", 5)
                time.sleep(min(int(espera), 60) + 1)
                continue
            raise ErroEnvio(f"{metodo}: HTTP {r.status_code} {corpo.get('description', '')}",
                            r.status_code)

    def _enviar(self, metodo: str, dados: dict, arquivo=None) -> int:
        dados |= {"parse_mode": "HTML", "disable_notification": json.dumps(self.silencioso)}
        return self._post(metodo, dados, arquivo)["message_id"]

    def documento(self, chat: str, nome: str, dados: bytes, legenda: str,
                  teclado: dict | None = None) -> int:
        campos = {"chat_id": chat, "caption": legenda}
        if teclado:
            campos["reply_markup"] = json.dumps(teclado)
        return self._enviar("sendDocument", campos, (nome, dados))

    def mensagem(self, chat: str, texto_html: str, responder_a: int | None = None) -> int:
        campos = {"chat_id": chat, "text": texto_html}
        if responder_a:
            campos["reply_parameters"] = json.dumps(
                {"message_id": responder_a, "allow_sending_without_reply": True})
        return self._enviar("sendMessage", campos)

    def codigo(self, chat: str, codigo: str) -> None:
        """Só o código na mensagem: um toque no celular copia tudo."""
        self.mensagem(chat, f"<code>{html.escape(codigo, quote=False)}</code>")

    def atualizacoes(self, offset: int | None) -> list[dict]:
        campos = {"timeout": 0, "limit": LIMITE_UPDATES, "allowed_updates": json.dumps(
            ["callback_query", "message_reaction", "message"])}
        if offset is not None:
            campos["offset"] = offset
        return self._post("getUpdates", campos)

    def responder_clique(self, id_clique: str, texto: str) -> None:
        self._post("answerCallbackQuery", {"callback_query_id": id_clique, "text": texto})

    def editar_legenda(self, chat: str, mensagem: int, legenda: str, teclado: dict) -> None:
        # Legenda e botão vão juntos: editar só a legenda removeria o botão.
        self._post("editMessageCaption", {
            "chat_id": chat, "message_id": mensagem, "caption": legenda, "parse_mode": "HTML",
            "reply_markup": json.dumps(teclado)})

    def editar_texto(self, chat: str, mensagem: int, texto_html: str) -> None:
        self._post("editMessageText", {"chat_id": chat, "message_id": mensagem,
                                       "text": texto_html, "parse_mode": "HTML"})

    def fixar(self, chat: str, mensagem: int) -> None:
        self._post("pinChatMessage", {"chat_id": chat, "message_id": mensagem,
                                      "disable_notification": "true"})

    def desafixar(self, chat: str, mensagem: int) -> None:
        self._post("unpinChatMessage", {"chat_id": chat, "message_id": mensagem})


LIMITE_UPDATES = 100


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
    campos = [("Referência", mes_br(b["referencia"]), 40),
              ("Vencimento", data_br(b["vencimento"]), 40),
              ("Valor", reais(b["valor_centavos"]), 40), ("Status", status, 40)]
    if b["fornecedor"] == "bess" and "sem_linha" not in b["avisos"]:
        campos.append(("Conta", "Itaú 4459 / 03755-4 ✔", 40))
    return montar_legenda(titulo, campos, avisos)


def teclado_boleto(b: dict) -> dict:
    texto, acao = (("↩️ Desfazer (Pago)", "d") if b["status"] == "pago"
                   else ("✅ Marcar como pago", "p"))
    return {"inline_keyboard": [[{"text": texto, "callback_data": f"{acao}:{b['id12']}"}]]}


def chave_repetida(b: dict) -> tuple | None:
    """Identifica a mesma conta mensal recebida em dois e-mails (ex.: 2º aviso)."""
    if (b["fornecedor"] in MENSAIS and b["vencimento"] and b["valor_centavos"]
            and not origem_suspeita(b["avisos"])):
        return b["fornecedor"], b["vencimento"], b["valor_centavos"]
    return None


def unicos(boletos) -> list[dict]:
    """Uma entrada por conta: entre repetidas, a paga; senão, a última."""
    escolhidos: dict = {}
    for b in boletos:
        chave = chave_repetida(b) or b["id12"]
        if chave not in escolhidos or escolhidos[chave]["status"] != "pago":
            escolhidos[chave] = b
    return list(escolhidos.values())


def calcular_anomalia(b: dict, estado: Estado, percentual: int) -> int | None:
    """Quantos % acima da média das últimas 6 contas; None se normal ou sem histórico."""
    if b["fornecedor"] not in MENSAIS or not b["valor_centavos"]:
        return None
    anteriores = sorted(
        (o for o in unicos(estado.boletos.values())
         if o["fornecedor"] == b["fornecedor"] and o["valor_centavos"] and o["id12"] != b["id12"]
         and not origem_suspeita(o["avisos"]) and o["recebido_em"] <= b["recebido_em"]
         and (chave_repetida(b) is None or chave_repetida(o) != chave_repetida(b))),
        key=lambda o: o["recebido_em"])[-6:]
    if len(anteriores) < 2:
        return None
    media = sum(o["valor_centavos"] for o in anteriores) / len(anteriores)
    if b["valor_centavos"] <= media * (1 + percentual / 100):
        return None
    return round((b["valor_centavos"] / media - 1) * 100)


def registrar(p: Preparado, h: str, estado: Estado, cfg: Config) -> list[tuple[dict, Doc]]:
    """Cria ou atualiza o registro de cada boleto do e-mail, sem mexer no status."""
    pares = []
    contagem: dict[str, int] = {}
    for doc in p.docs:
        f = doc.fornecedor
        if not f:
            continue
        n = contagem[f] = contagem.get(f, 0) + 1
        id12 = hashlib.sha256(f"{h}:{f}:{n}".encode()).hexdigest()[:12]
        b = estado.boletos.setdefault(id12, dict(CAMPOS_BOLETO))
        dia, mes, ano = (doc.vencimento or "//").split("/")
        b.update(
            id12=id12, hash_msg=h, fornecedor=f, rotulo_curto=rotulo_valido(doc.rotulo),
            referencia=f"{doc.referencia[3:]}-{doc.referencia[:2]}" if doc.referencia else None,
            vencimento=f"{ano}-{mes}-{dia}" if doc.vencimento else None,
            valor_centavos=doc.valor, recebido_em=p.data.isoformat(),
            avisos=list(dict.fromkeys(doc.alertas)), chat_destino=doc.destino)
        b["anomalia_pct"] = calcular_anomalia(b, estado, cfg.anomalia)
        pares.append((b, doc))
    return pares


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
    return bool(b["vencimento"]) and (
        date.fromisoformat(b["vencimento"]) - hoje).days <= cfg.antecedencia


def enviar_boleto(b: dict, doc: Doc, estado: Estado, cfg: Config, tg, agora: datetime) -> None:
    """Envia o PDF com botão e os códigos. Um boleto já pago continua pago."""
    novo = dict(b)
    if b["status"] != "pago":
        novo["status"] = "pendente"
        chave = chave_repetida(b)
        irmao = next((o for o in estado.boletos.values() if chave and o["status"] == "pago"
                      and chave_repetida(o) == chave), None)
        if irmao:  # 2º aviso de uma conta já paga
            novo.update(status="pago", pago_em=irmao["pago_em"])
    chat = cfg.chat(b["chat_destino"])
    mensagem = tg.documento(chat, doc.nome, doc.dados, legenda_boleto(novo), teclado_boleto(novo))
    if novo["status"] != "pago":  # não convida a pagar duas vezes
        for codigo in doc.codigos:
            tg.codigo(chat, codigo)
    b.update(novo, enviado_em=agora.isoformat(timespec="minutes"), chat_id=str(chat),
             telegram_message_id=mensagem)
    estado.mudou = True
    estado.salvar()


# ----------------------------------------------------- status vindo do Telegram

REACOES_PAGO = {"✅"}


def mudar_status(b: dict, status: str, estado: Estado, tg, agora: datetime,
                 clicada: tuple[str, int] | None = None) -> None:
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
            cfg.usuarios and usuario not in cfg.usuarios):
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
    tolerar(tg.responder_clique, clique.get("id"),
            "✅ Marcado como pago" if status == "pago" else "↩️ Voltou para pendente")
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
            except Exception as e:  # um evento malformado não pode travar os demais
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
    return (venc[:7] == mes or (b["recebido_em"] or "")[:7] == mes
            or (b["status"] != "pago" and bool(venc) and venc[:7] < mes))


def montar_resumo(estado: Estado, mes: str, visao: str, foco: bool, hoje: date) -> str:
    """Placar do mês. Com foco=True (2º dia de resumo), só o que falta resolver."""
    fornecedores = [f for f in FORNECEDORES if visao == "willian" or f != "copasa"]
    do_mes = [b for b in estado.boletos.values() if faz_parte_do_mes(b, mes)]
    contas = sorted((b for b in unicos(do_mes) if b["fornecedor"] in fornecedores
                     and (visao == "willian" or b["chat_destino"] == "mae")),
                    key=lambda b: (b["vencimento"] or "9999", b["fornecedor"]))
    # Uma conta suspeita não prova que a verdadeira chegou, salvo se alguém a marcou como paga.
    recebidas = [b for b in do_mes
                 if mes in ((b["vencimento"] or "")[:7], (b["recebido_em"] or "")[:7])]
    chegaram = {b["fornecedor"] for b in recebidas
                if b["status"] == "pago" or not origem_suspeita(b["avisos"])}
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
        partes.append(f"{emoji} <b>{nome}{nf}</b> — {status}\n"
                      f"Ref.: {mes_br(b['referencia'])} · Venc.: {data_br(b['vencimento'])}\n"
                      f"Valor: {reais(b['valor_centavos'])}{suspeita}")
    if len(listadas) > 25:
        partes.append(f"… e mais {len(listadas) - 25}")
    partes += [f"❓ {FORNECEDORES[f][1]} — " + (
                   "só chegou conta de origem não comprovada" if f in suspeitas
                   else "não chegou este mês") + " (conferir spam/portal)"
               for f in faltantes]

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


def enviar_resumo(estado: Estado, cfg: Config, tg, agora: datetime, visao: str,
                  foco: bool = False) -> None:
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
                tolerar(tg.editar_texto, m["chat_id"], m["message_id"],
                        montar_resumo(estado, mes, visao, tipo == "foco", agora.date()))


def enviar_lembretes(estado: Estado, tg, agora: datetime) -> None:
    if agora.hour < HORA_MINIMA:
        return
    for b in unicos(estado.boletos.values()):
        if b["status"] != "pendente" or not b["vencimento"]:
            continue
        dias = (date.fromisoformat(b["vencimento"]) - agora.date()).days
        if dias not in (0, 1):
            continue
        flag, quando = (("lembrete_dia_enviado", "vence HOJE") if dias == 0
                        else ("lembrete_vespera_enviado", "vence amanhã"))
        if b[flag]:
            continue
        emoji, nome = FORNECEDORES[b["fornecedor"]]
        texto = (f"⏰ {emoji} <b>{nome}</b> {quando} ({data_br(b['vencimento'])})\n"
                 f"Valor: {reais(b['valor_centavos'])}")
        if origem_suspeita(b["avisos"]):
            texto += "\n🚨 Origem não comprovada: confira antes de pagar."
        tg.mensagem(b["chat_id"], texto, b["telegram_message_id"])
        b[flag] = True
        estado.salvar()


# ----------------------------------------------------------------------- fluxo


def enviar_extras(p: Preparado, cfg: Config, tg) -> None:
    """DANFE, XML e documentos não identificados: sem botão e sem status."""
    origem = [("Remetente", p.auth.texto, 120), ("Assunto", p.assunto or "(sem assunto)", 150)]
    for doc in p.docs:
        if doc.fornecedor:
            continue
        if doc.tipo != "xml":
            tg.documento(cfg.chat(doc.destino), doc.nome, doc.dados,
                         montar_legenda(doc.titulo, doc.campos + origem, doc.avisos))
        elif cfg.chat_xml:
            try:
                tg.documento(cfg.chat_xml, doc.nome, doc.dados,
                             montar_legenda(doc.titulo, doc.campos))
            except ErroEnvio as e:
                p.falhas.append(f"XML não enviado ({e})")


def avisar_problemas(p: Preparado, cfg: Config, tg, definitivo: bool = False) -> None:
    origem = [("Remetente", p.auth.texto, 120), ("Assunto", p.assunto or "(sem assunto)", 150)]
    if p.falhas:
        falhas = list(p.falhas)
        if not p.docs and not definitivo:
            falhas.append("Vou tentar de novo em silêncio nas próximas execuções.")
        tg.mensagem(cfg.chat_willian, montar_legenda("🚨 Falha em anexos do e-mail", origem, falhas))
    elif not p.docs:
        tg.mensagem(cfg.chat_willian, montar_legenda(
            "✉️ E-mail sem boleto reconhecido", origem, ["Nenhum PDF ou NF-e em anexo."]))


def processar_email(p: Preparado, h: str, estado: Estado, cfg: Config, tg, agora: datetime,
                    forcar: bool = False, definitivo: bool = False) -> bool:
    """Envia o que já pode sair. Devolve True quando não resta nada a fazer no e-mail.

    Cada etapa concluída é salva: uma falha no meio não repete o que já foi enviado.
    """
    etapas = {} if forcar else estado.emails.setdefault(h, {})
    pares = registrar(p, h, estado, cfg)
    estado.salvar()
    for imediatos in (True, False):  # Bess primeiro; contas mensais depois dos extras
        for b, doc in pares:
            if (b["fornecedor"] not in MENSAIS) == imediatos and (
                    forcar or (b["status"] == "aguardando_envio" and pode_enviar(b, agora, cfg))):
                enviar_boleto(b, doc, estado, cfg, tg, agora)
        if imediatos and p.docs and not etapas.get("extras"):
            enviar_extras(p, cfg, tg)
            etapas["extras"] = True
            estado.salvar()
    if not etapas.get("avisado"):  # cada problema é avisado uma vez só
        avisar_problemas(p, cfg, tg, definitivo)
        etapas["avisado"] = True
    terminou = (bool(p.docs) or not p.falhas or definitivo) and not any(
        b["status"] == "aguardando_envio" for b, _ in pares)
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
    return Preparado(decodificar(msg["Subject"]), avaliar_autenticacao(msg, cfg.encaminhadores),
                     [], ["A leitura dos anexos travou. Este e-mail não será tentado de novo; "
                          "abra-o no Gmail."], date.today()), True


def processar_caixa(modo: str, mensagens, estado: Estado, cfg: Config, caixa, tg,
                    agora: datetime) -> int:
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
        if (not ultimos and conhecidos and estado.emails.get(h, {}).get("avisado")
                and not any(b["status"] == "aguardando_envio" and pode_enviar(b, agora, cfg)
                            for b in conhecidos)):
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
        except Exception as e:  # sem traceback: poderia expor dados do e-mail no log
            print(f"{h[:8]}: erro inesperado ({type(e).__name__})", file=sys.stderr)
            erros += 1
        else:
            print(f"{h[:8]}: {', '.join(d.tipo for d in p.docs) or 'sem documentos'}")
    if ultimos and faltam:
        print("ultimos: não encontrado: " + ", ".join(sorted(faltam)))
    print(f"{modo}: {feitos} e-mail(s) concluídos, {aguardando} aguardando a data de envio, "
          f"{erros} com erro.")
    return erros


def semear(mensagens, estado: Estado) -> None:
    """Marca tudo como visto, menos contas já registradas que ainda aguardam envio."""
    aguardando = {b["hash_msg"] for b in estado.boletos.values()
                  if b["status"] == "aguardando_envio"}
    hashes = {h or hash_id(f"sem-message-id:{uid}") for uid, h in mensagens} - aguardando
    estado.vistos |= hashes
    estado.emails = {h: e for h, e in estado.emails.items() if h in aguardando}
    estado.inicializado = True
    estado.salvar()
    print(f"seed: {len(hashes)} e-mail(s) marcados como vistos, {len(aguardando)} conta(s) "
          "seguem aguardando envio.")


def executar(modo: str, cfg: Config, caixa, tg, caminho: Path = STATE,
             agora: datetime | None = None) -> int:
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
            print(f"Gmail: {e if isinstance(e, RuntimeError) else type(e).__name__}", file=sys.stderr)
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
        print("Rode o modo 'seed' uma vez, para não enviar todos os boletos antigos.",
              file=sys.stderr)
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
