"""Lê PDFs e e-mails: Pix, linha digitável, vencimento, referência e validações de origem."""

from __future__ import annotations

import email
import email.utils
import hashlib
import html
import io
import itertools
import multiprocessing
import os
import re
import sys
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, timedelta
from email.header import decode_header, make_header

import pikepdf
import pypdf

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
    Concessionaria(
        "copasa", "💧 Conta Copasa", "COPASA", "copasa.com.br", ("COPASA", "SPPM"), "2", "willian"
    ),
    Concessionaria("algar", "📞 Conta Algar", "ALGAR", "algar.com.br", ("ALGAR",), "4", "mae"),
)

MAX_PAGINAS = 50
MAX_SEGUNDOS_EMAIL = 60
MAX_TENTATIVAS_PIX = 20_000  # por documento; um PDF malicioso não pode travar a fila

MENSAIS = tuple(c.tipo for c in CONCESSIONARIAS)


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
        nomes = ("GMAIL_USER", "GMAIL_APP_PASSWORD", "CEMIG_PDF_PASS", "TELEGRAM_BOT_TOKEN")
        faltam = [n for n in nomes if not env.get(n, "").strip()]
        reserva = env.get("TELEGRAM_CHAT_ID", "").strip()
        willian, mae = (
            env.get(n, "").strip() or reserva
            for n in ("TELEGRAM_CHAT_WILLIAN", "TELEGRAM_CHAT_MAE")
        )
        faltam += [
            f"{n} (ou TELEGRAM_CHAT_ID)"
            for n, v in (("TELEGRAM_CHAT_WILLIAN", willian), ("TELEGRAM_CHAT_MAE", mae))
            if not v
        ]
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

        dias = sorted(
            {
                int(d)
                for d in lista("DIAS_RESUMO")
                if d.isascii() and d.isdigit() and 1 <= int(d) <= 31
            }
        )
        return cls(
            usuario,
            senha.replace(" ", ""),
            cemig,
            token,
            willian,
            mae,
            env.get("TELEGRAM_CHAT_XML", "").strip() or None,
            lista("ENCAMINHADORES") | {usuario.lower()},
            lista("DOMINIOS_CEMIG") or frozenset({CEMIG_DOMINIO}),
            lista("DOMINIOS_BESS") or frozenset({BESS_DOMINIO}),
            inteiro("DIA_ENVIO_MENSAIS", 17, 1, 31),
            tuple(dias) or (17, 20),
            inteiro("ANTECEDENCIA_MINIMA_DIAS", 2, 0, 31),
            inteiro("PERCENTUAL_ANOMALIA", 25, 1, 1000),
            lista("TELEGRAM_ALLOWED_USER_IDS"),
        )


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
        return self.status == "encaminhado_por_voce" or (
            self.status == "ok"
            and any(self.dominio == d or self.dominio.endswith("." + d) for d in dominios)
        )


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
        props = {
            k: v.rpartition("@")[2] for k, v in re.findall(r"\b(header\.\w+|smtp\.\w+)=(\S+)", r)
        }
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
        return Auth(
            "arc", dominio, "⚠️ encaminhado: só o ARC é válido, remetente original não confirmado"
        )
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
        cab = texto[pos : pos + 4]
        if not re.fullmatch(r"[0-9]{4}", cab):
            return None
        tag, tam = cab[:2], int(cab[2:])
        valor = texto[pos + 4 : pos + 4 + tam]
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
        linhas = texto[m.start() : m.start() + 900].split("\n")[:12]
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
    return min(
        (base + timedelta(days=9000 * c) for c in range(3)), key=lambda d: abs(d - referencia)
    )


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
    bess = (
        digitos[:4] == BESS_BANCO + "9"
        and livre[12:16] == BESS_AGENCIA
        and livre[16:22] == BESS_CONTA
        and livre[22:] == "000"
    )
    return Linha(
        digitos,
        f"{centavos / 100:.2f}" if centavos else None,
        vencimento_do_fator(int(digitos[33:37]), referencia),
        bess,
    )


def ler_arrecadacao(digitos: str, segmento: str) -> Linha | None:
    """Linha de concessionária (48 dígitos: produto 8 e o segmento esperado)."""
    if not re.fullmatch(rf"8{segmento}[6-9][0-9]{{45}}", digitos):
        return None
    dv = mod10 if digitos[2] in "67" else mod11_arrecadacao
    blocos = [digitos[i : i + 12] for i in range(0, 48, 12)]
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
    re.ASCII,
)
RE_ARRECADACAO = re.compile(
    r"(?<!\d)(?=(8\d{10}[-.\s]{0,3}\d(?:\s{0,5}\d{11}[-.\s]{0,3}\d){3})(?!\d))", re.ASCII
)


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
    return AVISOS[codigo].format(
        nome=c.nome.title() if c else "Bess Tecidos",
        recebedores=" ou ".join(c.recebedores) if c else "BESS",
    )


def origem_suspeita(alertas) -> bool:
    return any(a.startswith("origem") for a in alertas)


PAGAVEIS = (*(c.tipo for c in CONCESSIONARIAS), "boleto")
ORDEM = {tipo: i for i, tipo in enumerate((*PAGAVEIS, "danfe", "outro", "xml"))}


def normalizar(texto: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return " ".join(sem_acento.upper().split())


_MESES = (
    "JAN(?:EIRO)?",
    "FEV(?:EREIRO)?",
    "MAR(?:CO)?",
    "ABR(?:IL)?",
    "MAIO?",
    "JUN(?:HO)?",
    "JUL(?:HO)?",
    "AGO(?:STO)?",
    "SET(?:EMBRO)?",
    "OUT(?:UBRO)?",
    "NOV(?:EMBRO)?",
    "DEZ(?:EMBRO)?",
)
_NOME_MES = "|".join(_MESES)
RE_DATA = re.compile(
    rf"(?<![\d/.-])(\d{{1,2}})(?:([/.-])(\d{{1,2}})\2(20\d\d)|/(\d{{1,2}})/(\d\d)"
    rf"|O? DE ({_NOME_MES}) DE (20\d\d))(?![\d/])",
    re.ASCII,
)
RE_MES_ANO = re.compile(
    rf"(?<![\d/.-])(?<!\d DE )(?:(0?[1-9]|1[0-2]) ?/ ?(20\d\d)"
    rf"|\b({_NOME_MES})(?: ?[/-] ?(20\d\d|\d\d)| (?:DE )?(20\d\d)))(?![\d/])",
    re.ASCII,
)

RE_VENCIMENTO = re.compile(r"\b(?:VENCIMENTO|VENCTO|VENC|VENCE (?:EM|DIA))\b")
RE_VALIDADE = re.compile(r"\b(?:DATA DE VALIDADE|VALID[AO] ATE|PAG(?:AR|UE|AVEL) ATE)\b")
RE_REFERENCIA = re.compile(r"\b(?:REFERENCIA|REFERENTE|REF|MES ?/ ?ANO|COMPETENCIA)\b")
# Rótulos de outras datas, que podem dividir a linha com o vencimento.
RE_OUTRAS_DATAS = re.compile(
    r"\b(?:EMISSAO|LEITURA|APRESENTACAO|CORTE|PROCESSAMENTO|DATA D[EO] (?:PAGAMENTO|DOCUMENTO))\b"
)
RE_NADA = re.compile(r"(?!)")
RE_FRASE_VENCIMENTO = re.compile(
    r"\b(?:APOS|ATE|ANTES|DEPOIS|PARTIR) (?:[OA] |D[OAE] )?(?:DATA D[EO] )?VENCIMENTO\b"
)
RE_CONTA_ANTIGA = re.compile(r"\b(?:ANTERIOR(?:ES)?|EM ABERTO|EM ATRASO|VENCID[AO]S?)\b")


def _numero_mes(nome: str) -> int:
    return next(i for i, m in enumerate(_MESES, 1) if re.fullmatch(m, nome))


def _datas(linha: str) -> list[tuple[int, str]]:
    achadas = []
    for m in RE_DATA.finditer(linha):
        dia, _, mes, ano, mes_curto, ano_curto, nome, ano_extenso = m.groups()
        try:
            d = date(
                int(ano or ano_extenso or "20" + ano_curto),
                _numero_mes(nome) if nome else int(mes or mes_curto),
                int(dia),
            )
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
    r"\b(?:(?:VALOR|TOTAL)(?: TOTAL)? (?:A PAGAR|D[OAE] (?:DOCUMENTO|CONTA|FATURA|BOLETO))|VALOR TOTAL)\b"
)
RE_VALOR = re.compile(r"(?<![\d.,])(\d{1,3}(?:\.\d{3})+|\d{1,7}),(\d\d)(?![\d,%])", re.ASCII)


def _valores(linha: str) -> list[tuple[int, int]]:
    return [
        (m.start(), int(m.group(1).replace(".", "") + m.group(2))) for m in RE_VALOR.finditer(linha)
    ]


def extrair_valor(texto: str) -> int | None:
    """Valor em centavos, só quando rotulado como total a pagar."""
    linhas = [
        n for l in texto.splitlines() if (n := normalizar(l)) and not RE_CONTA_ANTIGA.search(n)
    ]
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
            resto = linha[m.end() :]
            if valores := ler(resto):
                pos, valor = valores[0]
                if pos <= 60 and not outros.search(resto[:pos]):
                    achados.add(valor)
                continue
            if ler(linha) or (i and outros.search(linhas[i - 1]) and not ler(linhas[i - 1])):
                continue
            posicao = len(outros.findall(linha[: m.start()]))
            total = len(outros.findall(linha)) + 1
            for abaixo in linhas[i + 1 : i + 5]:
                if valores := ler(abaixo):
                    if len(valores) == total and _so_valores(abaixo):
                        achados.add(valores[posicao][1])
                    break
                if outros.search(abaixo):
                    break
    return achados.pop() if len(achados) == 1 else None


def extrair_vencimento(texto: str) -> str | None:
    linhas = [
        RE_FRASE_VENCIMENTO.sub("", n)
        for l in texto.splitlines()
        if (n := normalizar(l)) and not RE_CONTA_ANTIGA.search(n)
    ]
    if any(_datas(l) for l in linhas) and any(RE_VENCIMENTO.search(l) for l in linhas):
        return _valor_rotulado(linhas, RE_VENCIMENTO, _datas, RE_OUTRAS_DATAS)
    return _valor_rotulado(linhas, RE_VALIDADE, _datas, RE_OUTRAS_DATAS)


def extrair_referencia(texto: str) -> str | None:
    """Mês de referência (MM/AAAA), só quando o texto o declara."""
    linhas = [
        n for l in texto.splitlines() if (n := normalizar(l)) and not RE_CONTA_ANTIGA.search(n)
    ]
    return _valor_rotulado(linhas, RE_REFERENCIA, _meses_ano, RE_NADA)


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
    if (
        RE_BOLETO.search(texto)
        or "FICHA DE COMPENSACAO" in n
        or "RECIBO DO PAGADOR" in n
        or "LINHA DIGITAVEL" in n
    ):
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
    return max(
        citadas, key=lambda x: (auth.status == "ok" and auth.comprova(cfg.dominios(x[1])), x[0])
    )[1]


def doc_concessionaria(
    c: Concessionaria, dados: bytes, nome: str, texto: str, oficial: bool
) -> Doc:
    doc = Doc(
        c.tipo,
        c.titulo,
        nome,
        dados,
        referencia=extrair_referencia(texto),
        vencimento=extrair_vencimento(texto),
    )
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


def doc_boleto(
    dados: bytes,
    nome: str,
    texto: str,
    referencia: date,
    oficial: bool,
    eh_bess: bool,
    so: str | None = None,
) -> Doc:
    """Boleto com uma linha digitável; "so" escolhe qual, se a página tiver várias."""
    linhas = extrair_boletos(texto, referencia)
    boas = [l for l in linhas if l.conta_bess]
    if not boas and (linhas or not eh_bess):
        return Doc(
            "outro",
            "🧾 Boleto NÃO conferido",
            nome,
            dados,
            alertas=["outra_conta" if linhas else "sem_linha"],
        )
    doc = Doc(
        "boleto",
        "🧾 Boleto Bess Tecidos",
        nome,
        dados,
        referencia=extrair_referencia(texto),
        vencimento=extrair_vencimento(texto),
        valor=extrair_valor(texto),
    )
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


def docs_boleto(
    dados: bytes, nome: str, textos: list[str], referencia: date, oficial: bool, eh_bess: bool
) -> list[Doc]:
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
    return [
        doc_boleto(
            recortar(dados, ps),
            f"{n}-{nome}",
            "\n".join(textos[i] for i in ps),
            referencia,
            oficial,
            eh_bess,
            so=d,
        )
        for n, (d, ps) in enumerate(paginas.items(), 1)
    ]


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
        return [Doc("outro", "📄 Documento não identificado", nome, dados, alertas=["emissor"])]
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
            docs += docs_boleto(
                parte,
                nome_parte,
                [paginas[i] for i in indices],
                referencia,
                oficial,
                BESS_NOME.search(n) is not None,
            )
        elif BESS_NOME.search(normalizar(texto_parte)):
            danfe = Doc(
                "danfe", "📦 DANFE Bess Tecidos", nome_parte, parte, rotulo=numero_nf(texto_parte)
            )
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
    numeros = {
        m.replace(".", "").lstrip("0")
        for m in re.findall(r"(?<![\d.])\d{3}\.\d{3}\.\d{3}(?![\d.,-])", texto, re.ASCII)
    }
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
    return Doc(
        "xml", "🗂️ XML NF-e Bess Tecidos", nome, dados, campos=[("NF-e", numero, 20)], rotulo=numero
    )


# ---------------------------------------------------------------------- e-mail


def decodificar(valor) -> str:
    try:
        texto = str(make_header(decode_header(str(valor or ""))))
    except (ValueError, LookupError):
        texto = str(valor or "")
    return " ".join(texto.split())


def nome_seguro(nome: str, extensao: str) -> str:
    base = re.sub(r"[^\w.-]+", "_", re.split(r"[\\/]", nome)[-1])
    base = (
        re.sub(rf"{re.escape(extensao)}$", "", base, flags=re.IGNORECASE).strip("._") or "documento"
    )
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
            except Exception as e:  # noqa: BLE001 - um PDF corrompido não pode derrubar os demais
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
    except Exception as e:  # noqa: BLE001 - só o tipo: um traceback exporia dados no log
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
        raise RuntimeError(resultado)  # noqa: TRY004 - a str é o erro vindo do filho
    return resultado
