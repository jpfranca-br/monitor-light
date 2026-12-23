#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv libatomic1
python3 -m venv .venv
.venv/bin/pip install -q playwright requests
.venv/bin/playwright install --with-deps chromium
echo; .venv/bin/python app.py configurar
echo; echo "=== O que responde agora ==="
.venv/bin/python app.py diagnostico
echo; echo "=== Teste no site da Light: para antes de registrar ==="
.venv/bin/python app.py testar-site
echo; read -rp "Abrir chamado de verdade na Light a cada queda? (s/n) " r
if [ "$r" = s ] || [ "$r" = S ]; then .venv/bin/python app.py modo real; else .venv/bin/python app.py modo teste; fi
echo; echo "Pronto. Para rodar nesta janela: bash iniciar.sh"
echo "Para rodar sempre, iniciando com o computador: bash servico.sh"
