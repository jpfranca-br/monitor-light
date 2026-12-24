# monitor-light

## TL;DR

Detecta cada queda de luz em casa, abre o chamado no site da Light (Rio de Janeiro) e guarda um dossiê com as provas. Precisa só de aparelhos da rede local; com um medidor de energia no Home Assistant, a prova fica mais forte.

```bash
git clone https://github.com/jpfranca-br/monitor-light.git && cd monitor-light
bash instalar.sh                    # pergunta os dados, testa o site sem registrar e pergunta se ativa o modo real
bash iniciar.sh                     # monitora; deixe rodando
bash servico.sh                     # ou: roda sempre, iniciando com o computador
.venv/bin/python app.py relatorio   # gera o PDF com as quedas
```

Projeto pessoal, sem vínculo com a Light. Use só para a sua própria unidade consumidora e só quando realmente faltar luz: cada registro pode mobilizar uma equipe.

## O que você precisa

- Ubuntu ou Debian de 64 bits (serve WSL ou Raspberry Pi), com o computador e a internet ligados durante a queda, de preferência num nobreak.
- Pelo menos dois aparelhos na tomada, com IP fixo e uma porta aberta (por exemplo, um ESPHome na porta 6053).
- Modem e roteador no nobreak.
- Opcional, mas recomendado: Home Assistant com um medidor que informe a tensão, e um token de acesso de longa duração.

## Como decide que faltou luz

As condições precisam valer por 30 segundos:

1. Todos os aparelhos sem nobreak pararam de responder.
2. A rede continua de pé: o roteador responde ou, se você não informar um IP, a internet funciona.
3. Com medidor: ele não enviou tensão normal nesse intervalo. Se o Home Assistant também caiu, isso fica anotado no dossiê.

| Configuração | Risco de chamado falso |
|---|---|
| Aparelhos + rede + medidor | Muito baixo |
| Aparelhos + rede, com um aparelho ligado por cabo | Baixo |
| Só aparelhos no Wi-Fi + rede | Maior: um ponto de acesso travado parece falta de luz |

Sem o Home Assistant, você também perde as leituras no dossiê e o aviso no celular.

## O que faz em cada queda

- Preenche o formulário e lê os campos de volta. Se algo não bater com o `.env`, para sem registrar.
- Confere de novo se ainda falta luz antes de clicar em **Registrar**. Se ela já voltou, guarda a queda sem abrir chamado.
- Informa no campo "Quer dizer algo mais?" quantas vezes já faltou luz no dia e na semana.
- Clica uma única vez por queda. Se não vir a confirmação, avisa e não repete.
- Manda o protocolo para o celular, se houver Home Assistant. Se ele estiver fora do ar, guarda o aviso e envia quando voltar, com a hora original, por até 24 horas.

## Comandos

Rode com `.venv/bin/python app.py <comando>`:

| Comando | O que faz |
|---|---|
| *(nenhum)* | Monitora continuamente |
| `configurar` | Pergunta os dados e cria o `.env` |
| `diagnostico` | Mostra o que responde agora |
| `testar-site` | Percorre o site e para antes de registrar |
| `modo real` / `modo teste` | Liga ou desliga a abertura de chamados |
| `listar` | Mostra o histórico de quedas, com protocolo e total por dia |
| `corrigir` | Acerta o fim de quedas em que o monitor também parou, antes do lacre |
| `relatorio` | Gera PDF e HTML em `relatorios/` |
| `verificar` | Aponta arquivos alterados depois do lacre |
| `importar` | Inclui quedas antigas de um `historico.csv`, no formato de `historico.exemplo.csv` |

## O dossiê

Uma pasta por queda em `dados/`, com a data e a hora de início:

| Arquivo | Conteúdo |
|---|---|
| `queda.json` | Início, fim, duração, como foi detectada, protocolo e hora do servidor da Light |
| `home_assistant.json` | Leituras brutas, de 10 min antes a 10 min depois (com Home Assistant) |
| `tela_1_antes_de_registrar.png`, `tela_2_protocolo.png` | Imagens do site |
| `pagina_protocolo.html` | Página do protocolo |
| `lacre.json` | SHA-256 de cada arquivo, ligado ao dossiê anterior |

O lacre mostra que o arquivo não mudou desde então. Ele não prova sozinho que a medição está certa.

**`.env`, `dados/`, `relatorios/` e `historico.csv` têm dados pessoais** e estão no `.gitignore`. Guarde uma cópia deles em lugar privado.

## Mudar de computador

1. No antigo, pare o monitor depois do aviso "Dossiê da queda pronto".
2. No novo, clone o projeto e copie do antigo o `.env`, a pasta `dados/` e, se houver, o `historico.csv`. Não copie a `.venv`.
3. No novo, rode `bash instalar.sh` (Enter mantém os dados), `.venv/bin/python app.py verificar` e `bash servico.sh`.

## Docker

```bash
cp env.example .env && nano .env && chmod 600 .env
docker compose build
docker compose run --rm monitor-light python app.py testar-site
docker compose up -d
```

Não rode em dois computadores ao mesmo tempo: cada queda viraria dois chamados.

## Limites

- O site da Light pode mudar. Nesse caso o script para, salva a imagem do erro e avisa.
- Se o site pedir CAPTCHA, o script para.
- Só foi mapeado o caminho em que a falta de luz **não** é somente no seu imóvel.

## Licença

[MIT](LICENSE)
