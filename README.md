# robo-boletos-pessoais

Lê os boletos da label `BOLETOS` do Gmail, envia ao Telegram com um botão para marcar como pago e mantém um resumo mensal fixado. Roda de graça no GitHub Actions.

| Conta | Chat | Quando é enviada |
|---|---|---|
| Bess Tecidos | Mãe | na primeira execução após o e-mail chegar |
| Algar, Cemig | Mãe | a partir do dia 17, ou antes se vencer em até 2 dias |
| Copasa | Willian | a partir do dia 17, ou antes se vencer em até 2 dias |
| Não identificados, origem não comprovada, falhas | Willian | na hora |

## Modos

O cron roda `novos` às 02:15, 08:15, 14:15 e 20:15 (Brasília). Para rodar à mão: **Actions → Enviar boletos → Run workflow**.

- **`novos`**: rotina completa. Lê os cliques, envia o que já pode sair, lembra dos vencimentos (véspera e dia) e manda o resumo nos dias 17 e 20. Contas mensais, lembretes e resumos só saem a partir das 8h.
- **`ultimos`**: reenvia o boleto mais recente de cada fornecedor, sem esperar o dia 17. O que já está pago continua pago, e os códigos de pagamento dele não são reenviados.
- **`seed`**: marca os e-mails atuais como vistos, sem enviar nada. Mantém o histórico de status e as contas que ainda aguardam envio.
- **`sync`**: só lê os cliques e atualiza legendas e resumos.
- **`resumo`**: envia e fixa agora o resumo do mês.

## O botão demora a responder

Não há servidor ligado: os cliques são lidos a cada execução. Por isso, a legenda pode levar cerca de 6 horas para mudar, e o Telegram não mostra confirmação no momento do clique. Para atualizar na hora, rode o modo `sync`.

O Telegram guarda os cliques por 24 horas. Se o robô ficar parado mais do que isso, clique de novo.

Em grupos onde o bot é administrador, a reação ✅ também marca como pago. Ela não faz parte das reações padrão do Telegram, então o botão é o caminho normal.

## Configuração

**Secrets obrigatórios:** `GMAIL_USER`, `GMAIL_APP_PASSWORD`, `CEMIG_PDF_PASS`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_WILLIAN` e `TELEGRAM_CHAT_MAE`. O `TELEGRAM_CHAT_ID` substitui qualquer um dos dois chats que faltar.

**Secrets opcionais:** `TELEGRAM_CHAT_XML`, `ENCAMINHADORES`, `DOMINIOS_CEMIG` e `DOMINIOS_BESS`.

**Variáveis opcionais** (Settings → Secrets and variables → Actions → Variables):

| Variável | Padrão | Efeito |
|---|---|---|
| `DIA_ENVIO_MENSAIS` | `17` | dia a partir do qual as contas mensais são enviadas |
| `DIAS_RESUMO` | `17,20` | o primeiro dia manda o resumo completo; os demais, só o que falta resolver |
| `ANTECEDENCIA_MINIMA_DIAS` | `2` | envia antes se faltar esse número de dias para vencer |
| `PERCENTUAL_ANOMALIA` | `25` | avisa se o valor passar da média recente nessa porcentagem |
| `TELEGRAM_ALLOWED_USER_IDS` | vazio | ids de quem pode marcar como pago; vazio = qualquer membro dos chats |

## Limites

- Se o vencimento não for identificado, a conta mensal espera o dia 17.
- "Não identificado" significa que o dado não aparece com clareza no PDF nem no e-mail. O robô não deduz.

## Privacidade

O `state.json` guarda só metadados: hashes, fornecedor, número da NF, datas, valor, status e ids do Telegram. Pix, linha digitável, CPF, endereço, e-mail e nomes nunca são gravados. Mesmo assim, mantenha o repositório privado.

## Testes

```
pip install -r requirements.txt pytest
pytest
```
