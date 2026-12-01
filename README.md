# app-contaazul-notif

Põe na capa dos negócios do Bitrix24 a tag **Adimplente** (verde) ou **Inadimplente** (vermelha), com base nas parcelas a receber da Conta Azul.

## Regras

- **Inadimplente:** basta **uma** parcela vencida e não paga.
  - Parcela recebida ou renegociada não conta, porque a renegociada virou parcelas novas.
  - Parcela marcada como perdida conta.
- **Adimplente:** o cliente foi achado na Conta Azul (por parcela ou contrato) e não tem nada vencido.
- **Sem tag:** o cliente não foi achado na Conta Azul.
- **Onde aparece:** só nos negócios em andamento do funil **2.Development**.
- **Como o cliente é achado:** pelo CPF/CNPJ (do negócio ou do contato), pelo e-mail do contato ou pelo nome completo. O nome só vale se tiver nome e sobrenome. Um cliente cadastrado duas vezes na Conta Azul conta como um só e fica inadimplente se qualquer um dos dois cadastros estiver.
- **Quando muda:** a tag só muda quando a situação muda. Quando muda, entra um card "Financeiro: …" na timeline, com o motivo (quantas parcelas, quanto está em aberto, o vencimento mais antigo). Quando o negócio sai do Development, a tag sai.

A conferência roda **todo dia às 7h** (horário de Brasília), pelo cron da Vercel.

## Instalação (uma vez)

### 1. Projeto na Vercel

1. Importe este repositório como projeto novo.
2. Em **Storage**, crie um Redis (Upstash) e ligue-o ao projeto. Ele cria a variável `KV_URL` (ou `REDIS_URL`); o app aceita as duas.
3. Crie as variáveis de ambiente abaixo e publique de novo.

| Variável | O que é |
| --- | --- |
| `PORTAL_URL` | Endereço do Bitrix24, sem barra no fim (`https://<portal>.bitrix24.com.br`). |
| `BITRIX_CLIENT_ID`, `BITRIX_CLIENT_SECRET` | Código e chave do aplicativo local (passo 3). |
| `CONTAAZUL_CLIENT_ID`, `CONTAAZUL_CLIENT_SECRET` | Credenciais do aplicativo na Conta Azul (passo 2). |
| `CRON_SECRET` | Uma senha longa inventada por você. Protege as rotas, porque a resposta diz quem está inadimplente, e o cron da Vercel a envia sozinho. |
| `APP_URL` | (opcional) Endereço público do app. Sem ela, o app usa o domínio de produção da Vercel. |

O commit que dispara a publicação precisa ser do dono do projeto na Vercel. No plano Hobby, a Vercel bloqueia commits de outros autores.

### 2. Aplicativo na Conta Azul

1. No Portal do Desenvolvedor da Conta Azul (https://developers.contaazul.com), crie um aplicativo.
2. Use como URL de redirecionamento: `https://<app>.vercel.app/contaazul/callback`.
3. Copie o client_id e o client_secret para a Vercel.

### 3. Aplicativo local no Bitrix24

1. Em **Aplicativos → Recursos para desenvolvedores → Outro → Aplicativo local**, preencha:
   - **Caminho do manipulador** e **caminho de instalação inicial:** `https://<app>.vercel.app/bitrix`;
   - **Permissões:** `CRM (crm)`.
2. Salve e copie o **código** e a **chave** do aplicativo para `BITRIX_CLIENT_ID` e `BITRIX_CLIENT_SECRET`.
3. **Um administrador** abre o aplicativo uma vez.

A varredura roda com o acesso desse administrador. Quando outra pessoa abre o app, só vê a situação, e o acesso guardado não muda. Na instalação, o app também registra o tipo de atividade `ADIMPLENCIA` e as duas tags.

### 4. Conectar a Conta Azul

Abra `https://<app>.vercel.app/contaazul/conectar?chave=<CRON_SECRET>` e entre com o login de **administrador da Conta Azul**. O acesso fica guardado no Redis e se renova sozinho.

### 5. Tags no Bitrix (só se o passo 3 avisar que não conseguiu criá-las)

As tags valem para o portal todo e precisam de permissão de administrador. Se o app não conseguir criá-las, um administrador chama `crm.activity.badge.add` duas vezes:

- `{"code":"adimplente","title":"Financeiro","value":"Adimplente","type":"success"}`
- `{"code":"inadimplente","title":"Financeiro","value":"Inadimplente","type":"failure"}`

### 6. Primeira rodada

0. `https://<app>.vercel.app/contaazul/diagnostico?chave=<CRON_SECRET>` confere se cada API da Conta Azul responde. Veja em especial `pessoas`, de onde vem o CPF.
1. `https://<app>.vercel.app/adimplencia/varrer?chave=<CRON_SECRET>&simular=1` só calcula, sem mexer em card nenhum. Confira `achados_por` (CPF/CNPJ, e-mail, nome) e `sem_conta_azul`.
2. Sem `simular`, a rodada grava. Cada rodada grava até 400 tags; enquanto `pendentes` for maior que zero, rode de novo.

## Rotas

| Rota | Para quê |
| --- | --- |
| `/bitrix` | Instalação e tela do aplicativo dentro do Bitrix (situação da conexão e da última varredura). |
| `/contaazul/conectar`, `/contaazul/callback` | Conexão com a Conta Azul (OAuth 2.0). |
| `/contaazul/diagnostico` | Depois de conectar: uma chamada pequena a cada API da Conta Azul que a varredura usa, mostrando se responde e os **nomes** dos campos (nunca os valores). |
| `/adimplencia/varrer` | A varredura. Opções: `&simular=1` (só calcula), `&negocio=<ID>` (um negócio só, com o texto que iria para o card), `&atualizar=1` (relê a Conta Azul mesmo com a foto recente). |
| `/adimplencia/log` | As últimas 30 varreduras, só com contagens. |

Todas, menos `/bitrix` e o callback, pedem `?chave=<CRON_SECRET>`.

## Limites conhecidos

- **Limite de chamadas da Conta Azul:** são 50 por minuto, então o app espera 1,25 s entre uma chamada e outra. A leitura da Conta Azul fica guardada por 6 h; rodar de novo no mesmo dia não relê tudo.
- **CPF dos clientes:** vem da API de pessoas (`/v1/pessoas`), que não aparece na documentação pública. Se ela recusar, o casamento fica só pelo nome e o resumo da varredura mostra o motivo em `conta_azul.pessoas`.
- **Tempo máximo:** a função tem até 300 s (`vercel.json`).

## Testes

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Os testes usam Bitrix, Conta Azul e Redis falsos e não precisam de nenhuma variável de ambiente.
