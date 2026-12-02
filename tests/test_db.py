"""Testes automáticos das regras de negócio (rodar: python -m pytest -q)."""
import io
import os
import sqlite3
import sys
import zipfile
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db  # noqa: E402


@pytest.fixture()
def banco(tmp_path):
    caminho = str(tmp_path / "teste.db")
    db.iniciar_banco(caminho)
    return caminho


def test_dinheiro():
    assert db.parse_preco("12,50") == 1250
    assert db.parse_preco("R$ 1.234,56") == 123456
    assert db.parse_preco("10") == 1000
    assert db.parse_preco("0.1") == 10
    with pytest.raises(db.ErroValidacao):
        db.parse_preco("abc")
    assert db.moeda(123456) == "R$ 1.234,56"


def test_whatsapp():
    assert db.normalizar_whatsapp("(65) 99999-0000") == "5565999990000"
    assert db.normalizar_whatsapp("+55 65 3333-0000") == "556533330000"
    assert db.normalizar_whatsapp("123") == ""


def test_pin_hash_e_isolamento(banco):
    a = db.criar_loja("Loja A", "1234", caminho=banco)
    b = db.criar_loja("Loja B", "9876", caminho=banco)
    with sqlite3.connect(banco) as con:
        hashes = [r[0] for r in con.execute("SELECT pin_hash FROM lojas")]
    assert "1234" not in hashes and all(len(h) == 64 for h in hashes)
    assert db.verificar_pin(a["id"], "1234", banco)
    assert not db.verificar_pin(a["id"], "9876", banco)
    assert not db.verificar_pin(a["id"], "' OR 1=1 --", banco)
    db.salvar_produto(a["id"], "Bolo", "Doces", 1000, 5, 2, caminho=banco)
    assert db.listar_produtos(b["id"], caminho=banco) == []
    with pytest.raises(db.ErroValidacao):
        db.criar_loja("X", "12a4", caminho=banco)


def test_venda_baixa_estoque_e_alerta(banco):
    loja = db.criar_loja("Loja", "1111", caminho=banco)
    bolo = db.salvar_produto(loja["id"], "Bolo", "Doces", 1200, 5, 3, caminho=banco)
    suco = db.salvar_produto(loja["id"], "Suco", "Bebidas", 600, 10, 2, caminho=banco)
    assert db.produtos_estoque_baixo(loja["id"], banco) == []
    vid = db.registrar_venda(loja["id"], {bolo: 2, suco: 1}, "Pix", caminho=banco)
    est = {p["nome"]: p["estoque"] for p in db.listar_produtos(loja["id"], caminho=banco)}
    assert est == {"Bolo": 3, "Suco": 9}
    assert [p["nome"] for p in db.produtos_estoque_baixo(loja["id"], banco)] == ["Bolo"]  # 3 <= 3
    with pytest.raises(db.ErroEstoque):
        db.registrar_venda(loja["id"], {bolo: 4}, caminho=banco)
    assert db.listar_produtos(loja["id"], caminho=banco)[0]["estoque"] == 3  # nada mudou (transação)
    hoje = datetime.now(db.FUSO).date()
    r = db.resumo_periodo(loja["id"], hoje, hoje + timedelta(days=1), banco)
    assert r["n_vendas"] == 1 and r["total_centavos"] == 3000 and r["ticket_medio_centavos"] == 3000 and r["n_itens"] == 3
    assert r["mais_vendidos"][0] == {"produto": "Bolo", "quantidade": 2, "total_centavos": 2400}
    mes = db.resumo_periodo(loja["id"], hoje.replace(day=1), hoje + timedelta(days=1), banco)
    assert mes["total_centavos"] == 3000
    db.cancelar_venda(loja["id"], vid, banco)
    est = {p["nome"]: p["estoque"] for p in db.listar_produtos(loja["id"], caminho=banco)}
    assert est == {"Bolo": 5, "Suco": 10}


def test_edicao_reposicao_exclusao(banco):
    loja = db.criar_loja("Loja", "1111", caminho=banco)
    pid = db.salvar_produto(loja["id"], "Bolo", "", 1000, 1, 2, caminho=banco)
    db.repor_estoque(loja["id"], pid, 4, banco)
    db.salvar_produto(loja["id"], "Bolo de pote", "Doces", 1500, 6, 2, na_vitrine=False, produto_id=pid, caminho=banco)
    p = db.listar_produtos(loja["id"], caminho=banco)[0]
    assert (p["nome"], p["preco_centavos"], p["estoque"], p["na_vitrine"]) == ("Bolo de pote", 1500, 6, 0)
    assert db.listar_produtos(loja["id"], somente_vitrine=True, caminho=banco) == []
    mov = db.dados_backup(loja["id"], banco)["movimentos_estoque"]
    assert [m["quantidade"] for m in mov] == [1, 4, 1]
    db.excluir_produto(loja["id"], pid, banco)
    assert db.listar_produtos(loja["id"], caminho=banco) == []


def test_avaliacoes(banco):
    base = {"consentimento": True, "tempo_empreende": "De 1 a 3 anos", "controle_atual": "Caderno/anotações",
            "usa_whatsapp": "Sim", "t5_cadastrou_produto": "Consegui sozinho(a)", "pretende_usar": "Sim"}
    db.salvar_avaliacao({**base, "facilidade": 4, "utilidade": 5, "funcoes": [db.FUNCOES[0], db.FUNCOES[2]]}, banco)
    db.salvar_avaliacao({**base, "facilidade": 5, "utilidade": 4, "funcoes": [db.FUNCOES[0]], "sugestoes": "x"}, banco)
    with pytest.raises(db.ErroValidacao):
        db.salvar_avaliacao({**base, "facilidade": 6, "utilidade": 4}, banco)
    with pytest.raises(db.ErroValidacao):
        db.salvar_avaliacao({**base, "consentimento": False, "facilidade": 3, "utilidade": 4}, banco)
    r = db.resumo_avaliacoes(banco)
    assert r["n"] == 2 and r["media_facilidade"] == 4.5 and r["media_utilidade"] == 4.5
    assert r["funcoes"][db.FUNCOES[0]] == 2 and r["funcoes"][db.FUNCOES[2]] == 1
    assert r["tarefas"]["5. Cadastrei um produto ou serviço"]["Consegui sozinho(a)"] == 2
    assert len(r["comentarios"]) == 1


ESQUEMA_V1_VENDAS = """
CREATE TABLE lojas (id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT NOT NULL, slug TEXT NOT NULL UNIQUE,
    pin_hash TEXT NOT NULL, pin_sal TEXT NOT NULL, whatsapp TEXT NOT NULL DEFAULT '',
    estoque_minimo_padrao INTEGER NOT NULL DEFAULT 3, criado_em TEXT NOT NULL);
CREATE TABLE produtos (id INTEGER PRIMARY KEY AUTOINCREMENT, loja_id INTEGER NOT NULL,
    nome TEXT NOT NULL, categoria TEXT NOT NULL DEFAULT '', preco_centavos INTEGER NOT NULL,
    estoque INTEGER NOT NULL DEFAULT 0, estoque_minimo INTEGER NOT NULL DEFAULT 3, foto BLOB, foto_mime TEXT,
    na_vitrine INTEGER NOT NULL DEFAULT 1, ativo INTEGER NOT NULL DEFAULT 1,
    criado_em TEXT NOT NULL, atualizado_em TEXT NOT NULL);
CREATE TABLE vendas (id INTEGER PRIMARY KEY AUTOINCREMENT, loja_id INTEGER NOT NULL REFERENCES lojas(id) ON DELETE CASCADE,
    data_hora TEXT NOT NULL, total_centavos INTEGER NOT NULL, forma_pagamento TEXT NOT NULL DEFAULT '',
    observacao TEXT NOT NULL DEFAULT '');
INSERT INTO lojas (nome, slug, pin_hash, pin_sal, criado_em) VALUES ('Antiga', 'antiga-0000', 'x', '00', '2026-11-01 10:00:00');
INSERT INTO produtos (loja_id, nome, categoria, preco_centavos, estoque, criado_em, atualizado_em)
    VALUES (1, 'Bolo antigo', 'Doces', 1500, 3, '2026-11-01 10:00:00', '2026-11-01 10:00:00');
INSERT INTO vendas (loja_id, data_hora, total_centavos, forma_pagamento) VALUES (1, '2026-11-01 10:00:00', 1000, 'Pix');
INSERT INTO vendas (loja_id, data_hora, total_centavos, forma_pagamento) VALUES (1, '2026-11-01 11:00:00', 500, 'Fiado');
"""


def test_migracao_banco_antigo(tmp_path):
    """Banco da 1ª versão ganha as colunas novas sem perder vendas nem produtos."""
    caminho = str(tmp_path / "antigo.db")
    with sqlite3.connect(caminho) as con:
        con.executescript(ESQUEMA_V1_VENDAS)
    db.iniciar_banco(caminho)
    db.iniciar_banco(caminho)  # idempotente
    with sqlite3.connect(caminho) as con:
        linhas = con.execute("SELECT total_centavos, forma_pagamento, cliente, pago FROM vendas ORDER BY id").fetchall()
        cols_p = [r[1] for r in con.execute("PRAGMA table_info(produtos)")]
        cols_l = [r[1] for r in con.execute("PRAGMA table_info(lojas)")]
    assert linhas == [(1000, "Pix", "", 1), (500, "Fiado", "", 0)]
    r = db.resumo_periodo(1, datetime(2026, 11, 1).date(), datetime(2026, 11, 2).date(), caminho)
    assert r["total_centavos"] == 1500 and r["recebido_centavos"] == 1000 and r["a_receber_centavos"] == 500
    produto = db.listar_produtos(1, com_foto=False, caminho=caminho)[0]
    assert (produto["nome"], produto["preco_centavos"], produto["estoque"], produto["descricao"], produto["variacao"]) == (
        "Bolo antigo", 1500, 3, "", "")
    assert db.obter_loja(1, caminho)["tamanho_fonte"] == "grande"
    assert cols_p.count("descricao") == 1 and cols_p.count("variacao") == 1
    assert cols_l.count("tamanho_fonte") == 1


def test_fiado_cliente_e_graficos(banco):
    loja = db.criar_loja("Loja", "1111", caminho=banco)
    bolo = db.salvar_produto(loja["id"], "Bolo", "Doces", 1200, 10, 1, caminho=banco)
    suco = db.salvar_produto(loja["id"], "Suco", "", 600, 10, 1, caminho=banco)
    db.registrar_venda(loja["id"], {bolo: 1}, "Pix", caminho=banco, cliente="Ana")
    fiado = db.registrar_venda(loja["id"], {bolo: 1, suco: 2}, "Fiado", caminho=banco, cliente=" João ")
    hoje = datetime.now(db.FUSO).date()
    vendas = {v["id"]: v for v in db.listar_vendas(loja["id"], hoje, hoje + timedelta(days=1), banco)}
    assert vendas[fiado]["cliente"] == "João" and db.status_venda(vendas[fiado]) == "A RECEBER"
    r = db.resumo_periodo(loja["id"], hoje, hoje + timedelta(days=1), banco)
    assert (r["total_centavos"], r["recebido_centavos"], r["a_receber_centavos"]) == (3600, 1200, 2400)
    assert r["por_forma"] == [{"grupo": "Fiado", "total_centavos": 2400}, {"grupo": "Pix", "total_centavos": 1200}]
    assert r["por_categoria"] == [{"grupo": "Doces", "total_centavos": 2400}, {"grupo": "Sem categoria", "total_centavos": 1200}]
    db.marcar_venda_paga(loja["id"], fiado, caminho=banco)
    r = db.resumo_periodo(loja["id"], hoje, hoje + timedelta(days=1), banco)
    assert r["a_receber_centavos"] == 0 and r["recebido_centavos"] == 3600
    outra = db.criar_loja("Outra", "2222", caminho=banco)
    with pytest.raises(db.ErroValidacao):
        db.marcar_venda_paga(outra["id"], fiado, caminho=banco)  # não mexe em venda de outra loja
    assert {v["situacao"] for v in db.dados_backup(loja["id"], banco)["vendas"]} == {"pago"}


def test_texto_pedido_com_variacao():
    txt = db.texto_pedido_whatsapp("Doces da Ana", [{
        "nome": "Bolinha", "variacao": "P / vermelho",
        "descricao": "Bolinha de 5 cm, indicada para cães pequenos",
        "quantidade": 2, "preco_centavos": 990,
    }], cliente="Ana", rotulo_cliente="Nome")
    assert "• 2x Bolinha (P / vermelho) — R$ 19,80" in txt
    assert "Bolinha de 5 cm, indicada para cães pequenos" in txt
    assert txt.endswith("Nome: Ana")


def test_produto_fonte_e_restaurar_backup(banco):
    a = db.criar_loja("Doces da Ana", "1234", "(65) 99999-0000", caminho=banco)
    assert db.obter_loja(a["id"], banco)["tamanho_fonte"] == "grande"
    db.atualizar_loja(a["id"], "Doces da Ana", "(65) 99999-0000", 3, tamanho_fonte="extra", caminho=banco)
    db.atualizar_loja(a["id"], "Doces da Ana", "(65) 99999-0000", 2, caminho=banco)  # não mexe na letra
    assert db.obter_loja(a["id"], banco)["tamanho_fonte"] == "extra"
    assert db.obter_loja_por_slug(a["slug"], banco)["tamanho_fonte"] == "extra"
    with pytest.raises(db.ErroValidacao):
        db.atualizar_loja(a["id"], "Doces da Ana", "", 2, tamanho_fonte="gigante", caminho=banco)

    b = db.criar_loja("Pet da Rua", "9876", caminho=banco)
    desc = "Bolinha de 5 cm\nindicada para cães pequenos; macia"
    pid = db.salvar_produto(a["id"], "Bolinha", "Brinquedos", 990, 4, 1, descricao=desc,
                            variacao="P / vermelho", caminho=banco)
    db.salvar_produto(a["id"], "Bolinha", "Brinquedos", 1500, 2, 1, variacao="G / azul", caminho=banco)
    db.registrar_venda(a["id"], {pid: 2}, "Pix", caminho=banco, cliente="João")
    db.salvar_produto(b["id"], "Ração", "Pets", 2000, 3, 1, caminho=banco)
    with pytest.raises(db.ErroValidacao):
        db.salvar_produto(a["id"], "X", "", 100, 1, 0, descricao="a" * 501, caminho=banco)
    with pytest.raises(db.ErroValidacao):
        db.salvar_produto(a["id"], "X", "", 100, 1, 0, variacao="b" * 81, caminho=banco)

    por_var = {p["variacao"]: p for p in db.listar_produtos(a["id"], com_foto=False, caminho=banco)}
    assert por_var["P / vermelho"]["descricao"] == desc and por_var["P / vermelho"]["estoque"] == 2
    assert por_var["G / azul"]["estoque"] == 2 and por_var["G / azul"]["preco_centavos"] == 1500
    hoje = datetime.now(db.FUSO).date()
    venda = db.listar_vendas(a["id"], hoje, hoje + timedelta(days=1), banco)[0]
    assert venda["itens"][0]["nome_produto"] == "Bolinha (P / vermelho)"
    planilha = db.dados_backup(a["id"], banco)
    assert {p["variacao"] for p in planilha["produtos"]} == {"P / vermelho", "G / azul"}
    assert planilha["vendas"][0]["produto"] == "Bolinha (P / vermelho)"

    pacote = db.gerar_backup_zip(a["id"], banco)
    with zipfile.ZipFile(io.BytesIO(pacote)) as z:
        loja_csv = z.read("loja.csv").decode("utf-8-sig")
        nomes = set(z.namelist())
    assert nomes == {"loja.csv", "produtos.csv", "vendas.csv", "movimentos_estoque.csv"}
    assert "pin_hash" not in loja_csv and "pin_sal" not in loja_csv and "1234" not in loja_csv

    with pytest.raises(db.ErroValidacao, match="Nada foi alterado"):
        db.restaurar_backup(a["id"], pacote, substituir=False, caminho=banco)
    assert len(db.listar_produtos(a["id"], com_foto=False, caminho=banco)) == 2
    with pytest.raises(db.ErroValidacao, match="Nada foi alterado"):
        db.restaurar_backup(a["id"], b"isto nao e um backup", substituir=True, caminho=banco)
    assert [p["estoque"] for p in db.listar_produtos(a["id"], com_foto=False, caminho=banco) if p["variacao"] == "P / vermelho"] == [2]
    db.repor_estoque(a["id"], pid, 5, banco)
    db.restaurar_backup(a["id"], pacote, substituir=True, caminho=banco)
    assert [p["estoque"] for p in db.listar_produtos(a["id"], com_foto=False, caminho=banco) if p["variacao"] == "P / vermelho"] == [2]
    assert [(p["nome"], p["estoque"]) for p in db.listar_produtos(b["id"], com_foto=False, caminho=banco)] == [("Ração", 3)]

    c = db.criar_loja("Temporaria", "2222", caminho=banco)
    resultado = db.restaurar_backup(c["id"], pacote, caminho=banco)
    loja_c = db.obter_loja(c["id"], banco)
    assert loja_c["nome"] == "Doces da Ana" and loja_c["whatsapp"] == "5565999990000"
    assert loja_c["tamanho_fonte"] == "extra" and loja_c["slug"] != a["slug"]
    assert any("outra loja" in aviso for aviso in resultado["avisos"])
    restaurados = {p["variacao"]: p for p in db.listar_produtos(c["id"], com_foto=False, caminho=banco)}
    assert restaurados["P / vermelho"]["estoque"] == 2 and restaurados["P / vermelho"]["descricao"] == desc
    assert restaurados["G / azul"]["preco_centavos"] == 1500
    vendas_c = db.listar_vendas(c["id"], hoje, hoje + timedelta(days=1), banco)
    assert len(vendas_c) == 1 and vendas_c[0]["cliente"] == "João"
    assert vendas_c[0]["itens"][0]["nome_produto"] == "Bolinha (P / vermelho)"
    with sqlite3.connect(banco) as con:
        con.row_factory = sqlite3.Row
        item = con.execute(
            """SELECT p.variacao FROM itens_venda i JOIN produtos p ON p.id = i.produto_id
               JOIN vendas v ON v.id = i.venda_id WHERE v.loja_id = ?""", (c["id"],)).fetchone()
    assert item["variacao"] == "P / vermelho"
    movs = sorted((m["tipo"], m["quantidade"]) for m in db.dados_backup(c["id"], banco)["movimentos_estoque"])
    assert movs == sorted([("entrada", 4), ("saida_venda", -2), ("entrada", 2)])
    assert [(p["nome"], p["estoque"]) for p in db.listar_produtos(b["id"], com_foto=False, caminho=banco)] == [("Ração", 3)]
    assert db.listar_vendas(b["id"], hoje, hoje + timedelta(days=1), banco) == []

    csv_prod = (
        "nome;categoria;descricao;variacao;preco;estoque;estoque_minimo;na_vitrine\n"
        "Ração;Pets;Saco de 1 kg;;20,00;8;1;1\n"
        "Osso;Pets;;;5,00;1;0;1\n"
    ).encode()
    db.restaurar_backup(b["id"], csv_prod, caminho=banco)
    nomes_b = {p["nome"]: p for p in db.listar_produtos(b["id"], com_foto=False, caminho=banco)}
    assert nomes_b["Ração"]["estoque"] == 8 and nomes_b["Ração"]["descricao"] == "Saco de 1 kg"
    assert nomes_b["Osso"]["preco_centavos"] == 500

    with pytest.raises(db.ErroValidacao, match="Nada foi alterado"):
        db.restaurar_backup(b["id"], "nome;preco\nBolo;abc\n".encode(), substituir=True, caminho=banco)
    assert "Osso" in {p["nome"] for p in db.listar_produtos(b["id"], com_foto=False, caminho=banco)}
    vazia = db.criar_loja("Vazia", "3333", caminho=banco)
    with pytest.raises(db.ErroValidacao, match="nenhum produto"):
        db.restaurar_backup(b["id"], db.gerar_backup_zip(vazia["id"], banco), substituir=True, caminho=banco)
    assert "Ração" in {p["nome"] for p in db.listar_produtos(b["id"], com_foto=False, caminho=banco)}

    caminho2 = banco + "-slug"
    db.iniciar_banco(caminho2)
    solo = db.criar_loja("Solo", "4444", caminho=caminho2)
    livre = db.restaurar_backup(solo["id"], pacote, caminho=caminho2)
    assert db.obter_loja(solo["id"], caminho2)["slug"] == a["slug"]
    assert any("link da vitrine voltou" in aviso for aviso in livre["avisos"])


def test_backup_formato_antigo_e_zip_inseguro(banco):
    loja = db.criar_loja("Loja", "1111", caminho=banco)
    db.salvar_produto(loja["id"], "Bolo", "", 1000, 1, 0, caminho=banco)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../produtos.csv", "nome;preco\nX;10,00\n")
    with pytest.raises(db.ErroValidacao, match="Nada foi alterado"):
        db.restaurar_backup(loja["id"], buf.getvalue(), substituir=True, caminho=banco)
    assert [p["nome"] for p in db.listar_produtos(loja["id"], caminho=banco)] == ["Bolo"]

    antiga = io.BytesIO()
    with zipfile.ZipFile(antiga, "w") as z:
        z.writestr("produtos.csv", (
            "id;nome;categoria;preco;estoque;estoque_minimo;na_vitrine;criado_em;atualizado_em\n"
            "1;Bolo de pote;Doces;12,50;4;1;1;2026-11-01 10:00:00;2026-11-01 10:00:00\n"
        ))
        z.writestr("vendas.csv", (
            "venda_id;data_hora;forma_pagamento;cliente;situacao;produto;quantidade;preco_unit;subtotal;total_venda;observacao\n"
            "9;2026-11-01 11:00:00;Fiado;Ana;a receber;Bolo de pote;2;12,50;25,00;25,00;\n"
        ))
        z.writestr("movimentos_estoque.csv", (
            "data_hora;produto;tipo;quantidade;venda_id;observacao\n"
            "2026-11-01 10:00:00;Bolo de pote;entrada;4;;Estoque inicial\n"
            "2026-11-01 11:00:00;Bolo de pote;saida_venda;-2;9;Venda\n"
        ))
    nova = db.criar_loja("Nova", "2222", caminho=banco)
    db.restaurar_backup(nova["id"], antiga.getvalue(), caminho=banco)
    produto = db.listar_produtos(nova["id"], com_foto=False, caminho=banco)[0]
    assert (produto["nome"], produto["descricao"], produto["variacao"], produto["estoque"], produto["preco_centavos"]) == (
        "Bolo de pote", "", "", 4, 1250)
    vendas = db.listar_vendas(nova["id"], datetime(2026, 11, 1).date(), datetime(2026, 11, 2).date(), banco)
    assert len(vendas) == 1 and vendas[0]["cliente"] == "Ana" and db.status_venda(vendas[0]) == "A RECEBER"
    assert vendas[0]["itens"][0]["quantidade"] == 2
    assert [p["nome"] for p in db.listar_produtos(loja["id"], caminho=banco)] == ["Bolo"]
