"""
db.py — Camada de dados do Vitrine & Caixa (versão Python + SQLite).

Toda a comunicação com o banco passa por este módulo. A interface (app.py)
nunca escreve SQL: ela chama as funções daqui.

Decisões de projeto:
- Valores em dinheiro são guardados em CENTAVOS (inteiros), evitando erros de
  ponto flutuante (0.1 + 0.2 = 0.30000000000000004).
- Todas as consultas usam parâmetros (?) — nunca concatenação de texto — o que
  impede injeção de SQL.
- Cada loja (empreendedor) tem um PIN de 4 dígitos. O PIN não é guardado: só
  o seu hash PBKDF2-SHA256 com "sal" aleatório.
- Uma venda é gravada numa TRANSAÇÃO: ou grava a venda, os itens, a baixa de
  estoque e os movimentos, ou não grava nada (atomicidade).
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import os
import re
import secrets
import sqlite3
import unicodedata
import zipfile
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import PurePosixPath
from zoneinfo import ZoneInfo

FUSO = ZoneInfo("America/Cuiaba")
CAMINHO_PADRAO = os.environ.get(
    "VITRINE_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "vitrine_caixa.db")
)

ESQUEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS lojas (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    nome          TEXT NOT NULL,
    slug          TEXT NOT NULL UNIQUE,          -- usado no link público da vitrine
    pin_hash      TEXT NOT NULL,
    pin_sal       TEXT NOT NULL,
    whatsapp      TEXT NOT NULL DEFAULT '',      -- só dígitos, com DDI 55
    estoque_minimo_padrao INTEGER NOT NULL DEFAULT 3,
    tamanho_fonte TEXT NOT NULL DEFAULT 'grande', -- padrao | grande | extra
    criado_em     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS produtos (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    loja_id        INTEGER NOT NULL REFERENCES lojas(id) ON DELETE CASCADE,
    nome           TEXT NOT NULL,
    categoria      TEXT NOT NULL DEFAULT '',
    descricao      TEXT NOT NULL DEFAULT '',      -- texto livre, até 500 caracteres
    variacao       TEXT NOT NULL DEFAULT '',      -- tamanho, cor, sabor etc., até 80 caracteres
    preco_centavos INTEGER NOT NULL CHECK (preco_centavos > 0),
    estoque        INTEGER NOT NULL DEFAULT 0 CHECK (estoque >= 0),
    estoque_minimo INTEGER NOT NULL DEFAULT 3 CHECK (estoque_minimo >= 0),
    foto           BLOB,
    foto_mime      TEXT,
    na_vitrine     INTEGER NOT NULL DEFAULT 1,
    ativo          INTEGER NOT NULL DEFAULT 1,   -- 0 = excluído (mantém histórico das vendas)
    criado_em      TEXT NOT NULL,
    atualizado_em  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_produtos_loja ON produtos(loja_id, ativo);

CREATE TABLE IF NOT EXISTS vendas (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    loja_id         INTEGER NOT NULL REFERENCES lojas(id) ON DELETE CASCADE,
    data_hora       TEXT NOT NULL,               -- horário de Cuiabá, ISO 8601
    total_centavos  INTEGER NOT NULL,
    forma_pagamento TEXT NOT NULL DEFAULT '',
    observacao      TEXT NOT NULL DEFAULT '',
    cliente         TEXT NOT NULL DEFAULT '',    -- nome do cliente (opcional)
    pago            INTEGER NOT NULL DEFAULT 1   -- 0 = fiado ainda não recebido
);
CREATE INDEX IF NOT EXISTS idx_vendas_loja_data ON vendas(loja_id, data_hora);

CREATE TABLE IF NOT EXISTS itens_venda (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    venda_id             INTEGER NOT NULL REFERENCES vendas(id) ON DELETE CASCADE,
    produto_id           INTEGER REFERENCES produtos(id),
    nome_produto         TEXT NOT NULL,          -- cópia do nome no momento da venda
    quantidade           INTEGER NOT NULL CHECK (quantidade > 0),
    preco_unit_centavos  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS movimentos_estoque (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    loja_id     INTEGER NOT NULL REFERENCES lojas(id) ON DELETE CASCADE,
    produto_id  INTEGER NOT NULL REFERENCES produtos(id),
    data_hora   TEXT NOT NULL,
    tipo        TEXT NOT NULL CHECK (tipo IN ('entrada', 'saida_venda', 'ajuste')),
    quantidade  INTEGER NOT NULL,                -- positivo entra, negativo sai
    venda_id    INTEGER REFERENCES vendas(id) ON DELETE SET NULL,
    observacao  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS avaliacoes (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    data_hora             TEXT NOT NULL,
    consentimento         INTEGER NOT NULL,
    atividade             TEXT NOT NULL DEFAULT '',
    tempo_empreende       TEXT NOT NULL DEFAULT '',
    controle_atual        TEXT NOT NULL DEFAULT '',
    usa_whatsapp          TEXT NOT NULL DEFAULT '',
    t5_cadastrou_produto  TEXT NOT NULL DEFAULT '',
    t6_pedido_whatsapp    TEXT NOT NULL DEFAULT '',
    t7_venda_estoque      TEXT NOT NULL DEFAULT '',
    t8_relatorio          TEXT NOT NULL DEFAULT '',
    t9_link_vitrine       TEXT NOT NULL DEFAULT '',
    facilidade            INTEGER NOT NULL CHECK (facilidade BETWEEN 1 AND 5),
    utilidade             INTEGER NOT NULL CHECK (utilidade BETWEEN 1 AND 5),
    funcoes               TEXT NOT NULL DEFAULT '',  -- separadas por " | "
    pretende_usar         TEXT NOT NULL DEFAULT '',
    dificuldades          TEXT NOT NULL DEFAULT '',
    sugestoes             TEXT NOT NULL DEFAULT '',
    depoimento            TEXT NOT NULL DEFAULT '',
    autoriza_depoimento   TEXT NOT NULL DEFAULT '',
    identificacao         TEXT NOT NULL DEFAULT ''
);
"""

# Opções do questionário (iguais às do questionário impresso)
TEMPO_EMPREENDE = ["Menos de 1 ano", "De 1 a 3 anos", "Mais de 3 anos"]
CONTROLE_ATUAL = ["Caderno/anotações", "Planilha", "De cabeça / não controlo", "Outro aplicativo", "Outro"]
SIM_NAO = ["Sim", "Não"]
RESULTADO_TAREFA = ["Consegui sozinho(a)", "Consegui com ajuda", "Não consegui", "Não testei"]
TAREFAS = [
    ("t5_cadastrou_produto", "5. Cadastrei um produto ou serviço"),
    ("t6_pedido_whatsapp", "6. Montei um pedido e enviei pelo WhatsApp"),
    ("t7_venda_estoque", "7. Registrei uma venda e vi o estoque baixar"),
    ("t8_relatorio", "8. Consultei o relatório de vendas"),
    ("t9_link_vitrine", "9. Gerei o link da minha vitrine"),
]
FUNCOES = [
    "Vitrine/catálogo com pedido pelo WhatsApp",
    "Controle de estoque e alerta de reposição",
    "Registro de vendas",
    "Relatório de vendas do dia/mês",
    "Backup em planilha (CSV)",
]
PRETENDE_USAR = ["Sim", "Talvez", "Não"]


class ErroValidacao(ValueError):
    """Erro de dado inválido, com mensagem pronta para mostrar ao usuário."""


class ErroEstoque(ValueError):
    """Venda com quantidade maior que o estoque disponível."""


# --------------------------------------------------------------------------
# Conexão
# --------------------------------------------------------------------------
def agora() -> str:
    return datetime.now(FUSO).replace(microsecond=0).isoformat(sep=" ")[:19]


@contextmanager
def conectar(caminho: str | None = None):
    """Abre uma conexão, cria as tabelas se preciso e faz commit/rollback."""
    con = sqlite3.connect(caminho or CAMINHO_PADRAO, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def iniciar_banco(caminho: str | None = None) -> None:
    with conectar(caminho) as con:
        con.executescript(ESQUEMA)
        _migrar(con)


# Colunas acrescentadas depois da 1ª versão. Bancos antigos recebem as colunas com valor padrão
# (ALTER TABLE ... ADD COLUMN), sem perder dados. Rodar de novo não muda nada (idempotente).
MIGRACOES = [
    ("vendas", "cliente", "TEXT NOT NULL DEFAULT ''", None),
    ("vendas", "pago", "INTEGER NOT NULL DEFAULT 1", "UPDATE vendas SET pago = 0 WHERE forma_pagamento = 'Fiado'"),
    ("lojas", "tamanho_fonte", "TEXT NOT NULL DEFAULT 'grande'", None),
    ("produtos", "descricao", "TEXT NOT NULL DEFAULT ''", None),
    ("produtos", "variacao", "TEXT NOT NULL DEFAULT ''", None),
]

# Tamanhos da letra escolhidos em Opções. O padrão do app é "grande".
TAMANHOS_FONTE = ("padrao", "grande", "extra")
ROTULO_FONTE = {"padrao": "Padrão", "grande": "Grande", "extra": "Extra grande"}


def _migrar(con) -> None:
    for tabela, coluna, tipo, depois in MIGRACOES:
        existentes = {r["name"] for r in con.execute(f"PRAGMA table_info({tabela})")}
        if coluna not in existentes:
            con.execute(f"ALTER TABLE {tabela} ADD COLUMN {coluna} {tipo}")
            if depois:
                con.execute(depois)


# --------------------------------------------------------------------------
# Utilitários
# --------------------------------------------------------------------------
def parse_preco(texto) -> int:
    """'12,50' / '12.50' / 'R$ 1.234,56' / '10' -> centavos. Erro se inválido."""
    s = re.sub(r"R\$|\s", "", str(texto or "")).strip()
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d{1,2})?", s):
        raise ErroValidacao("Informe um preço válido (ex.: 12,50).")
    return round(float(s) * 100)


def moeda(centavos: int | None) -> str:
    """1250 -> 'R$ 12,50'"""
    v = (centavos or 0) / 100
    txt = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {txt}"


def so_digitos(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def normalizar_whatsapp(numero: str) -> str:
    """'(65) 99999-0000' -> '5565999990000'. Vazio se inválido."""
    d = so_digitos(numero)
    if len(d) in (10, 11):
        d = "55" + d
    return d if 12 <= len(d) <= 13 else ""


def gerar_slug(nome: str) -> str:
    s = unicodedata.normalize("NFD", nome).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:30] or "loja"
    return f"{s}-{secrets.token_hex(2)}"


def _hash_pin(pin: str, sal: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(sal), 200_000).hex()


def validar_pin(pin: str) -> None:
    if not re.fullmatch(r"\d{4}", pin or ""):
        raise ErroValidacao("O PIN deve ter exatamente 4 números.")


def validar_tamanho_fonte(valor: str) -> str:
    v = (valor or "").strip().lower()
    if v not in TAMANHOS_FONTE:
        raise ErroValidacao("Escolha o tamanho da letra: Padrão, Grande ou Extra grande.")
    return v


def nome_com_variacao(nome: str, variacao: str | None) -> str:
    """Nome mostrado na venda e no WhatsApp: 'Bolinha (P / vermelho)'."""
    v = (variacao or "").strip()
    return f"{nome} ({v})" if v else nome


def _resumo_texto(texto: str, limite: int) -> str:
    t = " ".join((texto or "").split())
    if len(t) <= limite:
        return t
    return t[: limite - 1].rstrip() + "…"


def texto_pedido_whatsapp(nome_loja: str, itens: list[dict], *, cliente: str = "", obs: str = "",
                          rotulo_cliente: str = "Cliente") -> str:
    """Texto do pedido enviado pelo WhatsApp. itens: nome, variacao, descricao, quantidade, preco_centavos."""
    linhas = [f"*Pedido — {nome_loja}*", ""]
    for item in itens:
        qtd = int(item["quantidade"])
        linhas.append(f"• {qtd}x {nome_com_variacao(item['nome'], item.get('variacao'))} — "
                      f"{moeda(int(item['preco_centavos']) * qtd)}")
        desc = _resumo_texto(item.get("descricao") or "", 140)
        if desc:
            linhas.append(f"  {desc}")
    total = sum(int(i["preco_centavos"]) * int(i["quantidade"]) for i in itens)
    linhas += ["", f"*Total: {moeda(total)}*"]
    if (cliente or "").strip():
        linhas.append(f"{rotulo_cliente}: {cliente.strip()}")
    if (obs or "").strip():
        linhas.append(f"Obs.: {obs.strip()}")
    return "\n".join(linhas)


# --------------------------------------------------------------------------
# Lojas
# --------------------------------------------------------------------------
def criar_loja(nome: str, pin: str, whatsapp: str = "", caminho=None) -> dict:
    nome = (nome or "").strip()
    if not nome:
        raise ErroValidacao("Informe o nome do negócio.")
    if len(nome) > 60:
        raise ErroValidacao("O nome deve ter no máximo 60 caracteres.")
    validar_pin(pin)
    zap = normalizar_whatsapp(whatsapp)
    if whatsapp and not zap:
        raise ErroValidacao("WhatsApp inválido. Use DDD + número, ex.: (65) 99999-0000.")
    sal = secrets.token_hex(16)
    with conectar(caminho) as con:
        cur = con.execute(
            "INSERT INTO lojas (nome, slug, pin_hash, pin_sal, whatsapp, criado_em) VALUES (?, ?, ?, ?, ?, ?)",
            (nome, gerar_slug(nome), _hash_pin(pin, sal), sal, zap, agora()),
        )
        return obter_loja(cur.lastrowid, caminho, con=con)


def obter_loja(loja_id: int, caminho=None, con=None) -> dict | None:
    if con is None:
        with conectar(caminho) as c:
            return obter_loja(loja_id, con=c)
    r = con.execute(
        "SELECT id, nome, slug, whatsapp, estoque_minimo_padrao, tamanho_fonte, criado_em FROM lojas WHERE id = ?",
        (loja_id,),
    ).fetchone()
    return dict(r) if r else None


def obter_loja_por_slug(slug: str, caminho=None) -> dict | None:
    with conectar(caminho) as con:
        r = con.execute(
            "SELECT id, nome, slug, whatsapp, estoque_minimo_padrao, tamanho_fonte FROM lojas WHERE slug = ?",
            (slug,),
        ).fetchone()
        return dict(r) if r else None


def listar_lojas(caminho=None) -> list[dict]:
    with conectar(caminho) as con:
        return [dict(r) for r in con.execute("SELECT id, nome, slug FROM lojas ORDER BY nome COLLATE NOCASE")]


def verificar_pin(loja_id: int, pin: str, caminho=None) -> bool:
    with conectar(caminho) as con:
        r = con.execute("SELECT pin_hash, pin_sal FROM lojas WHERE id = ?", (loja_id,)).fetchone()
    if not r or not re.fullmatch(r"\d{4}", pin or ""):
        return False
    return hmac.compare_digest(r["pin_hash"], _hash_pin(pin, r["pin_sal"]))


def atualizar_loja(loja_id: int, nome: str, whatsapp: str, estoque_minimo_padrao: int,
                   tamanho_fonte: str | None = None, caminho=None) -> None:
    """Atualiza os dados da loja. tamanho_fonte=None mantém a escolha já gravada."""
    nome = (nome or "").strip()
    if not nome:
        raise ErroValidacao("Informe o nome do negócio.")
    zap = normalizar_whatsapp(whatsapp)
    if whatsapp and not zap:
        raise ErroValidacao("WhatsApp inválido. Use DDD + número, ex.: (65) 99999-0000.")
    if estoque_minimo_padrao < 0:
        raise ErroValidacao("O estoque mínimo padrão não pode ser negativo.")
    fonte = validar_tamanho_fonte(tamanho_fonte) if tamanho_fonte is not None else None
    with conectar(caminho) as con:
        if fonte is None:
            con.execute(
                "UPDATE lojas SET nome = ?, whatsapp = ?, estoque_minimo_padrao = ? WHERE id = ?",
                (nome, zap, int(estoque_minimo_padrao), loja_id),
            )
        else:
            con.execute(
                "UPDATE lojas SET nome = ?, whatsapp = ?, estoque_minimo_padrao = ?, tamanho_fonte = ? WHERE id = ?",
                (nome, zap, int(estoque_minimo_padrao), fonte, loja_id),
            )


def trocar_pin(loja_id: int, pin_atual: str, pin_novo: str, caminho=None) -> None:
    if not verificar_pin(loja_id, pin_atual, caminho):
        raise ErroValidacao("PIN atual incorreto.")
    validar_pin(pin_novo)
    sal = secrets.token_hex(16)
    with conectar(caminho) as con:
        con.execute("UPDATE lojas SET pin_hash = ?, pin_sal = ? WHERE id = ?", (_hash_pin(pin_novo, sal), sal, loja_id))


# --------------------------------------------------------------------------
# Produtos
# --------------------------------------------------------------------------
def _validar_produto(nome, preco_centavos, estoque, estoque_minimo, descricao="", variacao=""):
    erros = []
    if not (nome or "").strip():
        erros.append("Informe o nome do produto.")
    elif len(nome.strip()) > 80:
        erros.append("O nome deve ter no máximo 80 caracteres.")
    if len((descricao or "").strip()) > 500:
        erros.append("A descrição deve ter no máximo 500 caracteres.")
    if len((variacao or "").strip()) > 80:
        erros.append("A variação deve ter no máximo 80 caracteres.")
    if not isinstance(preco_centavos, int) or preco_centavos <= 0:
        erros.append("Informe um preço maior que zero.")
    if not isinstance(estoque, int) or estoque < 0:
        erros.append("O estoque deve ser um número inteiro maior ou igual a zero.")
    if not isinstance(estoque_minimo, int) or estoque_minimo < 0:
        erros.append("O alerta de estoque mínimo deve ser maior ou igual a zero.")
    if erros:
        raise ErroValidacao(" ".join(erros))


def salvar_produto(loja_id: int, nome: str, categoria: str, preco_centavos: int, estoque: int,
                   estoque_minimo: int, na_vitrine: bool = True, foto: bytes | None = None,
                   foto_mime: str | None = None, produto_id: int | None = None,
                   remover_foto: bool = False, descricao: str = "", variacao: str = "", caminho=None) -> int:
    """Cria (produto_id=None) ou atualiza um produto. Retorna o id."""
    _validar_produto(nome, preco_centavos, estoque, estoque_minimo, descricao, variacao)
    nome, categoria, t = nome.strip(), (categoria or "").strip(), agora()
    descricao, variacao = (descricao or "").strip(), (variacao or "").strip()
    with conectar(caminho) as con:
        if produto_id is None:
            cur = con.execute(
                """INSERT INTO produtos (loja_id, nome, categoria, descricao, variacao, preco_centavos, estoque,
                       estoque_minimo, foto, foto_mime, na_vitrine, criado_em, atualizado_em)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (loja_id, nome, categoria, descricao, variacao, preco_centavos, estoque, estoque_minimo,
                 foto, foto_mime, int(na_vitrine), t, t),
            )
            pid = cur.lastrowid
            if estoque > 0:
                con.execute(
                    "INSERT INTO movimentos_estoque (loja_id, produto_id, data_hora, tipo, quantidade, observacao) VALUES (?, ?, ?, 'entrada', ?, ?)",
                    (loja_id, pid, t, estoque, "Estoque inicial"),
                )
            return pid
        atual = con.execute(
            "SELECT estoque FROM produtos WHERE id = ? AND loja_id = ? AND ativo = 1", (produto_id, loja_id)
        ).fetchone()
        if not atual:
            raise ErroValidacao("Produto não encontrado.")
        con.execute(
            """UPDATE produtos SET nome = ?, categoria = ?, descricao = ?, variacao = ?, preco_centavos = ?,
                   estoque = ?, estoque_minimo = ?, na_vitrine = ?, atualizado_em = ? WHERE id = ? AND loja_id = ?""",
            (nome, categoria, descricao, variacao, preco_centavos, estoque, estoque_minimo,
             int(na_vitrine), t, produto_id, loja_id),
        )
        if foto is not None:
            con.execute("UPDATE produtos SET foto = ?, foto_mime = ? WHERE id = ? AND loja_id = ?",
                        (foto, foto_mime, produto_id, loja_id))
        elif remover_foto:
            con.execute("UPDATE produtos SET foto = NULL, foto_mime = NULL WHERE id = ? AND loja_id = ?",
                        (produto_id, loja_id))
        dif = estoque - atual["estoque"]
        if dif:
            con.execute(
                "INSERT INTO movimentos_estoque (loja_id, produto_id, data_hora, tipo, quantidade, observacao) VALUES (?, ?, ?, 'ajuste', ?, ?)",
                (loja_id, produto_id, t, dif, "Ajuste na edição do produto"),
            )
        return produto_id


def repor_estoque(loja_id: int, produto_id: int, quantidade: int, caminho=None) -> None:
    if not isinstance(quantidade, int) or quantidade <= 0:
        raise ErroValidacao("Informe uma quantidade maior que zero.")
    with conectar(caminho) as con:
        cur = con.execute(
            "UPDATE produtos SET estoque = estoque + ?, atualizado_em = ? WHERE id = ? AND loja_id = ? AND ativo = 1",
            (quantidade, agora(), produto_id, loja_id),
        )
        if cur.rowcount != 1:
            raise ErroValidacao("Produto não encontrado.")
        con.execute(
            "INSERT INTO movimentos_estoque (loja_id, produto_id, data_hora, tipo, quantidade, observacao) VALUES (?, ?, ?, 'entrada', ?, ?)",
            (loja_id, produto_id, agora(), quantidade, "Reposição"),
        )


def excluir_produto(loja_id: int, produto_id: int, caminho=None) -> None:
    """Exclusão lógica: some das telas, mas as vendas antigas continuam no relatório."""
    with conectar(caminho) as con:
        con.execute(
            "UPDATE produtos SET ativo = 0, na_vitrine = 0, foto = NULL, atualizado_em = ? WHERE id = ? AND loja_id = ?",
            (agora(), produto_id, loja_id),
        )


def listar_produtos(loja_id: int, somente_vitrine: bool = False, com_foto: bool = True, caminho=None) -> list[dict]:
    colunas = ("id, nome, categoria, descricao, variacao, preco_centavos, estoque, estoque_minimo, "
               "na_vitrine, foto_mime") + (", foto" if com_foto else "")
    sql = f"SELECT {colunas} FROM produtos WHERE loja_id = ? AND ativo = 1"
    if somente_vitrine:
        sql += " AND na_vitrine = 1"
    sql += " ORDER BY nome COLLATE NOCASE"
    with conectar(caminho) as con:
        return [dict(r) for r in con.execute(sql, (loja_id,))]


def produtos_estoque_baixo(loja_id: int, caminho=None) -> list[dict]:
    with conectar(caminho) as con:
        return [dict(r) for r in con.execute(
            """SELECT id, nome, estoque, estoque_minimo FROM produtos
               WHERE loja_id = ? AND ativo = 1 AND estoque <= estoque_minimo
               ORDER BY estoque, nome COLLATE NOCASE""", (loja_id,))]


# --------------------------------------------------------------------------
# Vendas
# --------------------------------------------------------------------------
FORMAS_PAGAMENTO = ["Dinheiro", "Pix", "Cartão de débito", "Cartão de crédito", "Fiado", "Outro"]
FORMAS_A_PRAZO = {"Fiado"}  # vendas nessas formas começam como "a receber"


def registrar_venda(loja_id: int, itens: dict[int, int], forma_pagamento: str = "", observacao: str = "",
                    caminho=None, cliente: str = "") -> int:
    """itens = {produto_id: quantidade}. Baixa o estoque numa única transação.
    Venda "Fiado" fica como a receber (pago = 0) até ser marcada como paga."""
    itens = {int(k): int(v) for k, v in itens.items() if int(v) > 0}
    if not itens:
        raise ErroValidacao("Adicione pelo menos um produto à venda.")
    with conectar(caminho) as con:
        con.execute("BEGIN IMMEDIATE")  # trava escrita: evita duas vendas do mesmo estoque ao mesmo tempo
        marcadores = ",".join("?" * len(itens))
        prods = {r["id"]: r for r in con.execute(
            f"""SELECT id, nome, variacao, preco_centavos, estoque FROM produtos
                WHERE loja_id = ? AND ativo = 1 AND id IN ({marcadores})""",
            (loja_id, *itens.keys()))}
        faltando = []
        for pid, qtd in itens.items():
            p = prods.get(pid)
            if p is None:
                raise ErroValidacao("Um dos produtos da venda não existe mais.")
            if qtd > p["estoque"]:
                faltando.append(f"{p['nome']} (disponível: {p['estoque']})")
        if faltando:
            raise ErroEstoque("Estoque insuficiente: " + ", ".join(faltando))
        total = sum(prods[pid]["preco_centavos"] * q for pid, q in itens.items())
        t = agora()
        venda_id = con.execute(
            """INSERT INTO vendas (loja_id, data_hora, total_centavos, forma_pagamento, observacao, cliente, pago)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (loja_id, t, total, forma_pagamento or "", (observacao or "").strip(), (cliente or "").strip()[:60],
             0 if forma_pagamento in FORMAS_A_PRAZO else 1),
        ).lastrowid
        for pid, qtd in itens.items():
            p = prods[pid]
            con.execute(
                "INSERT INTO itens_venda (venda_id, produto_id, nome_produto, quantidade, preco_unit_centavos) VALUES (?, ?, ?, ?, ?)",
                (venda_id, pid, nome_com_variacao(p["nome"], p["variacao"]), qtd, p["preco_centavos"]),
            )
            con.execute("UPDATE produtos SET estoque = estoque - ?, atualizado_em = ? WHERE id = ? AND loja_id = ?",
                        (qtd, t, pid, loja_id))
            con.execute(
                "INSERT INTO movimentos_estoque (loja_id, produto_id, data_hora, tipo, quantidade, venda_id, observacao) VALUES (?, ?, ?, 'saida_venda', ?, ?, '')",
                (loja_id, pid, t, -qtd, venda_id),
            )
        return venda_id


def cancelar_venda(loja_id: int, venda_id: int, caminho=None) -> None:
    """Exclui a venda e devolve os itens ao estoque."""
    with conectar(caminho) as con:
        con.execute("BEGIN IMMEDIATE")
        v = con.execute("SELECT id FROM vendas WHERE id = ? AND loja_id = ?", (venda_id, loja_id)).fetchone()
        if not v:
            raise ErroValidacao("Venda não encontrada.")
        t = agora()
        for it in con.execute("SELECT produto_id, quantidade FROM itens_venda WHERE venda_id = ?", (venda_id,)).fetchall():
            if it["produto_id"] is None:
                continue
            con.execute("UPDATE produtos SET estoque = estoque + ? WHERE id = ? AND loja_id = ?",
                        (it["quantidade"], it["produto_id"], loja_id))
            con.execute(
                "INSERT INTO movimentos_estoque (loja_id, produto_id, data_hora, tipo, quantidade, observacao) VALUES (?, ?, ?, 'ajuste', ?, ?)",
                (loja_id, it["produto_id"], t, it["quantidade"], f"Venda nº {venda_id} cancelada"),
            )
        con.execute("DELETE FROM vendas WHERE id = ? AND loja_id = ?", (venda_id, loja_id))


def marcar_venda_paga(loja_id: int, venda_id: int, pago: bool = True, caminho=None) -> None:
    """Marca uma venda fiado como recebida (ou volta para a receber)."""
    with conectar(caminho) as con:
        cur = con.execute("UPDATE vendas SET pago = ? WHERE id = ? AND loja_id = ?", (int(bool(pago)), venda_id, loja_id))
        if cur.rowcount != 1:
            raise ErroValidacao("Venda não encontrada.")


def status_venda(venda: dict) -> str:
    """'PAGO' ou 'A RECEBER' (fiado ainda não pago)."""
    return "PAGO" if venda.get("pago", 1) else "A RECEBER"


def _intervalo(inicio: date, fim_exclusivo: date) -> tuple[str, str]:
    return inicio.isoformat() + " 00:00:00", fim_exclusivo.isoformat() + " 00:00:00"


def listar_vendas(loja_id: int, inicio: date, fim_exclusivo: date, caminho=None) -> list[dict]:
    a, b = _intervalo(inicio, fim_exclusivo)
    with conectar(caminho) as con:
        vendas = [dict(r) for r in con.execute(
            "SELECT * FROM vendas WHERE loja_id = ? AND data_hora >= ? AND data_hora < ? ORDER BY data_hora DESC",
            (loja_id, a, b))]
        for v in vendas:
            v["itens"] = [dict(r) for r in con.execute(
                "SELECT nome_produto, quantidade, preco_unit_centavos FROM itens_venda WHERE venda_id = ?", (v["id"],))]
        return vendas


def resumo_periodo(loja_id: int, inicio: date, fim_exclusivo: date, caminho=None) -> dict:
    """Total vendido, nº de vendas, ticket médio, mais vendidos e total por dia."""
    a, b = _intervalo(inicio, fim_exclusivo)
    with conectar(caminho) as con:
        tot = con.execute(
            """SELECT COUNT(*) AS n, COALESCE(SUM(total_centavos), 0) AS total,
                      COALESCE(SUM(CASE WHEN pago = 1 THEN total_centavos ELSE 0 END), 0) AS recebido
               FROM vendas WHERE loja_id = ? AND data_hora >= ? AND data_hora < ?""",
            (loja_id, a, b)).fetchone()
        itens = con.execute(
            """SELECT COALESCE(SUM(i.quantidade), 0) FROM itens_venda i JOIN vendas v ON v.id = i.venda_id
               WHERE v.loja_id = ? AND v.data_hora >= ? AND v.data_hora < ?""", (loja_id, a, b)).fetchone()[0]
        mais = [dict(r) for r in con.execute(
            """SELECT i.nome_produto AS produto, SUM(i.quantidade) AS quantidade,
                      SUM(i.quantidade * i.preco_unit_centavos) AS total_centavos
               FROM itens_venda i JOIN vendas v ON v.id = i.venda_id
               WHERE v.loja_id = ? AND v.data_hora >= ? AND v.data_hora < ?
               GROUP BY i.nome_produto ORDER BY quantidade DESC, total_centavos DESC, produto LIMIT 10""",
            (loja_id, a, b))]
        por_dia = [dict(r) for r in con.execute(
            """SELECT substr(data_hora, 1, 10) AS dia, COUNT(*) AS vendas, SUM(total_centavos) AS total_centavos
               FROM vendas WHERE loja_id = ? AND data_hora >= ? AND data_hora < ?
               GROUP BY dia ORDER BY dia""", (loja_id, a, b))]
        por_hora = [dict(r) for r in con.execute(
            """SELECT substr(data_hora, 12, 2) AS hora, SUM(total_centavos) AS total_centavos
               FROM vendas WHERE loja_id = ? AND data_hora >= ? AND data_hora < ?
               GROUP BY hora ORDER BY hora""", (loja_id, a, b))]
        por_categoria = [dict(r) for r in con.execute(
            """SELECT COALESCE(NULLIF(TRIM(p.categoria), ''), 'Sem categoria') AS grupo,
                      SUM(i.quantidade * i.preco_unit_centavos) AS total_centavos
               FROM itens_venda i JOIN vendas v ON v.id = i.venda_id LEFT JOIN produtos p ON p.id = i.produto_id
               WHERE v.loja_id = ? AND v.data_hora >= ? AND v.data_hora < ?
               GROUP BY grupo ORDER BY total_centavos DESC, grupo""", (loja_id, a, b))]
        por_forma = [dict(r) for r in con.execute(
            """SELECT COALESCE(NULLIF(forma_pagamento, ''), 'Não informado') AS grupo, SUM(total_centavos) AS total_centavos
               FROM vendas WHERE loja_id = ? AND data_hora >= ? AND data_hora < ?
               GROUP BY grupo ORDER BY total_centavos DESC, grupo""", (loja_id, a, b))]
    n, total = tot["n"], tot["total"]
    return {"n_vendas": n, "total_centavos": total, "ticket_medio_centavos": round(total / n) if n else 0, "n_itens": itens,
            "recebido_centavos": tot["recebido"], "a_receber_centavos": total - tot["recebido"],
            "mais_vendidos": mais, "por_dia": por_dia, "por_hora": por_hora,
            "por_categoria": por_categoria, "por_forma": por_forma}


# --------------------------------------------------------------------------
# Backup e restauração (CSV / zip)
# --------------------------------------------------------------------------
# O zip da Opções leva estas planilhas. O PIN nunca entra no arquivo.
CAMPOS_LOJA_CSV = ["nome", "whatsapp", "slug", "tamanho_fonte"]
CAMPOS_PRODUTOS_CSV = ["id", "nome", "categoria", "descricao", "variacao", "preco", "estoque",
                       "estoque_minimo", "na_vitrine", "criado_em", "atualizado_em"]
CAMPOS_VENDAS_CSV = ["venda_id", "data_hora", "forma_pagamento", "cliente", "situacao", "produto",
                     "produto_id", "quantidade", "preco_unit", "subtotal", "total_venda", "observacao"]
CAMPOS_MOV_CSV = ["data_hora", "produto", "produto_id", "tipo", "quantidade", "venda_id", "observacao"]
_ARQUIVOS_ZIP = {
    "loja.csv": "loja",
    "produtos.csv": "produtos",
    "vendas.csv": "vendas",
    "movimentos_estoque.csv": "movimentos",
}
_LIMITE_LINHAS = {"loja": 5, "produtos": 5000, "vendas": 20000, "movimentos": 20000}
_LIMITE_ARQUIVO = 8_000_000
_TIPOS_MOVIMENTO = {"entrada", "saida_venda", "ajuste"}


def dados_backup(loja_id: int, caminho=None) -> dict[str, list[dict]]:
    with conectar(caminho) as con:
        q = lambda sql: [dict(r) for r in con.execute(sql, (loja_id,))]  # noqa: E731
        return {
            "produtos": q("""SELECT id, nome, categoria, descricao, variacao, preco_centavos/100.0 AS preco,
                                    estoque, estoque_minimo, na_vitrine, criado_em, atualizado_em
                             FROM produtos WHERE loja_id = ? AND ativo = 1 ORDER BY nome COLLATE NOCASE"""),
            "vendas": q("""SELECT v.id AS venda_id, v.data_hora, v.forma_pagamento, v.cliente,
                                  CASE WHEN v.pago = 1 THEN 'pago' ELSE 'a receber' END AS situacao,
                                  i.nome_produto AS produto, i.produto_id AS produto_id,
                                  i.quantidade, i.preco_unit_centavos/100.0 AS preco_unit,
                                  i.quantidade*i.preco_unit_centavos/100.0 AS subtotal, v.total_centavos/100.0 AS total_venda,
                                  v.observacao
                           FROM vendas v JOIN itens_venda i ON i.venda_id = v.id WHERE v.loja_id = ?
                           ORDER BY v.data_hora, v.id, i.id"""),
            "movimentos_estoque": q("""SELECT m.data_hora, p.nome AS produto, m.produto_id AS produto_id, m.tipo,
                                             m.quantidade, m.venda_id, m.observacao
                                       FROM movimentos_estoque m JOIN produtos p ON p.id = m.produto_id
                                       WHERE m.loja_id = ? ORDER BY m.data_hora, m.id"""),
        }


def _fmt_csv(valor):
    if isinstance(valor, float):
        return f"{valor:.2f}".replace(".", ",")
    if valor is None:
        return ""
    return valor


def _csv_bytes(linhas: list[dict], campos: list[str]) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=campos, delimiter=";", extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for linha in linhas:
        w.writerow({c: _fmt_csv(linha.get(c)) for c in campos})
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def gerar_backup_zip(loja_id: int, caminho=None) -> bytes:
    """Zip com loja.csv (sem PIN), produtos, vendas e movimentos. Planilhas vazias levam o cabeçalho."""
    dados = dados_backup(loja_id, caminho)
    with conectar(caminho) as con:
        loja = con.execute(
            "SELECT nome, whatsapp, slug, tamanho_fonte FROM lojas WHERE id = ?", (loja_id,)
        ).fetchone()
    if not loja:
        raise ErroValidacao("Loja não encontrada.")
    pacote = io.BytesIO()
    with zipfile.ZipFile(pacote, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("loja.csv", _csv_bytes([dict(loja)], CAMPOS_LOJA_CSV))
        z.writestr("produtos.csv", _csv_bytes(dados["produtos"], CAMPOS_PRODUTOS_CSV))
        z.writestr("vendas.csv", _csv_bytes(dados["vendas"], CAMPOS_VENDAS_CSV))
        z.writestr("movimentos_estoque.csv", _csv_bytes(dados["movimentos_estoque"], CAMPOS_MOV_CSV))
    return pacote.getvalue()


def loja_possui_dados(loja_id: int, caminho=None) -> bool:
    """True se a loja já tem produto, venda ou movimento — restaurar o zip completo pede confirmação."""
    with conectar(caminho) as con:
        n = con.execute(
            """SELECT (SELECT COUNT(*) FROM produtos WHERE loja_id = ?)
                    + (SELECT COUNT(*) FROM vendas WHERE loja_id = ?)
                    + (SELECT COUNT(*) FROM movimentos_estoque WHERE loja_id = ?)""",
            (loja_id, loja_id, loja_id),
        ).fetchone()[0]
    return bool(n)


def _erro_backup(erros: list[str]) -> None:
    if not erros:
        return
    mostra = erros[:8]
    texto = " ".join(mostra)
    if len(erros) > len(mostra):
        texto += f" E mais {len(erros) - len(mostra)} problema(s)."
    raise ErroValidacao("Não foi possível usar este backup. Nada foi alterado. " + texto)


def _ler_csv(texto: str) -> tuple[list[str], list[dict]]:
    texto = texto.lstrip("\ufeff")
    if not texto.strip():
        return [], []
    primeira = texto.splitlines()[0]
    delim = ";" if primeira.count(";") >= primeira.count(",") else ","
    reader = csv.DictReader(io.StringIO(texto), delimiter=delim)
    campos = [((c or "").replace("\ufeff", "").strip().lower()) for c in (reader.fieldnames or [])]
    if not campos or not any(campos):
        raise ErroValidacao("Planilha sem cabeçalho. Nada foi alterado.")
    linhas = []
    for bruta in reader:
        linha = {}
        for chave, valor in bruta.items():
            nome = ((chave or "").replace("\ufeff", "").strip().lower())
            if not nome:
                continue
            linha[nome] = valor.strip() if isinstance(valor, str) else ("" if valor is None else str(valor).strip())
        if any(linha.values()):
            linhas.append(linha)
    return campos, linhas


def _decodificar(bruto: bytes, nome: str) -> str:
    try:
        return bruto.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ErroValidacao(f"Não consegui ler {nome} como texto UTF-8. Nada foi alterado.") from None


def _inteiro_csv(texto: str) -> int | None:
    s = (texto or "").strip()
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+[,.]\d+", s):
        n = float(s.replace(",", "."))
        if n.is_integer():
            return int(n)
    return None


def _data_hora_csv(texto: str) -> str | None:
    s = (texto or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return None


def _flag_vitrine(texto: str) -> int | None:
    s = (texto or "").strip().lower()
    if s in {"1", "sim", "s", "true", "yes"}:
        return 1
    if s in {"0", "nao", "não", "n", "false", "no"}:
        return 0
    if s == "":
        return 1
    return None


def _pago_csv(situacao: str, forma: str) -> int | None:
    s = (situacao or "").strip().lower()
    if s in {"pago", "1", "sim", "paga"}:
        return 1
    if s in {"a receber", "a_receber", "0", "nao", "não", "fiado"}:
        return 0
    if s == "":
        return 0 if forma == "Fiado" else 1
    return None


def _id_csv(texto: str) -> int | None:
    s = (texto or "").strip()
    if not s:
        return None
    n = _inteiro_csv(s)
    return n if n and n > 0 else None


def _validar_produtos_csv(linhas: list[dict]) -> tuple[list[dict], list[str]]:
    produtos, erros = [], []
    for i, row in enumerate(linhas, start=2):
        nome = (row.get("nome") or "").strip()
        if not nome:
            erros.append(f"Produtos, linha {i}: informe o nome.")
            continue
        if len(nome) > 80:
            erros.append(f"Produtos, linha {i}: o nome deve ter no máximo 80 caracteres.")
        descricao = (row.get("descricao") or "").strip()
        variacao = (row.get("variacao") or "").strip()
        if len(descricao) > 500:
            erros.append(f"Produtos, linha {i}: a descrição deve ter no máximo 500 caracteres.")
        if len(variacao) > 80:
            erros.append(f"Produtos, linha {i}: a variação deve ter no máximo 80 caracteres.")
        preco_txt = row.get("preco", row.get("preço", ""))
        try:
            preco = parse_preco(preco_txt)
        except ErroValidacao:
            preco = 0
            erros.append(f"Produtos, linha {i}: preço inválido “{preco_txt}”.")
        else:
            if preco <= 0:
                erros.append(f"Produtos, linha {i}: informe um preço maior que zero.")
        estoque = _inteiro_csv(row.get("estoque") or "0")
        minimo = _inteiro_csv(row.get("estoque_minimo") or "0")
        if estoque is None or estoque < 0:
            erros.append(f"Produtos, linha {i}: estoque inválido.")
            estoque = 0
        if minimo is None or minimo < 0:
            erros.append(f"Produtos, linha {i}: estoque mínimo inválido.")
            minimo = 0
        vitrine = _flag_vitrine(row.get("na_vitrine", ""))
        if vitrine is None:
            erros.append(f"Produtos, linha {i}: “na_vitrine” deve ser 0 ou 1.")
            vitrine = 1
        criado = (row.get("criado_em") or "").strip()
        atualizado = (row.get("atualizado_em") or "").strip()
        if criado:
            criado = _data_hora_csv(criado) or ""
            if not criado:
                erros.append(f"Produtos, linha {i}: data de criação inválida.")
        if atualizado:
            atualizado = _data_hora_csv(atualizado) or ""
            if not atualizado:
                erros.append(f"Produtos, linha {i}: data de atualização inválida.")
        produtos.append({
            "id_original": _id_csv(row.get("id") or ""),
            "nome": nome, "categoria": (row.get("categoria") or "").strip(),
            "descricao": descricao, "variacao": variacao, "preco_centavos": preco,
            "estoque": estoque, "estoque_minimo": minimo, "na_vitrine": vitrine,
            "criado_em": criado, "atualizado_em": atualizado,
        })
    return produtos, erros


def _validar_vendas_csv(linhas: list[dict]) -> tuple[list[dict], list[str], list[str]]:
    erros, avisos = [], []
    grupos: dict[str, dict] = {}
    for i, row in enumerate(linhas, start=2):
        vid = (row.get("venda_id") or row.get("id") or "").strip()
        if not vid:
            erros.append(f"Vendas, linha {i}: falta o número da venda (venda_id).")
            continue
        quando = _data_hora_csv(row.get("data_hora") or "")
        if not quando:
            erros.append(f"Vendas, linha {i}: data inválida.")
            quando = ""
        forma = (row.get("forma_pagamento") or "").strip()
        if len(forma) > 40:
            forma = forma[:40]
            avisos.append("Uma forma de pagamento longa foi encurtada.")
        cliente = (row.get("cliente") or "").strip()
        if len(cliente) > 60:
            cliente = cliente[:60]
            avisos.append("Um nome de cliente longo foi encurtado para 60 caracteres.")
        pago = _pago_csv(row.get("situacao", ""), forma)
        if pago is None:
            erros.append(f"Vendas, linha {i}: situação inválida (use “pago” ou “a receber”).")
            pago = 1
        obs = (row.get("observacao") or "").strip()
        if len(obs) > 500:
            obs = obs[:500]
            avisos.append("Uma observação longa foi encurtada.")
        qtd = _inteiro_csv(row.get("quantidade") or "")
        if qtd is None or qtd <= 0:
            erros.append(f"Vendas, linha {i}: quantidade inválida.")
            qtd = 0
        try:
            unit = parse_preco(row.get("preco_unit") or "")
        except ErroValidacao:
            unit = 0
            erros.append(f"Vendas, linha {i}: preço unitário inválido.")
        produto = (row.get("produto") or "").strip()
        if not produto:
            erros.append(f"Vendas, linha {i}: informe o nome do produto.")
        item = {"nome": produto, "quantidade": qtd, "preco_unit_centavos": unit,
                "produto_id": _id_csv(row.get("produto_id") or "")}
        if vid not in grupos:
            grupos[vid] = {"id_original": vid, "data_hora": quando, "forma_pagamento": forma,
                           "cliente": cliente, "pago": pago, "observacao": obs, "itens": [item]}
        else:
            g = grupos[vid]
            if (g["data_hora"], g["forma_pagamento"], g["cliente"], g["pago"]) != (quando, forma, cliente, pago):
                erros.append(f"Vendas, linha {i}: a venda {vid} está com dados diferentes nas linhas.")
            g["itens"].append(item)
    vendas = []
    for g in grupos.values():
        total = sum(it["quantidade"] * it["preco_unit_centavos"] for it in g["itens"] if it["quantidade"] > 0)
        g["total_centavos"] = total
        vendas.append(g)
    return vendas, erros, avisos


def _validar_movimentos_csv(linhas: list[dict]) -> tuple[list[dict], list[str]]:
    movimentos, erros = [], []
    for i, row in enumerate(linhas, start=2):
        quando = _data_hora_csv(row.get("data_hora") or "")
        if not quando:
            erros.append(f"Movimentos, linha {i}: data inválida.")
        produto = (row.get("produto") or "").strip()
        if not produto:
            erros.append(f"Movimentos, linha {i}: informe o produto.")
        tipo = (row.get("tipo") or "").strip()
        if tipo not in _TIPOS_MOVIMENTO:
            erros.append(f"Movimentos, linha {i}: tipo inválido “{tipo}”.")
        qtd = _inteiro_csv(row.get("quantidade") or "")
        if qtd is None or qtd == 0:
            erros.append(f"Movimentos, linha {i}: quantidade inválida.")
            qtd = 0
        venda_id = (row.get("venda_id") or "").strip()
        movimentos.append({
            "data_hora": quando or "", "produto": produto, "produto_id": _id_csv(row.get("produto_id") or ""),
            "tipo": tipo, "quantidade": qtd, "venda_id_original": venda_id,
            "observacao": (row.get("observacao") or "").strip()[:500],
        })
    return movimentos, erros


def _validar_loja_csv(campos: list[str], linhas: list[dict]) -> tuple[dict | None, list[str], list[str]]:
    if not linhas:
        return None, [], []
    if len(linhas) != 1:
        return None, ["loja.csv deve ter uma única linha com os dados do negócio."], []
    row, erros, avisos = linhas[0], [], []
    nome = (row.get("nome") or "").strip()
    if not nome:
        erros.append("loja.csv: informe o nome do negócio.")
    elif len(nome) > 60:
        erros.append("loja.csv: o nome deve ter no máximo 60 caracteres.")
    loja: dict = {"nome": nome}
    if "whatsapp" in campos or "whatsapp" in row:
        bruto = row.get("whatsapp") or ""
        zap = normalizar_whatsapp(bruto) if bruto else ""
        if bruto and not zap:
            avisos.append("O WhatsApp do backup é inválido; o número desta loja foi mantido.")
        else:
            loja["whatsapp"] = zap
    slug = (row.get("slug") or "").strip().lower()
    if slug:
        if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) and len(slug) <= 40:
            loja["slug"] = slug
        else:
            avisos.append("O código da vitrine no backup é inválido; o link desta loja foi mantido.")
    fonte = (row.get("tamanho_fonte") or "").strip().lower()
    if fonte:
        if fonte in TAMANHOS_FONTE:
            loja["tamanho_fonte"] = fonte
        else:
            avisos.append("O tamanho da letra no backup não foi reconhecido; a escolha desta loja foi mantida.")
    return loja, erros, avisos


def _exigir_colunas(nome: str, campos: list[str], obrigatorias: set[str]) -> str | None:
    faltando = obrigatorias - set(campos)
    if faltando:
        lista = ", ".join(sorted(faltando))
        return f"{nome} não tem a(s) coluna(s): {lista}."
    return None


def _montar_backup(tabelas: dict[str, tuple[list[str], list[dict]]], presentes: set[str]) -> dict:
    erros: list[str] = []
    avisos: list[str] = []
    if "produtos" not in tabelas:
        raise ErroValidacao(
            "Não encontrei a planilha produtos.csv. Envie o .zip do backup completo ou o CSV de produtos. Nada foi alterado."
        )
    campos_p, linhas_p = tabelas["produtos"]
    msg = _exigir_colunas("produtos.csv", campos_p, {"nome"})
    if msg:
        erros.append(msg)
    if not ({"preco", "preço"} & set(campos_p)):
        erros.append("produtos.csv não tem a coluna preco.")
    if len(linhas_p) > _LIMITE_LINHAS["produtos"]:
        erros.append("produtos.csv tem linhas demais para este aplicativo.")
    produtos, erros_p = _validar_produtos_csv(linhas_p) if not erros else ([], [])
    erros.extend(erros_p)
    vendas, movimentos = [], []
    completo = "vendas" in presentes
    if "vendas" in tabelas:
        campos_v, linhas_v = tabelas["vendas"]
        if linhas_v:
            msg = _exigir_colunas("vendas.csv", campos_v, {"produto", "quantidade"})
            if msg:
                erros.append(msg)
            elif len(linhas_v) > _LIMITE_LINHAS["vendas"]:
                erros.append("vendas.csv tem linhas demais para este aplicativo.")
            else:
                vendas, erros_v, avisos_v = _validar_vendas_csv(linhas_v)
                erros.extend(erros_v)
                avisos.extend(avisos_v)
    if "movimentos" in tabelas:
        _, linhas_m = tabelas["movimentos"]
        if len(linhas_m) > _LIMITE_LINHAS["movimentos"]:
            erros.append("movimentos_estoque.csv tem linhas demais para este aplicativo.")
        else:
            movimentos, erros_m = _validar_movimentos_csv(linhas_m)
            erros.extend(erros_m)
    loja = None
    if "loja" in tabelas:
        campos_l, linhas_l = tabelas["loja"]
        if len(linhas_l) > _LIMITE_LINHAS["loja"]:
            erros.append("loja.csv tem linhas demais.")
        else:
            loja, erros_l, avisos_l = _validar_loja_csv(campos_l, linhas_l)
            erros.extend(erros_l)
            avisos.extend(avisos_l)
    _erro_backup(erros)
    # avisos repetidos (encurtar texto) ficam únicos, na ordem
    vistos, avisos_unicos = set(), []
    for a in avisos:
        if a not in vistos:
            vistos.add(a)
            avisos_unicos.append(a)
    partes = [f"{len(produtos)} produto(s)"]
    if completo:
        partes.append(f"{len(vendas)} venda(s)")
        partes.append(f"{len(movimentos)} movimento(s) de estoque")
    if loja and loja.get("nome"):
        partes.append(f"negócio no arquivo: {loja['nome']}")
    resumo = "Arquivo válido — " + ", ".join(partes) + "."
    if not completo:
        resumo += " Este arquivo não substitui vendas: produtos com o mesmo nome são atualizados e o restante da loja fica como está."
    return {"produtos": produtos, "vendas": vendas, "movimentos": movimentos, "loja": loja,
            "completo": completo, "avisos": avisos_unicos, "resumo": resumo}


def _abrir_zip(arquivo: bytes) -> dict[str, tuple[list[str], list[dict]]] | None:
    """Devolve as planilhas do zip, ou None se o arquivo não for um zip."""
    if arquivo[:2] != b"PK":
        return None
    try:
        zf = zipfile.ZipFile(io.BytesIO(arquivo))
    except zipfile.BadZipFile:
        raise ErroValidacao("O arquivo parece um zip, mas está corrompido. Nada foi alterado.") from None
    with zf:
        tabelas: dict[str, tuple[list[str], list[dict]]] = {}
        for info in zf.infolist():
            if info.is_dir():
                continue
            puro = PurePosixPath(info.filename.replace("\\", "/"))
            if puro.is_absolute() or ".." in puro.parts:
                continue
            chave = _ARQUIVOS_ZIP.get(puro.name.lower())
            if not chave:
                continue
            if info.file_size > _LIMITE_ARQUIVO:
                raise ErroValidacao(f"{puro.name} é grande demais. Nada foi alterado.")
            if chave in tabelas:
                raise ErroValidacao(f"O zip tem mais de um {puro.name}. Nada foi alterado.")
            tabelas[chave] = _ler_csv(_decodificar(zf.read(info), puro.name))
        return tabelas


def interpretar_backup(arquivo: bytes) -> dict:
    """Lê um zip de backup ou um CSV de produtos e valida tudo. Não grava no banco.

    completo=True quando o arquivo traz vendas.csv (mesmo vazia): dá para substituir
    produtos, vendas e movimentos. Caso contrário, só dá para atualizar produtos pelo nome.
    """
    if not arquivo:
        raise ErroValidacao("Arquivo vazio. Nada foi alterado.")
    if len(arquivo) > _LIMITE_ARQUIVO:
        raise ErroValidacao("Arquivo grande demais (máximo 8 MB). Nada foi alterado.")
    tabelas = _abrir_zip(arquivo)
    if tabelas is None:
        campos, linhas = _ler_csv(_decodificar(arquivo, "o arquivo"))
        nomes = set(campos)
        if "nome" in nomes and ({"preco", "preço"} & nomes):
            tabelas = {"produtos": (campos, linhas)}
        else:
            raise ErroValidacao(
                "Não reconheci este arquivo. Envie o .zip do backup completo ou a planilha de produtos (CSV). Nada foi alterado."
            )
    return _montar_backup(tabelas, set(tabelas))


def _apagar_dados_loja(con, loja_id: int) -> None:
    con.execute("DELETE FROM movimentos_estoque WHERE loja_id = ?", (loja_id,))
    con.execute("DELETE FROM vendas WHERE loja_id = ?", (loja_id,))  # itens_venda saem junto (ON DELETE CASCADE)
    con.execute("DELETE FROM produtos WHERE loja_id = ?", (loja_id,))


def _mapa_produtos_vazio() -> dict:
    return {"por_id": {}, "por_nome": {}, "por_composto": {}}


def _registrar_no_mapa(mapa: dict, id_original: int | None, nome: str, variacao: str, novo_id: int) -> None:
    if id_original:
        mapa["por_id"][str(id_original)] = novo_id
    mapa["por_nome"].setdefault(nome.casefold(), []).append(novo_id)
    mapa["por_composto"].setdefault(nome_com_variacao(nome, variacao).casefold(), []).append(novo_id)


def _buscar_produto_restaurado(mapa: dict, nome: str, id_original: int | None) -> int | None:
    """Acha o produto novo pelo id do backup, pelo nome com variação ou pelo nome simples."""
    if id_original and str(id_original) in mapa["por_id"]:
        return mapa["por_id"][str(id_original)]
    chave = (nome or "").casefold()
    for campo in ("por_composto", "por_nome"):
        ids = mapa[campo].get(chave) or []
        if len(ids) == 1:
            return ids[0]
    return None


def _inserir_produtos(con, loja_id: int, produtos: list[dict]) -> dict:
    """Insere o catálogo sem gerar movimento (o estoque já vem na planilha; o histórico vem à parte)."""
    t = agora()
    mapa = _mapa_produtos_vazio()
    for p in produtos:
        criado = p["criado_em"] or t
        cur = con.execute(
            """INSERT INTO produtos (loja_id, nome, categoria, descricao, variacao, preco_centavos, estoque,
                   estoque_minimo, na_vitrine, criado_em, atualizado_em)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (loja_id, p["nome"], p["categoria"], p["descricao"], p["variacao"], p["preco_centavos"],
             p["estoque"], p["estoque_minimo"], p["na_vitrine"], criado, p["atualizado_em"] or criado),
        )
        _registrar_no_mapa(mapa, p.get("id_original"), p["nome"], p["variacao"], cur.lastrowid)
    return mapa


def _inserir_vendas(con, loja_id: int, vendas: list[dict], mapa_produtos: dict) -> dict[str, int]:
    mapa = {}
    for v in vendas:
        vid = con.execute(
            """INSERT INTO vendas (loja_id, data_hora, total_centavos, forma_pagamento, observacao, cliente, pago)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (loja_id, v["data_hora"], v["total_centavos"], v["forma_pagamento"], v["observacao"], v["cliente"], v["pago"]),
        ).lastrowid
        mapa[str(v["id_original"])] = vid
        for it in v["itens"]:
            pid = _buscar_produto_restaurado(mapa_produtos, it["nome"], it.get("produto_id"))
            con.execute(
                """INSERT INTO itens_venda (venda_id, produto_id, nome_produto, quantidade, preco_unit_centavos)
                   VALUES (?, ?, ?, ?, ?)""",
                (vid, pid, it["nome"], it["quantidade"], it["preco_unit_centavos"]),
            )
    return mapa


def _inserir_movimentos(con, loja_id: int, movimentos: list[dict], mapa_produtos: dict,
                        mapa_vendas: dict[str, int]) -> tuple[int, list[str]]:
    avisos, gravados, ignorados = [], 0, 0
    for m in movimentos:
        pid = _buscar_produto_restaurado(mapa_produtos, m["produto"], m.get("produto_id"))
        if not pid:
            ignorados += 1
            continue
        venda_id = None
        if m["venda_id_original"]:
            venda_id = mapa_vendas.get(str(m["venda_id_original"]))
            if venda_id is None:
                avisos.append("Algum movimento apontava para uma venda que não está no arquivo; gravei sem esse vínculo.")
        con.execute(
            """INSERT INTO movimentos_estoque (loja_id, produto_id, data_hora, tipo, quantidade, venda_id, observacao)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (loja_id, pid, m["data_hora"], m["tipo"], m["quantidade"], venda_id, m["observacao"]),
        )
        gravados += 1
    if ignorados:
        avisos.append(f"{ignorados} movimento(s) de produto que não está no catálogo foram ignorados.")
    vistos, unicos = set(), []
    for a in avisos:
        if a not in vistos:
            vistos.add(a)
            unicos.append(a)
    return gravados, unicos


def _atualizar_produtos_por_nome(con, loja_id: int, produtos: list[dict]) -> tuple[int, int]:
    """Atualiza produtos ativos de mesmo nome e insere os novos. Não apaga os que ficaram de fora."""
    por_nome: dict[str, list] = {}
    for r in con.execute(
        "SELECT id, nome, estoque FROM produtos WHERE loja_id = ? AND ativo = 1 ORDER BY id", (loja_id,)
    ):
        por_nome.setdefault(r["nome"].casefold(), []).append(r)
    nomes_arquivo: dict[str, int] = {}
    for p in produtos:
        nomes_arquivo[p["nome"].casefold()] = nomes_arquivo.get(p["nome"].casefold(), 0) + 1
    ambiguos = [p["nome"] for p in produtos if nomes_arquivo[p["nome"].casefold()] > 1
                or len(por_nome.get(p["nome"].casefold(), [])) > 1]
    if ambiguos:
        raise ErroValidacao(
            "Há mais de um produto com o mesmo nome (“" + ambiguos[0] + "”). A planilha avulsa não dá para "
            "saber qual é qual. Envie o backup completo (.zip). Nada foi alterado."
        )
    atuais = {nome: linhas[0] for nome, linhas in por_nome.items()}
    t = agora()
    novos = atualizados = 0
    for p in produtos:
        atual = atuais.get(p["nome"].casefold())
        if atual is None:
            cur = con.execute(
                """INSERT INTO produtos (loja_id, nome, categoria, descricao, variacao, preco_centavos, estoque,
                       estoque_minimo, na_vitrine, criado_em, atualizado_em)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (loja_id, p["nome"], p["categoria"], p["descricao"], p["variacao"], p["preco_centavos"],
                 p["estoque"], p["estoque_minimo"], p["na_vitrine"], p["criado_em"] or t, p["atualizado_em"] or t),
            )
            if p["estoque"] > 0:
                con.execute(
                    """INSERT INTO movimentos_estoque (loja_id, produto_id, data_hora, tipo, quantidade, observacao)
                       VALUES (?, ?, ?, 'entrada', ?, ?)""",
                    (loja_id, cur.lastrowid, t, p["estoque"], "Restauração de backup"),
                )
            novos += 1
            continue
        con.execute(
            """UPDATE produtos SET nome = ?, categoria = ?, descricao = ?, variacao = ?, preco_centavos = ?,
                   estoque = ?, estoque_minimo = ?, na_vitrine = ?, atualizado_em = ? WHERE id = ? AND loja_id = ?""",
            (p["nome"], p["categoria"], p["descricao"], p["variacao"], p["preco_centavos"], p["estoque"],
             p["estoque_minimo"], p["na_vitrine"], t, atual["id"], loja_id),
        )
        dif = p["estoque"] - atual["estoque"]
        if dif:
            con.execute(
                """INSERT INTO movimentos_estoque (loja_id, produto_id, data_hora, tipo, quantidade, observacao)
                   VALUES (?, ?, ?, 'ajuste', ?, ?)""",
                (loja_id, atual["id"], t, dif, "Restauração de backup"),
            )
        atualizados += 1
    return novos, atualizados


def _aplicar_dados_loja(con, loja_id: int, loja_csv: dict | None) -> list[str]:
    if not loja_csv:
        return []
    avisos = []
    atual = con.execute("SELECT nome, slug FROM lojas WHERE id = ?", (loja_id,)).fetchone()
    campos, valores = [], []
    if loja_csv.get("nome"):
        campos.append("nome = ?")
        valores.append(loja_csv["nome"])
    if "whatsapp" in loja_csv:
        campos.append("whatsapp = ?")
        valores.append(loja_csv["whatsapp"])
    if loja_csv.get("tamanho_fonte"):
        campos.append("tamanho_fonte = ?")
        valores.append(loja_csv["tamanho_fonte"])
    slug = loja_csv.get("slug")
    if slug and slug != atual["slug"]:
        ocupado = con.execute("SELECT id FROM lojas WHERE slug = ? AND id != ?", (slug, loja_id)).fetchone()
        if ocupado:
            avisos.append("O link da vitrine do backup já pertence a outra loja; o link desta loja foi mantido.")
        else:
            campos.append("slug = ?")
            valores.append(slug)
            avisos.append("O link da vitrine voltou a ser o do backup.")
    if campos:
        con.execute(f"UPDATE lojas SET {', '.join(campos)} WHERE id = ?", (*valores, loja_id))
    return avisos


def _mensagem_restauracao(n_prod: int, n_vendas: int, n_mov: int, avisos: list[str], completo: bool,
                          novos: int = 0, atualizados: int = 0) -> str:
    if completo:
        base = (f"Backup restaurado nesta loja: {n_prod} produto(s), {n_vendas} venda(s) "
                f"e {n_mov} movimento(s) de estoque.")
    else:
        base = (f"Planilha aplicada: {atualizados} produto(s) atualizado(s) e {novos} novo(s). "
                "Vendas que já estavam na loja foram mantidas.")
    if avisos:
        base += " " + " ".join(avisos[:6])
    return base


def restaurar_backup(loja_id: int, arquivo: bytes, substituir: bool = False, caminho=None) -> dict:
    """Restaura um backup na loja indicada, sem mexer nas outras lojas.

    O zip completo (com vendas.csv) substitui produtos, vendas e movimentos desta loja.
    Se a loja já tiver dados, isso só acontece com substituir=True — sem a confirmação,
    nada é apagado. Um CSV só de produtos atualiza pelo nome e nunca apaga vendas.
    Fotos não voltam: o CSV não as guarda. O PIN também não.
    """
    dados = interpretar_backup(arquivo)
    if not dados["produtos"]:
        raise ErroValidacao("O backup não tem nenhum produto. Nada foi alterado.")
    avisos = list(dados["avisos"])
    with conectar(caminho) as con:
        try:
            con.execute("BEGIN IMMEDIATE")
            if not con.execute("SELECT id FROM lojas WHERE id = ?", (loja_id,)).fetchone():
                raise ErroValidacao("Loja não encontrada.")
            if dados["completo"]:
                n = con.execute(
                    """SELECT (SELECT COUNT(*) FROM produtos WHERE loja_id = ?)
                            + (SELECT COUNT(*) FROM vendas WHERE loja_id = ?)
                            + (SELECT COUNT(*) FROM movimentos_estoque WHERE loja_id = ?)""",
                    (loja_id, loja_id, loja_id),
                ).fetchone()[0]
                if n and not substituir:
                    raise ErroValidacao(
                        "Esta loja já tem produtos ou vendas. Marque a confirmação para substituir os dados "
                        "desta loja. Nada foi alterado."
                    )
                _apagar_dados_loja(con, loja_id)
                mapa_p = _inserir_produtos(con, loja_id, dados["produtos"])
                mapa_v = _inserir_vendas(con, loja_id, dados["vendas"], mapa_p)
                n_mov, avisos_mov = _inserir_movimentos(con, loja_id, dados["movimentos"], mapa_p, mapa_v)
                avisos.extend(avisos_mov)
                novos, atualizados = len(dados["produtos"]), 0
                n_vendas = len(dados["vendas"])
            else:
                if substituir:
                    raise ErroValidacao(
                        "Este arquivo não é o backup completo (falta vendas.csv). Para substituir vendas e "
                        "movimentos, envie o .zip gerado em Opções. Nada foi alterado."
                    )
                novos, atualizados = _atualizar_produtos_por_nome(con, loja_id, dados["produtos"])
                n_mov, n_vendas = 0, 0
            avisos.extend(_aplicar_dados_loja(con, loja_id, dados["loja"]))
        except sqlite3.IntegrityError as e:
            raise ErroValidacao("Não consegui restaurar por um vínculo no banco. Nada foi alterado.") from e
    return {
        "produtos": len(dados["produtos"]) if dados["completo"] else novos + atualizados,
        "vendas": n_vendas,
        "movimentos": n_mov,
        "avisos": avisos,
        "mensagem": _mensagem_restauracao(
            len(dados["produtos"]), n_vendas, n_mov, avisos, dados["completo"], novos, atualizados
        ),
    }


# --------------------------------------------------------------------------
# Avaliações (questionário de validação)
# --------------------------------------------------------------------------
CAMPOS_AVALIACAO = [
    "consentimento", "atividade", "tempo_empreende", "controle_atual", "usa_whatsapp",
    *[c for c, _ in TAREFAS], "facilidade", "utilidade", "funcoes", "pretende_usar",
    "dificuldades", "sugestoes", "depoimento", "autoriza_depoimento", "identificacao",
]


def salvar_avaliacao(resp: dict, caminho=None) -> int:
    if not resp.get("consentimento"):
        raise ErroValidacao("Marque que leu e concorda em participar.")
    for campo, nome in (("facilidade", "facilidade de uso"), ("utilidade", "utilidade")):
        if resp.get(campo) not in (1, 2, 3, 4, 5):
            raise ErroValidacao(f"Escolha uma nota de 1 a 5 para {nome}.")
    valores = dict(resp)
    if isinstance(valores.get("funcoes"), (list, tuple)):
        valores["funcoes"] = " | ".join(valores["funcoes"])
    valores["consentimento"] = 1
    linha = [valores.get(c) if valores.get(c) is not None else "" for c in CAMPOS_AVALIACAO]
    for i, c in enumerate(CAMPOS_AVALIACAO):
        if isinstance(linha[i], str):
            linha[i] = linha[i].strip()[:2000]
    with conectar(caminho) as con:
        cur = con.execute(
            f"INSERT INTO avaliacoes (data_hora, {', '.join(CAMPOS_AVALIACAO)}) VALUES (?, {', '.join('?' * len(CAMPOS_AVALIACAO))})",
            (agora(), *linha),
        )
        return cur.lastrowid


def listar_avaliacoes(caminho=None) -> list[dict]:
    with conectar(caminho) as con:
        return [dict(r) for r in con.execute("SELECT * FROM avaliacoes ORDER BY data_hora, id")]


def resumo_avaliacoes(caminho=None) -> dict:
    """Contagens e médias para o painel do pesquisador. Nada é estimado: tudo vem das respostas gravadas."""
    av = listar_avaliacoes(caminho)
    n = len(av)

    def contar(campo, opcoes):
        c = {o: 0 for o in opcoes}
        for a in av:
            if a[campo]:
                c[a[campo]] = c.get(a[campo], 0) + 1
        return c

    funcoes = {f: 0 for f in FUNCOES}
    for a in av:
        for f in filter(None, (x.strip() for x in a["funcoes"].split("|"))):
            funcoes[f] = funcoes.get(f, 0) + 1
    media = lambda campo: round(sum(a[campo] for a in av) / n, 2) if n else None  # noqa: E731
    return {
        "n": n,
        "media_facilidade": media("facilidade"),
        "media_utilidade": media("utilidade"),
        "dist_facilidade": {k: sum(1 for a in av if a["facilidade"] == k) for k in range(1, 6)},
        "dist_utilidade": {k: sum(1 for a in av if a["utilidade"] == k) for k in range(1, 6)},
        "tempo_empreende": contar("tempo_empreende", TEMPO_EMPREENDE),
        "controle_atual": contar("controle_atual", CONTROLE_ATUAL),
        "usa_whatsapp": contar("usa_whatsapp", SIM_NAO),
        "tarefas": {rot: contar(c, RESULTADO_TAREFA) for c, rot in TAREFAS},
        "funcoes": funcoes,
        "pretende_usar": contar("pretende_usar", PRETENDE_USAR),
        "comentarios": [
            {k: a[k] for k in ("id", "data_hora", "atividade", "dificuldades", "sugestoes", "depoimento",
                               "autoriza_depoimento", "identificacao")}
            for a in av if a["dificuldades"] or a["sugestoes"] or a["depoimento"]
        ],
    }
