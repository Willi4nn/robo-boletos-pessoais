"""state.json: leitura, gravação, migração e deduplicação, sem dados pessoais."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from parsers import AVISOS, MENSAIS, Config, Doc, Preparado, origem_suspeita


def hash_id(message_id: str) -> str:
    return hashlib.sha256("".join(message_id.split()).encode()).hexdigest()


# Únicos campos de um boleto que vão para o arquivo. Nada de Pix, linha digitável,
# documentos, e-mail ou nomes: o que não estiver aqui é descartado ao salvar.
CAMPOS_BOLETO = {
    "id12": "",
    "hash_msg": "",
    "fornecedor": "",
    "rotulo_curto": None,
    "referencia": None,  # AAAA-MM
    "vencimento": None,  # AAAA-MM-DD
    "valor_centavos": None,
    "status": "aguardando_envio",  # aguardando_envio | pendente | pago
    "recebido_em": None,
    "enviado_em": None,
    "pago_em": None,
    "chat_destino": "willian",
    "chat_id": None,
    "telegram_message_id": None,
    "avisos": (),  # códigos de AVISOS, nunca texto livre
    "anomalia_pct": None,
    "lembrete_vespera_enviado": False,
    "lembrete_dia_enviado": False,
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
            raise SystemExit(
                "state.json corrompido; restaure a versão anterior pelo git."
            ) from None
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
            "versao": 2,
            "inicializado": self.inicializado,
            "telegram_update_offset": self.offset,
            "telegram_offset_em": self.offset_em,
            "boletos": boletos,
            "resumos": self.resumos,
            "emails": self.emails,
            "vistos": sorted(self.vistos),
        }
        tmp = self.caminho.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(dados, indent=1, ensure_ascii=False) + "\n", "utf-8", newline="\n"
        )
        tmp.replace(self.caminho)

    def do_email(self, h: str) -> list[dict]:
        return [b for b in self.boletos.values() if b["hash_msg"] == h]


def chave_repetida(b: dict) -> tuple | None:
    """Identifica a mesma conta mensal recebida em dois e-mails (ex.: 2º aviso)."""
    if (
        b["fornecedor"] in MENSAIS
        and b["vencimento"]
        and b["valor_centavos"]
        and not origem_suspeita(b["avisos"])
    ):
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
        (
            o
            for o in unicos(estado.boletos.values())
            if o["fornecedor"] == b["fornecedor"]
            and o["valor_centavos"]
            and o["id12"] != b["id12"]
            and not origem_suspeita(o["avisos"])
            and o["recebido_em"] <= b["recebido_em"]
            and (chave_repetida(b) is None or chave_repetida(o) != chave_repetida(b))
        ),
        key=lambda o: o["recebido_em"],
    )[-6:]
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
            id12=id12,
            hash_msg=h,
            fornecedor=f,
            rotulo_curto=rotulo_valido(doc.rotulo),
            referencia=f"{doc.referencia[3:]}-{doc.referencia[:2]}" if doc.referencia else None,
            vencimento=f"{ano}-{mes}-{dia}" if doc.vencimento else None,
            valor_centavos=doc.valor,
            recebido_em=p.data.isoformat(),
            avisos=list(dict.fromkeys(doc.alertas)),
            chat_destino=doc.destino,
        )
        b["anomalia_pct"] = calcular_anomalia(b, estado, cfg.anomalia)
        pares.append((b, doc))
    return pares
