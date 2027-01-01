# robo-boletos-pessoais

Automação pessoal em Python (Gmail IMAP → PDF/Pix → Telegram) via GitHub Actions.

## Comandos (sempre modo curto)
- Testes: `pytest -q`
- Lint: `ruff check .`
- Formatação: `ruff format --check .`

## Regras inegociáveis
- Solução mais simples possível. Não criar abstrações, classes ou módulos extras sem eu pedir.
- Nunca gravar no `state.json` nem em logs: Pix, linha digitável, CPF/CNPJ, e-mail, endereço ou tokens.
- Nunca interpolar `${{ secrets.* }}` ou `${{ inputs.* }}` direto em `run:` no YAML; usar sempre `env:`.
- Manter validações: CRC-16 + tag 59 do Pix, conta Itaú 4459 / 03755-4 (Bess), descriptografia Cemig em memória (`pikepdf`), `Authentication-Results` em e-mails encaminhados, truncamento antes do HTML (1024 chars).
- Mudou código, rode `ruff check .` e `pytest -q` antes de terminar.
- Edições mínimas: não refatore código fora do escopo pedido.
