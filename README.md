# Vitrine & Caixa — Python + Streamlit + SQLite

Aplicativo web para pequenos empreendedores controlarem **produtos, estoque e vendas** e receberem
**pedidos pelo WhatsApp**. Desenvolvido por **Rafael Maria Iamin** (Ciência da Computação — Anhanguera / Unic Cuiabá)
no **Projeto de Extensão III**, para os empreendedores da **Associação Comunitária do Bairro Parque da Liberdade
(Cuiabá/MT)**.

## Funcionalidades

| Tela | O que faz |
|---|---|
| **Entrar / Criar minha loja** | Cada empreendedor cria a sua loja com um **PIN de 4 números**. O PIN é guardado só como hash (PBKDF2‑SHA256 com sal). Cada loja vê apenas os próprios dados. |
| **Vendas** (painel inicial) | Abas **DIA / MÊS** com seletor de datas em “chips”, cartões de **faturamento bruto, recebido, a receber (fiado) e ticket médio**, lista de vendas com cliente e etiquetas coloridas (forma de pagamento e **PAGO / A RECEBER**), menu ⋮ para **marcar fiado como pago** ou **cancelar** a venda (o estoque volta), **mais vendidos**, gráfico por hora/dia e **gráficos de rosca** por produto, categoria e forma de pagamento. Botão flutuante **+ NOVA VENDA**. |
| **Nova venda (caixa)** | Catálogo com foto, preço e estoque. Escolhe as quantidades, informa cliente (opcional) e forma de pagamento, **registra a venda** (baixa o estoque automaticamente) ou envia o resumo pelo WhatsApp. Mostra **alerta de estoque baixo**. |
| **Estoque e cadastros** | Cadastrar, **editar**, **repor estoque** e **excluir** produtos (nome, **descrição**, **variação** — tamanho, cor, sabor —, categoria, preço, estoque, alerta de estoque mínimo, foto opcional, mostrar ou não na vitrine), com resumo do estoque. A variação e um resumo da descrição aparecem no cartão, no pedido do WhatsApp e na planilha. |
| **Opções** | Nome do negócio, **WhatsApp** que recebe pedidos, estoque mínimo padrão, **tamanho da letra** (Padrão, Grande ou Extra grande, gravado na loja e usado também na vitrine), **link público da vitrine**, **backup em CSV** e **restauração desse backup** e troca de PIN. |
| **Vitrine do cliente** (`?loja=codigo`) | Link que o empreendedor manda aos clientes: eles montam o pedido e enviam para o WhatsApp da loja (`wa.me`). Não precisa de PIN. |
| **★ Avaliar** (`?pagina=avaliar`) | Questionário de validação (as mesmas 16 perguntas do questionário impresso). Não precisa de PIN; as respostas são gravadas no SQLite. |
| **📋 Pesquisador** | Resumo das avaliações (nº de respostas, médias de facilidade e utilidade, contagem de cada resposta, tarefas, comentários) e **exportação CSV**, com aviso para baixar o arquivo logo após cada resposta. Protegido pela senha `ADMIN_SENHA`. |

## Visual

Interface no estilo painel: fundo claro, **barra lateral** com logo e menu (Vendas, Nova venda, Estoque e cadastros,
Opções, Avaliar, Sair), cor principal **roxo/magenta** (`#9b1fe8` / `#c026d3`) com botões de destaque **verdes**, cartões
brancos arredondados com sombra suave e fonte **Poppins**. A letra padrão é **Grande** (20px); em **Opções** dá para escolher Padrão (18px) ou Extra grande (24px). A escolha fica salva na loja e vale também na vitrine do cliente. No celular a barra lateral dá lugar a um menu de ícones no topo.
Gráficos feitos com **Plotly**.

## Estrutura

```
app.py              interface (Streamlit)
db.py               banco de dados (sqlite3) e regras de negócio
tests/test_db.py    testes automáticos (pytest)
requirements.txt    dependências
.streamlit/config.toml               tema (cores roxo/magenta, fonte Poppins) e configurações
.streamlit/secrets.toml.example      modelo da senha do painel do pesquisador
```

Tabelas do SQLite: `lojas`, `produtos`, `vendas`, `itens_venda`, `movimentos_estoque`, `avaliacoes`.
Na versão 2 a tabela `vendas` ganhou as colunas `cliente` (texto, padrão vazio) e `pago` (1 = pago, 0 = fiado a receber).
Nesta versão, `produtos` ganhou `descricao` e `variacao` (texto, padrão vazio) e `lojas` ganhou `tamanho_fonte`
(`padrao`, `grande` ou `extra`; o padrão novo é `grande`).
Bancos antigos são atualizados sozinhos ao abrir o app (`ALTER TABLE ... ADD COLUMN`, sem perder dados;
vendas antigas em “Fiado” ficam como a receber).
Valores em dinheiro são guardados em **centavos** (inteiros); todas as consultas usam **parâmetros** (`?`),
o que evita injeção de SQL; cada venda é gravada numa **transação** (venda, itens e baixa de estoque juntos).
O arquivo `vitrine_caixa.db` é criado sozinho na primeira execução.

## Como rodar no computador

Requisitos: Python 3.10 ou mais novo.

```bash
cd extensao_streamlit
python -m venv .venv
# Windows: .venv\Scripts\activate      Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
streamlit run app.py
```

O navegador abre em `http://localhost:8501`. Para testar no celular na mesma rede Wi‑Fi, use o endereço
“Network URL” que aparece no terminal.

Para ativar o **Painel do pesquisador**, copie `.streamlit/secrets.toml.example` para `.streamlit/secrets.toml`
e defina `ADMIN_SENHA` (ou rode com a variável de ambiente `ADMIN_SENHA=...`).

Testes automáticos: `pip install pytest` e `python -m pytest -q`.

## Como publicar no Streamlit Community Cloud (gratuito)

1. Crie um repositório no **GitHub** (pode ser público) e envie estes arquivos
   (o `.gitignore` já impede enviar o banco `.db` e o `secrets.toml`).
2. Entre em **https://share.streamlit.io** com a conta do GitHub e clique em **Create app**.
3. Escolha o repositório, a branch `main` e o arquivo principal **`app.py`**.
4. Em **Advanced settings → Secrets**, cole:
   ```toml
   ADMIN_SENHA = "uma-senha-forte"
   ```
5. Clique em **Deploy**. O endereço fica parecido com `https://vitrine-caixa.streamlit.app`.
6. Links para divulgar:
   - app para os empreendedores: `https://SEU-APP.streamlit.app`
   - questionário de avaliação: `https://SEU-APP.streamlit.app/?pagina=avaliar`
   - vitrine de cada loja: aparece em **Opções** de cada loja.

### Atenção: onde ficam os dados

No Streamlit Community Cloud o SQLite fica no disco do servidor, que **não é permanente**: quando o app é
reiniciado, atualizado (novo commit) ou “acorda” depois de dias sem uso, o banco pode voltar vazio.
Por isso:

- **Depois de cada resposta, baixe o CSV das avaliações** no Painel do pesquisador (o aviso fica no topo do painel).
- Oriente os empreendedores a usar **Opções → Backup completo (.zip)** com frequência. O zip traz os dados da
  loja (nome, WhatsApp e link da vitrine — **sem o PIN**), os produtos (com descrição e variação), as vendas
  e os movimentos de estoque.
- Se os dados sumirem, a pessoa **cria a loja de novo com um PIN novo** e usa **Opções → Restaurar backup**.
  O arquivo é conferido antes de gravar. Se a loja já tiver dados, nada é apagado até ela marcar a confirmação.
  A restauração mexe só na loja em que a pessoa entrou. Fotos não voltam, porque a planilha não as guarda.
- Um CSV só de produtos **atualiza** os produtos de mesmo nome e **não apaga** vendas nem o que ficou de fora.
- **Próximo passo (não entra neste ajuste):** gravar os dados num banco hospedado, como PostgreSQL (por exemplo
  no Neon), com a URL nos Secrets. Aí produtos, vendas e avaliações sobrevivem aos reinícios sem depender de
  backup manual. Enquanto o app usar SQLite neste servidor gratuito, o backup continua necessário.

## Privacidade

- O questionário é anônimo e voluntário; pede consentimento antes de gravar.
- O PIN nunca é guardado em texto; só o hash.
- Os dados de cada loja só aparecem para quem tem o PIN, exceto a vitrine pública (produtos marcados
  como “Mostrar na vitrine”).

Licença: MIT (veja LICENSE)
