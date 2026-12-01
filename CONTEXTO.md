# Contexto para continuar o app-contaazul-notif

Estado em 01/12/2026. O código está pronto e no ar, mas nunca rodou contra a Conta Azul nem gravou nada no Bitrix. Este arquivo diz o que foi feito, o que falta e o que não foi conferido. O passo a passo de instalação está no [README.md](README.md).

## O pedido

Uma tag na capa do card do Bitrix dizendo se o cliente está **adimplente** ou **inadimplente**, com base na Conta Azul. Regras decididas:

- **Inadimplente:** basta **uma** parcela vencida e não paga.
  - Parcela `RECEBIDO` ou `RENEGOCIADO` não conta, porque a renegociada virou parcelas novas.
  - `PERDIDO` conta. Essa escolha fui eu que fiz e vale confirmar com o financeiro (ver "Em aberto").
- **Adimplente:** o cliente foi achado na Conta Azul, por parcela ou contrato, e não tem nada vencido.
- **Sem tag:** o cliente não foi achado na Conta Azul.
- **Onde:** só nos negócios **em andamento** do funil **2.Development** (`CATEGORY_ID` 1).

## O que está pronto

- **No ar:** https://app-contaazul-notif.vercel.app, publicado pelo `main` deste repositório.
  - As rotas respondem.
  - `CRON_SECRET` está configurada na Vercel, que é onde a chave fica guardada.
  - Não conferi se o Redis está ligado; a tela do app no Bitrix mostra isso depois da instalação.
- **Código e testes:** `app.py` (Flask, tudo num arquivo) e 15 testes em `tests/` com Bitrix, Conta Azul e Redis falsos. Todos passam.
- **Rotina diária:** cron da Vercel às 10:00 UTC, que é 7h de Brasília (`vercel.json`).

**Ainda não existe:** o aplicativo local no Bitrix, o aplicativo na Conta Azul, as variáveis `BITRIX_*` e `CONTAAZUL_*`, as tags no portal e nenhuma varredura real.

## O que falta, em ordem

1. **Conta Azul:**
   - crie o aplicativo no portal de desenvolvedores com o retorno `https://app-contaazul-notif.vercel.app/contaazul/callback`;
   - cadastre `CONTAAZUL_CLIENT_ID` e `CONTAAZUL_CLIENT_SECRET` na Vercel.
2. **Bitrix:**
   - crie um aplicativo local com o manipulador e a instalação em `https://app-contaazul-notif.vercel.app/bitrix`, e a permissão `crm`;
   - cadastre o código e a chave do aplicativo como `BITRIX_CLIENT_ID` e `BITRIX_CLIENT_SECRET`;
   - confira se `PORTAL_URL` e `APP_URL` já estão na Vercel.
3. **Publicar de novo:** a Vercel só lê variáveis novas numa publicação nova. Use um commit novo ou o Redeploy (ver "Vercel" abaixo, sobre o autor do commit).
4. **Instalar no Bitrix:** um **administrador** abre o app no Bitrix. A tela mostra se o acesso foi guardado e avisa se o app não conseguiu criar as tags.
   - Nesse caso, um administrador cria as tags com `crm.activity.badge.add`; o JSON está no README.
5. **Conectar a Conta Azul:** abra `/contaazul/conectar?chave=<CRON_SECRET>` e entre com o login de administrador da Conta Azul.
6. **Diagnóstico:** abra `/contaazul/diagnostico?chave=<CRON_SECRET>`. Ele mostra se cada API responde e os **nomes** dos campos, nunca os valores. Confira três coisas:
   - **`pessoas`:** é de onde vem o CPF/CNPJ e o e-mail do cliente. Se responder com nomes de campo diferentes de `documento`/`cpf`/`cnpj`/`email`, ajuste `_ca_pessoas()`. Se der erro, o casamento fica só pelo nome; funciona, mas acha menos clientes.
   - **`contas_a_receber_periodo_longo`:** se der erro 400, o app já pede de ano em ano sozinho.
   - **Formato do item de contas a receber:** a varredura lê `cliente.id`, `cliente.nome`, `data_vencimento`, `status_traduzido` (ou `status`), `nao_pago`, `total` e `pago`.
7. **Simulação:** `/adimplencia/varrer?chave=...&simular=1` não grava nada. Confira:
   - `achados_por` (CPF/CNPJ, e-mail, nome) e `sem_conta_azul`;
   - alguns negócios com `&negocio=<ID>&simular=1`, que devolve o texto que iria para o card.
8. **Primeira gravação num negócio só:** `/adimplencia/varrer?chave=...&negocio=<ID>`, sem `simular`. Abra o card e confira a tag na capa e o card "Financeiro: …" na timeline.
   - Isto **nunca foi testado no portal real**: a tag é criada por `crm.activity.configurable.add` dentro de um `batch`. O app-bitrix-lead cria a mesma coisa com chamada direta, que já funciona; em lote ainda não foi provado.
   - Se falhar, o erro volta em `erros` na resposta.
9. **Rodada completa:** `/adimplencia/varrer?chave=...`. Cada rodada grava até 400 tags; repita enquanto `pendentes` for maior que zero. No primeiro dia devem ser cerca de mil.
10. **Acompanhar:** daí em diante o cron roda sozinho. As últimas 30 rodadas ficam em `/adimplencia/log?chave=...`, só com contagens.

## Como funciona (onde mexer no `app.py`)

- **`varrer()`** é a varredura inteira:
  1. a foto da Conta Azul (`foto_conta_azul`, guardada 6 h no Redis) e as pessoas (`_ca_pessoas`, guardadas 7 dias);
  2. os negócios do Development e os contatos, lidos em lote;
  3. as tags que já estão nos cards (`_tags_atuais`);
  4. o casamento de cada negócio (`_casar`);
  5. a decisão e a gravação em lote, até `ESCRITAS_POR_RODADA`.
- **Casamento:** CPF/CNPJ do negócio (`UF_CRM_1709728855977`) ou do contato (`UF_CRM_1616509553`), depois e-mail do contato, depois nome completo.
  - O nome só vale com nome e sobrenome.
  - Um cliente cadastrado duas vezes na Conta Azul conta como um só e fica inadimplente se qualquer cadastro estiver.
- **Só mexe quando muda:** quem já tem a tag certa fica como está. Quando a situação muda, a tag antiga é concluída e entra uma nova.
- **Quem saiu do Development:** a chave `adimplencia:marcados` no Redis guarda os negócios com tag, para tirar a tag de quem saiu do funil.
- **Rotas:** estão no README. Todas, menos `/bitrix` e o callback, exigem `?chave=<CRON_SECRET>` (ou o cabeçalho `Authorization: Bearer`, que o cron da Vercel manda sozinho), porque a resposta diz quem está inadimplente.

## Decisões e armadilhas que custaram tempo

- **Repositório separado do app-bitrix-lead:**
  - aquele app atende robôs de lead em produção;
  - ele usa a configuração antiga da Vercel, que limita o tempo de execução;
  - assim as credenciais financeiras ficam à parte.
- **Aplicativo local, não webhook:** a tag da capa é uma atividade configurável, e o Bitrix só deixa um aplicativo criar essas atividades.
  - O tipo de atividade é próprio, `ADIMPLENCIA`. A limpeza de tags do app-bitrix-lead conclui só as atividades do tipo dele (`LEAD_SCORE`) e não alcança estas.
  - As tags (`adimplente`, `inadimplente`) valem para o portal todo.
- **Só o acesso de administrador é guardado:** `/bitrix` só guarda o acesso de quem é administrador (`user.admin`). Se qualquer pessoa que abrisse o app trocasse o acesso, a varredura rodaria com as permissões dela.
- **Vercel:**
  - **Não use rewrite.** A Vercel reconhece o Flask em `app.py` e manda todas as requisições para ele. A primeira versão tinha `"/(.*)" → "/api/index"`, e o Flask recebia o caminho `/api/index`: todas as rotas davam 404.
  - **Tempo máximo:** o `maxDuration` (300 s) fica em `functions` com a chave `app.py`.
  - **Cron:** no plano Hobby, só roda uma vez por dia.
  - **Autor do commit:** o projeto é Hobby e não aceita colaboradores, então a publicação é bloqueada se o autor do commit não for a conta dona do projeto. Configure o e-mail de autor do git com o dessa conta, ou faça o merge pelo GitHub logado nela.
- **Busca das tags:** procurar as atividades no portal inteiro levou 30 s. Filtrando pelos negócios, 25 por comando em lote, leva menos de 1 s.
- **Limite da Conta Azul:** 50 chamadas por minuto. O app espera 1,25 s entre chamadas e repete com espera se receber 429.
- **Endereços de login da Conta Azul:** `auth.contaazul.com/login` e `/oauth2/token`, com escopo `openid profile aws.cognito.signin.user.admin`. Vieram de um resumo de terceiros, porque a documentação oficial não mostra isso sem login.
  - Se a conexão falhar, dá para trocar sem mexer no código, pelas variáveis `CONTAAZUL_AUTH_URL`, `CONTAAZUL_TOKEN_URL` e `CONTAAZUL_API_URL`.
- **Tabela do CRM "Controle Financeiro" (1072):** tem as colunas "Atrasado até 30 dias" e "Inadimplente +30 dias", mas **não serve de fonte**:
  - parou de sincronizar em 01/09/2026;
  - tem só 9 clientes;
  - nenhum item está ligado a negócio.
- **Repositório público:** nada de senha, token, endereço do portal ou dado de cliente no código. O `.env` está no `.gitignore`.

## Números do portal em 01/12/2026 (só leitura)

- Cerca de 1.330 negócios em andamento no 2.Development; quase todos têm contato.
- Cerca de 1.020 têm CPF (no negócio ou no contato) e cerca de 1.310 têm e-mail no contato.
- A leitura do lado do Bitrix leva uns 7 s. O que pesa é a primeira leitura da Conta Azul.

## Em aberto

- **`PERDIDO`:** confirmar com o financeiro se parcela perdida conta como inadimplência (hoje conta) e se deve haver tolerância de alguns dias antes de marcar.
- **Contratos inativos:** hoje qualquer contrato, ativo ou não, faz o cliente contar como "achado". Isso só decide entre "Adimplente" e "sem tag".
- **Tag na hora:** a tag aparece até a manhã seguinte. Se quiserem que apareça assim que o negócio entra no Development, dá para criar uma rota para um robô "Webhook" da etapa que chame a varredura com `&negocio={{ID}}`; ela já existe como parâmetro.

## Testes e convenções

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

- Mudou uma regra, mude o teste junto.
- Comentários, textos e mensagens de commit são em português. Os comentários explicam **por quê**, de preferência ligados ao problema que motivou a decisão.
