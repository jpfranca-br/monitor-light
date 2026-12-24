"""Monitor de quedas de luz: detecta, registra na Light e guarda um dossiê por queda.

Comandos:
  python app.py                 monitora continuamente
  python app.py importar        cria dossiês das quedas do historico.csv
  python app.py testar-site     percorre o site da Light e para antes de "Registrar"
  python app.py configurar      pergunta seus dados e cria o .env
  python app.py diagnostico     mostra quais aparelhos e serviços respondem agora
  python app.py modo real       passa a abrir chamados (ou: modo teste)
  python app.py listar          mostra o histórico de quedas e o total por dia
  python app.py corrigir        acerta o fim de quedas em que o monitor também parou
  python app.py relatorio       gera um relatório em PDF e HTML na pasta relatorios
  python app.py verificar       confere se algum arquivo dos dossiês foi alterado
"""
import base64, csv, datetime as dt, hashlib, html, json, os, re, socket, sys, threading, time
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

os.environ.setdefault("TZ", "America/Sao_Paulo")      # a Light atende só o Rio de Janeiro
if hasattr(time, "tzset"):
    time.tzset()
AQUI = Path(__file__).resolve().parent
ENV = AQUI / ".env"


def ler_env():
    if ENV.exists():
        for linha in ENV.read_text("utf-8").splitlines():
            if "=" in linha and not linha.lstrip().startswith("#"):
                k, v = linha.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


ler_env()
E = os.environ.get
DADOS = Path(E("DADOS") or AQUI / "dados")
HA_URL = E("HA_URL", "").rstrip("/")
HA_TOKEN = E("HA_TOKEN", "")
NOTIFY = E("HA_NOTIFY", "")
FASES = [s.strip() for s in E("MEDIDOR_TENSAO", "").split(",") if s.strip()]
EXTRAS = [s.strip() for s in E("ENTIDADES_PROVA", "").split(",") if s.strip()]
SEM_NOBREAK = [s.strip() for s in E("APARELHOS_SEM_NOBREAK", "").split(",") if s.strip()]
COM_NOBREAK = [s.strip() for s in E("APARELHOS_COM_NOBREAK", "").split(",") if s.strip()]
INTERNET = [s.strip() for s in E("TESTE_INTERNET", "1.1.1.1:443,8.8.8.8:443").split(",") if s.strip()]
TEM_HA = bool(HA_URL and HA_TOKEN)
CONFIRMAR_S = int(E("CONFIRMAR_SEGUNDOS", "30"))
MAX_DIA = int(E("MAX_REGISTROS_DIA", "20"))
MODO = E("MODO", "teste").lower()
ESPERA_AVISOS = int(E("ESPERA_AVISOS_SEGUNDOS", "30"))
MARGEM = int(E("MARGEM_PROVAS_SEGUNDOS", "600"))
TENSAO_MIN = float(E("TENSAO_MINIMA", "50"))
SITE = E("LIGHT_URL", "https://agenciavirtual.light.com.br/AGV_Falta_de_Luz_VW/MainFlow.FaltaDeLuzAreaNaoLogada.aspx")
CHROME = E("CHROME_PATH") or None
trava = threading.RLock()


def agora():
    return dt.datetime.now().astimezone()


def log(*a):
    print(agora().isoformat(timespec="seconds"), *a, flush=True)


# ---------------------------------------------------------------- dossiê
def ler(p):
    return json.loads((p / "queda.json").read_text("utf-8"))


def gravar(p, d):
    with trava:
        tmp = p / "queda.json.tmp"
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(p / "queda.json")


def atualizar(p, **campos):
    with trava:
        d = ler(p)
        d.update(campos)
        gravar(p, d)
        return d


def dossies():
    return sorted(p.parent for p in DADOS.glob("*/queda.json"))


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def lacrar(p):
    """Hash de cada arquivo, encadeado ao último lacre feito. Nunca relacra."""
    with trava:
        if (p / "lacre.json").exists():
            return None
        ponta = DADOS / "ultimo_lacre.txt"
        lacre = {
            "lacrado_em": agora().isoformat(),
            "arquivos": {f.name: sha(f) for f in sorted(p.iterdir()) if f.is_file()},
            "lacre_anterior": ponta.read_text().strip() if ponta.exists() else None,
        }
        (p / "lacre.json").write_text(json.dumps(lacre, ensure_ascii=False, indent=2), "utf-8")
        h = sha(p / "lacre.json")
        ponta.write_text(f"{p.name} {h}")
        with (DADOS / "lacres.txt").open("a") as f:
            f.write(f"{p.name} {h}\n")
        return h


def conferir_lacres():
    """{nome do dossiê: lista de problemas}, na ordem em que foram lacrados."""
    out = {}
    lacres = DADOS / "lacres.txt"
    anterior = None
    for linha in lacres.read_text().splitlines() if lacres.exists() else []:
        nome, h = linha.split()
        p = DADOS / nome
        erros = []
        if not (p / "lacre.json").exists() or sha(p / "lacre.json") != h:
            erros.append("lacre alterado ou ausente")
        else:
            l = json.loads((p / "lacre.json").read_text("utf-8"))
            if l["lacre_anterior"] != anterior:
                erros.append("sequência quebrada")
            erros += [f"{n} alterado ou ausente" for n, x in l["arquivos"].items()
                      if not (p / n).exists() or sha(p / n) != x]
        anterior = linha
        out[nome] = erros
    return out


def verificar():
    res = conferir_lacres()
    for nome, erros in res.items():
        print(nome, "OK" if not erros else "; ".join(erros))
    return 1 if any(res.values()) else 0


# ---------------------------------------------------------------- Home Assistant
def ha(metodo, rota, **kw):
    r = requests.request(metodo, HA_URL + rota, timeout=kw.pop("timeout", 8),
                         headers={"Authorization": f"Bearer {HA_TOKEN}"}, **kw)
    r.raise_for_status()
    return r.json()


def pendentes(novos=None):
    """Lê a fila de avisos não entregues ou, com `novos`, grava a fila."""
    f = DADOS / "avisos_pendentes.json"
    if novos is None:
        try:
            return json.loads(f.read_text("utf-8"))
        except (OSError, ValueError):
            return []
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(novos, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(f)


def notificar(titulo, texto):
    ha("POST", f"/api/services/notify/{NOTIFY}", json={"title": titulo, "message": texto})


def avisar(titulo, texto):
    log("AVISO", titulo, "|", texto)
    if not (TEM_HA and NOTIFY):
        return
    with trava:
        fila = pendentes()
        if not fila:                          # com fila, entra no fim, para chegar na ordem
            try:
                return notificar(titulo, texto)
            except Exception:
                log("Home Assistant fora do ar: aviso guardado para enviar depois")
        pendentes(fila + [{"quando": agora().isoformat(), "titulo": titulo, "texto": texto}])


def entregar_pendentes():
    while True:
        time.sleep(ESPERA_AVISOS)
        with trava:
            fila = pendentes()
            limite = agora() - dt.timedelta(hours=24)
            fila = [a for a in fila if dt.datetime.fromisoformat(a["quando"]) > limite]
            enviados = 0
            for a in fila:
                q = dt.datetime.fromisoformat(a["quando"])
                try:
                    notificar(a["titulo"], f"[{q:%d/%m %H:%M}] {a['texto']}")
                except Exception:
                    break
                enviados += 1
                pendentes(fila[enviados:])
            if enviados:
                log(f"{enviados} aviso(s) atrasado(s) entregue(s)")


def leitura_medidor():
    """Lista de (tensão ou None, horário da última leitura ou None), uma por fase."""
    out = []
    if not TEM_HA:
        return out
    for e in FASES:
        try:
            s = ha("GET", f"/api/states/{e}", timeout=4)
            quando = dt.datetime.fromisoformat(s.get("last_reported") or s["last_updated"])
            try:
                v = float(s["state"])
            except ValueError:
                v = None
            out.append((v, quando))
        except Exception:
            out.append((None, None))
    return out


def medidor_prova_luz(desde):
    """True se alguma fase enviou tensão normal depois de `desde`."""
    return any(v is not None and v > TENSAO_MIN and q and q > desde for v, q in leitura_medidor())


def historico_ha(ini, fim):
    ents = ",".join(FASES + EXTRAS)
    return ha("GET", f"/api/history/period/{ini.isoformat()}", timeout=60, params={
        "end_time": fim.isoformat(), "filter_entity_id": ents, "significant_changes_only": "0"})


def volta_pelo_ha(ini):
    """Quando a luz voltou, segundo o HA: 1ª tensão normal ou religamento de algum aparelho depois de `ini`."""
    if not TEM_HA:
        return None
    depois, achados = ini + dt.timedelta(seconds=10), []
    try:
        series = historico_ha(ini, agora())
    except Exception:
        return None
    for serie in series:
        ent = serie[0].get("entity_id", "") if serie else ""
        for x in serie:
            try:
                if ent in FASES:
                    q = dt.datetime.fromisoformat(x["last_changed"])
                    if float(x["state"]) <= TENSAO_MIN:
                        continue
                else:
                    if not re.match(r"\d{4}-\d\d-\d\dT", x["state"]):
                        continue
                    q = dt.datetime.fromisoformat(x["state"])       # sensor com a hora do último boot
                if depois < q <= agora():
                    achados.append(q.astimezone())
            except (KeyError, ValueError, TypeError):
                continue
    return min(achados) if achados else None


# ---------------------------------------------------------------- detecção
def responde(alvo, espera=1.5):
    host, porta = alvo.rsplit(":", 1)
    try:
        socket.create_connection((host, int(porta)), espera).close()
        return True
    except ConnectionRefusedError:
        return True          # o aparelho está ligado, só recusou a porta
    except OSError:
        return False


def situacao(tudo=False):
    """(rede de pé, aparelhos sem nobreak). A rede só é testada quando os aparelhos somem."""
    sem = {a: responde(a) for a in SEM_NOBREAK}
    if any(sem.values()) and not tudo:
        return {}, sem
    if COM_NOBREAK:
        return {a: responde(a) for a in COM_NOBREAK}, sem
    return {"internet": any(responde(a, 3) for a in INTERNET)}, sem


# ---------------------------------------------------------------- site da Light
class Parar(Exception):
    pass


def digitar(campo, valor, nome):
    """Digita só os números num campo com máscara e confere o que ficou. Tenta de três jeitos."""
    certo = re.sub(r"\D", "", valor)

    def ficou():
        return re.sub(r"\D", "", campo.input_value()) == certo

    def com_end():
        for c in certo:
            campo.press("End")
            campo.press_sequentially(c)

    for jeito in (com_end, lambda: campo.fill(certo), lambda: campo.press_sequentially(certo, delay=120)):
        campo.fill("")
        campo.click()
        campo.page.wait_for_timeout(300)
        jeito()
        campo.page.wait_for_timeout(300)
        if ficou():
            return
    raise Parar(f"o campo {nome} não ficou igual ao do .env")


def texto_livre(p, limite=None):
    """Mensagem para "Quer dizer algo mais?", só com o que está nos dossiês."""
    t = agora()
    ds = [ler(x) for x in dossies()]
    if (p / "queda.json").exists():
        t = dt.datetime.fromisoformat(ler(p)["inicio"])
    else:
        ds.append({"inicio": t.isoformat()})             # teste do site: simula uma queda agora
    dias = [dt.datetime.fromisoformat(d["inicio"]).date() for d in ds]
    hoje = sum(x == t.date() for x in dias)
    semana = sum(0 <= (t.date() - x).days < 7 for x in dias)
    frases = [f"Falta de luz desde {t:%H:%M}." if hoje <= 1 else
              f"Hoje ({t:%d/%m}) já faltou luz pelo menos {hoje} vezes, contando esta, que começou às {t:%H:%M}."]
    if semana > hoje:
        frases.append(f"Nos últimos 7 dias foram pelo menos {semana} quedas.")
    if semana > 1:
        frases.append("Peço que verifiquem a causa das quedas repetidas.")
    while limite and len(" ".join(frases)) > limite and len(frases) > 1:
        frases.pop()
    txt = " ".join(frases)
    return txt if not limite or len(txt) <= limite else f"{hoje}a queda hoje"[:limite]


def mesma_uc(uc, texto):
    """O site pode mascarar o número (00**********961). Compara os dígitos visíveis, posição a posição."""
    for n in re.findall(r"[\d*]{8,}", texto):
        alvo = uc.zfill(len(n))
        if len(alvo) == len(n) and re.search(r"\d{3}$", n) and all(x in ("*", y) for x, y in zip(n, alvo)):
            return True
    return False


def registrar_na_light(p, ainda_sem_luz, simular):
    """Percorre o site. Só clica em Registrar uma vez, e só se ainda estiver sem luz."""
    from playwright.sync_api import sync_playwright

    faltando = [k for k in ("CPF", "CEP", "UC", "TELEFONE", "PONTO_REFERENCIA", "SO_NO_MEU_IMOVEL") if not E(k)]
    if faltando:
        raise Parar("faltam no .env: " + ", ".join(faltando))
    if E("SO_NO_MEU_IMOVEL").lower() not in ("nao", "não"):
        raise Parar('só o caminho "Não" foi mapeado no site; registre esta manualmente')
    uc = re.sub(r"\D", "", E("UC"))
    passos = []

    with sync_playwright() as pw:
        nav = pw.chromium.launch(executable_path=CHROME)
        pg = nav.new_page(locale="pt-BR", timezone_id="America/Sao_Paulo", viewport={"width": 1100, "height": 1000})
        pg.set_default_timeout(25000)

        def nota_resposta(r):
            if "FaltaDeLuz" in r.url:
                passos.append({"metodo": r.request.method, "url": r.url.split("?")[0], "status": r.status,
                               "hora_servidor_light": r.headers.get("date"), "hora_local": agora().isoformat()})

        pg.on("response", nota_resposta)

        def foto(nome):
            pg.screenshot(path=str(p / f"tela_{nome}.png"), full_page=True)

        def campo(fim):
            return pg.locator(f'main [id$="{fim}"]:visible')

        def avancar():
            b = pg.locator('main input[type=submit]:visible:not([value="VOLTAR" i])')
            if b.count() != 1:
                raise Parar(f"esperava 1 botão de avançar e achei {b.count()}")
            return b

        def com_ajax(acao):
            with pg.expect_response(lambda r: r.request.method == "POST" and "FaltaDeLuz" in r.url):
                acao()
            pg.wait_for_timeout(600)

        try:
            pg.goto(SITE)
            if pg.locator('iframe[src*="captcha" i]').count():
                raise Parar("o site passou a pedir CAPTCHA")
            cpf = campo("wtCPF_CNPJ_Input")
            digitar(cpf, E("CPF"), "CPF")
            com_ajax(lambda: cpf.press("Tab"))
            digitar(campo("wtInputCEP"), E("CEP"), "CEP")
            avancar().click()

            op = campo("wtRB_FaltaEnergia")
            op.wait_for()
            com_ajax(op.check)
            avancar().click()

            cartoes = pg.locator('main [id*="wtListaInstalacoesPN"] a:visible')
            cartoes.first.wait_for()
            textos = [cartoes.nth(i).inner_text() for i in range(cartoes.count())]
            certos = [i for i, t in enumerate(textos) if mesma_uc(uc, t)]
            if len(certos) != 1:
                raise Parar(f"{len(certos)} de {len(textos)} unidades do site batem com a UC do .env; precisa ser exatamente 1")
            cartoes.nth(certos[0]).click()

            nao = campo("wtNao_Input")
            nao.wait_for()
            com_ajax(nao.check)
            campo("wtPontoDeReferencia").fill(E("PONTO_REFERENCIA"))
            tel = campo("wtTelefoneCelular_Input")
            obs = pg.locator("main textarea:visible")
            if obs.count() != 1:
                obs = pg.locator('xpath=//main//*[contains(normalize-space(text()),"algo mais")]'
                                 '/following::*[self::textarea or self::input[@type="text"]][1]')
            mensagem = None
            if obs.count() == 1 and obs.is_visible():      # opcional: se não achar, registra sem o texto
                lim = obs.get_attribute("maxlength")
                mensagem = texto_livre(p, int(lim) if lim and lim.isdigit() and int(lim) > 0 else None)
                obs.fill(mensagem)
                if obs.input_value() != mensagem:
                    obs.fill("")
                    mensagem = None
            digitar(tel, E("TELEFONE"), "telefone")
            tel.press("Tab")
            pg.wait_for_timeout(500)
            if re.sub(r"\D", "", tel.input_value()) != re.sub(r"\D", "", E("TELEFONE")):
                raise Parar("o telefone mudou depois de preenchido")
            if campo("wtPontoDeReferencia").input_value() != E("PONTO_REFERENCIA") or not nao.is_checked():
                raise Parar("o formulário não ficou como o .env manda")
            botao = avancar()
            foto("1_antes_de_registrar")

            if simular:
                return {"resultado": "simulado", "botao_final": botao.get_attribute("value"),
                        "mensagem_enviada": mensagem, "passos": passos}
            if not ainda_sem_luz():
                return {"resultado": "luz_voltou_antes_do_registro", "passos": passos}

            atualizar(p, clicou_registrar_em=agora().isoformat())   # daqui em diante, nunca repete
            botao.click()
            pg.get_by_text(re.compile("protocolo", re.I)).first.wait_for(timeout=60000)
            texto = pg.locator("main").inner_text()
            foto("2_protocolo")
            (p / "pagina_protocolo.html").write_text(pg.content(), "utf-8")
            m = re.search(r"protocolo[^:]*:\s*(\d{6,})", texto, re.I)
            hora = next((x["hora_servidor_light"] for x in reversed(passos) if x["hora_servidor_light"]), None)
            return {"resultado": "registrado" if m else "enviado_sem_protocolo_legivel",
                    "protocolo": m.group(1) if m else None, "mensagem_enviada": mensagem, "texto_da_pagina": texto,
                    "hora_servidor_light": parsedate_to_datetime(hora).astimezone().isoformat() if hora else None,
                    "passos": passos}
        except Exception:
            try:
                foto("erro")
            except Exception:
                pass
            raise
        finally:
            nav.close()


# ---------------------------------------------------------------- uma queda
def registros_hoje():
    hoje = agora().date().isoformat()
    return sum(1 for p in dossies() if (ler(p).get("clicou_registrar_em") or "").startswith(hoje))


def trabalho_light(p):
    if registros_hoje() >= MAX_DIA:
        r = {"resultado": "limite_diario_atingido"}
    else:
        def ainda():
            d = ler(p)
            if d.get("fim"):
                return False
            com, sem = situacao()
            return all(com.values()) and not any(sem.values()) and not medidor_prova_luz(
                dt.datetime.fromisoformat(d["inicio"]) + dt.timedelta(seconds=10))
        try:
            r = registrar_na_light(p, ainda, simular=MODO != "real")
        except Exception as e:
            motivo = str(e) if isinstance(e, Parar) else type(e).__name__
            clicou = ler(p).get("clicou_registrar_em")
            r = {"resultado": "incerto_verificar_no_site" if clicou else "falhou", "motivo": motivo}
    atualizar(p, light=r)
    textos = {
        "registrado": f"Protocolo {r.get('protocolo')}",
        "simulado": "Modo de teste: parei antes de registrar.",
        "luz_voltou_antes_do_registro": "A luz voltou antes do envio. Queda guardada, sem chamado.",
        "limite_diario_atingido": "Limite diário atingido. Queda guardada, sem chamado.",
        "enviado_sem_protocolo_legivel": "Enviado, mas não consegui ler o protocolo. Veja a imagem no dossiê.",
        "incerto_verificar_no_site": "Cliquei em registrar, mas não vi a confirmação. Confira no site da Light.",
    }
    avisar("Falta de luz", textos.get(r["resultado"], f"Não consegui registrar: {r.get('motivo')}"))


def fechar_dossie(p):
    """Espera a margem, junta os dados brutos do HA e lacra."""
    d = ler(p)
    ini, fim = (dt.datetime.fromisoformat(d[k]) for k in ("inicio", "fim"))
    if TEM_HA:
        time.sleep(max(0, (fim + dt.timedelta(seconds=MARGEM) - agora()).total_seconds()))
    for _ in range(60):                       # o registro na Light pode ainda estar em andamento
        if ler(p).get("light"):
            break
        time.sleep(5)
    for tentativa in range(24 if TEM_HA else 0):               # até 2 h: o servidor do HA pode estar reiniciando
        try:
            h = historico_ha(ini - dt.timedelta(seconds=MARGEM), fim + dt.timedelta(seconds=MARGEM))
            (p / "home_assistant.json").write_text(json.dumps(h, ensure_ascii=False, indent=1), "utf-8")
            break
        except Exception as e:
            log("histórico do HA falhou:", type(e).__name__)
            time.sleep(300)
    else:
        atualizar(p, aviso="não foi possível obter o histórico do Home Assistant" if TEM_HA
                  else "sem leituras de medidor: o Home Assistant não está configurado")
    h = lacrar(p)
    if h:
        avisar("Dossiê da queda pronto", f"{p.name} | {d['duracao_texto']} | lacre {h}")


def texto_duracao(s):
    s = int(round(s))
    h, m = divmod(s // 60, 60)
    return (f"{h} h " if h else "") + f"{m} min {s % 60} s"


def abrir_queda(ini, com, sem):
    p = DADOS / ini.strftime("%Y-%m-%d_%H-%M-%S")
    p.mkdir(parents=True, exist_ok=True)
    leituras = leitura_medidor()
    if any(q for _, q in leituras):
        medidor = " e medidor sem enviar tensão normal nesse intervalo"
    elif TEM_HA and FASES:
        medidor = "; medidor não consultado, porque o Home Assistant também estava fora do ar"
    else:
        medidor = "; sem medidor configurado"
    rede = "aparelhos com nobreak respondendo" if COM_NOBREAK else "internet funcionando"
    gravar(p, {
        "inicio": ini.isoformat(), "fim": None, "origem": "monitoramento em tempo real",
        "unidade_consumidora": E("UC"),
        "como_foi_detectada": f"aparelhos sem nobreak fora do ar por {CONFIRMAR_S} s, {rede}{medidor}",
        "rede_de_pe": com, "aparelhos_sem_nobreak": sem,
        "medidor_na_confirmacao": [{"entidade": e, "tensao": v, "ultima_leitura": q.isoformat() if q else None}
                                   for e, (v, q) in zip(FASES, leituras)],
        "confirmada_em": agora().isoformat(), "modo": MODO,
    })
    return p


def encerrar_queda(p, fim, obs=None):
    ini = dt.datetime.fromisoformat(ler(p)["inicio"])
    s = (fim - ini).total_seconds()
    atualizar(p, fim=fim.isoformat(), duracao_segundos=round(s), duracao_texto=texto_duracao(s),
              conta_como_3_minutos_ou_mais=s >= 180, **({"observacao": obs} if obs else {}))
    threading.Thread(target=fechar_dossie, args=(p,), daemon=True).start()


def corrigir_fim(p):
    """Queda fechada só quando o monitor voltou: usa a hora do HA. Só mexe antes do lacre e guarda o valor anterior."""
    d = ler(p)
    if not d.get("monitor_reiniciado_em") or not d.get("fim") or d.get("correcao"):
        return None
    if (p / "lacre.json").exists():
        return "já lacrada, não alterada"
    ini, antes = dt.datetime.fromisoformat(d["inicio"]), dt.datetime.fromisoformat(d["fim"])
    volta = volta_pelo_ha(ini)
    if not volta:
        return "sem a hora da volta no Home Assistant"
    if (antes - volta).total_seconds() < 60:
        return None
    s = (volta - ini).total_seconds()
    atualizar(p, fim=volta.isoformat(), duracao_segundos=round(s), duracao_texto=texto_duracao(s),
              conta_como_3_minutos_ou_mais=s >= 180,
              observacao="o monitor também parou nesta queda; a hora da volta veio do Home Assistant",
              correcao={"feita_em": agora().isoformat(), "fim_anterior": d["fim"],
                        "motivo": "o fim anterior era a hora em que o monitor voltou, e não a luz"})
    return f"fim corrigido de {antes:%d/%m %H:%M:%S} para {volta:%d/%m %H:%M:%S}, duração {texto_duracao(s)}"


def monitorar():
    if not SEM_NOBREAK:
        sys.exit("Preencha APARELHOS_SEM_NOBREAK no .env")
    if not TEM_HA or not FASES:
        log("aviso: sem medidor. Se só o Wi-Fi cair, pode parecer falta de luz. Use pelo menos um aparelho ligado por cabo.")
    if not TEM_HA or not NOTIFY:
        log("aviso: sem notificação no celular. Os avisos aparecem só aqui.")
    if not COM_NOBREAK:
        log("rede conferida pelo acesso à internet")
    unica = socket.socket()
    try:
        unica.bind(("127.0.0.1", 47653))
    except OSError:
        sys.exit("O monitor já está rodando neste computador.")
    DADOS.mkdir(parents=True, exist_ok=True)
    aberta = None
    for p in dossies():                       # retoma o que ficou pela metade
        d = ler(p)
        if d["origem"].startswith("monitoramento") and not (p / "lacre.json").exists():
            if not d.get("light"):
                atualizar(p, light={"resultado": "incerto_verificar_no_site" if d.get("clicou_registrar_em")
                                    else "interrompido"})
                if d.get("clicou_registrar_em"):
                    avisar("Falta de luz", f"O monitor parou logo após clicar em registrar na queda {p.name}. Confira no site da Light.")
            if d.get("fim"):
                corrigir_fim(p)
                threading.Thread(target=fechar_dossie, args=(p,), daemon=True).start()
            else:
                atualizar(p, monitor_reiniciado_em=agora().isoformat())
                aberta = p
    if TEM_HA and NOTIFY:
        threading.Thread(target=entregar_pendentes, daemon=True).start()
    visto_ligado = False
    suspeita = None
    log(f"monitorando | modo {MODO} | {len(SEM_NOBREAK)} aparelhos sem nobreak")
    while True:
        t = agora()
        com, sem = situacao()
        if aberta:
            if any(sem.values()) or medidor_prova_luz(dt.datetime.fromisoformat(ler(aberta)["inicio"])
                                                      + dt.timedelta(seconds=10)):
                d = ler(aberta)
                fim, obs = t, None
                if d.get("monitor_reiniciado_em"):
                    volta = volta_pelo_ha(dt.datetime.fromisoformat(d["inicio"]))
                    fim = volta or t
                    obs = ("o monitor também parou nesta queda; a hora da volta veio do Home Assistant" if volta else
                           f"o monitor também parou e só voltou em {d['monitor_reiniciado_em']}; o fim real pode ter sido antes")
                encerrar_queda(aberta, fim, obs)
                log("luz voltou", aberta.name)
                aberta, suspeita, visto_ligado = None, None, True
        elif any(sem.values()):
            visto_ligado, suspeita = True, None
        elif not visto_ligado or not all(com.values()):
            suspeita = None                    # rede fora ou nunca vi os aparelhos ligados: não é prova de queda
        else:
            suspeita = suspeita or t
            if (t - suspeita).total_seconds() >= CONFIRMAR_S:
                if medidor_prova_luz(suspeita + dt.timedelta(seconds=10)):
                    log("aparelhos fora do ar, mas o medidor tem luz: ignorado")
                    suspeita, visto_ligado = None, False
                else:
                    aberta = abrir_queda(suspeita, com, sem)
                    log("QUEDA", aberta.name)
                    threading.Thread(target=trabalho_light, args=(aberta,), daemon=True).start()
        time.sleep(3)


# ---------------------------------------------------------------- quedas passadas
def importar(arquivo):
    DADOS.mkdir(parents=True, exist_ok=True)
    n = 0
    with open(arquivo, encoding="utf-8") as f:
        for l in csv.DictReader(f):
            ini, fim = (dt.datetime.fromisoformat(l[k]) for k in ("inicio", "fim"))
            p = DADOS / ini.strftime("%Y-%m-%d_%H-%M-%S")
            if (p / "lacre.json").exists():
                continue
            igual = ja_existe(ini, fim)
            if igual and igual != p.name:
                print(f"{p.name} pulada: já existe {igual}")
                continue
            p.mkdir(exist_ok=True)
            s = (fim - ini).total_seconds()
            d = {"inicio": ini.isoformat(), "fim": fim.isoformat(), "duracao_segundos": round(s),
                 "duracao_texto": texto_duracao(s), "origem": "reconstruída depois, horários estimados",
                 "margem_de_erro": l["margem"], "como_foi_estimada": l["metodo"],
                 "unidade_consumidora": E("UC"), "observacao": l["observacao"] or None,
                 "importada_em": agora().isoformat()}
            try:
                h = [] if not TEM_HA else historico_ha(ini - dt.timedelta(seconds=MARGEM), fim + dt.timedelta(seconds=MARGEM))
                h = [x for x in h if x]
                medidas = [x for serie in h for x in serie
                           if x.get("last_changed") and dt.datetime.fromisoformat(x["last_changed"])
                           > ini - dt.timedelta(seconds=MARGEM)]
                if medidas:
                    (p / "home_assistant.json").write_text(json.dumps(h, ensure_ascii=False, indent=1), "utf-8")
                d["dados_brutos_do_ha"] = "incluídos" if medidas else "não existem mais no HA" if TEM_HA else "Home Assistant não configurado"
            except Exception as e:
                sys.exit(f"Não consegui ler o HA ({type(e).__name__}). Nada foi lacrado para {p.name}; rode de novo.")
            gravar(p, d)
            lacrar(p)
            n += 1
            print(p.name, d["duracao_texto"], "| dados do HA:", d["dados_brutos_do_ha"])
    print(n, "quedas importadas")


def ja_existe(ini, fim, folga=dt.timedelta(minutes=3)):
    """Nome do dossiê que já cobre este período, se houver."""
    for p in dossies():
        d = ler(p)
        a = dt.datetime.fromisoformat(d["inicio"])
        b = dt.datetime.fromisoformat(d["fim"]) if d.get("fim") else a + dt.timedelta(minutes=10)
        if a - folga <= fim and ini <= b + folga:
            return p.name
    return None


def listar():
    dia, n, seg, tn, ts = None, 0, 0, 0, 0

    def fecha():
        if dia:
            print(f"   {dia:%d/%m}: {n} queda(s), {texto_duracao(seg)}\n")

    for p in dossies():
        d = ler(p)
        a = dt.datetime.fromisoformat(d["inicio"])
        if a.date() != dia:
            fecha()
            dia, n, seg = a.date(), 0, 0
        dur = d.get("duracao_segundos") or 0
        n, seg, tn, ts = n + 1, seg + dur, tn + 1, ts + dur
        real = d["origem"].startswith("monitoramento")
        l = d.get("light") or {}
        fim = f"{dt.datetime.fromisoformat(d['fim']):%H:%M:%S}" if d.get("fim") else "agora   "
        print(f"{a:%d/%m %H:%M:%S} a {fim}  {d.get('duracao_texto') or 'em andamento':<16} "
              f"{'medida  ' if real else 'estimada'}  {l.get('protocolo') or l.get('resultado') or 'sem chamado'}")
    fecha()
    print(f"TOTAL: {tn} queda(s), {texto_duracao(ts)} sem luz")


# ---------------------------------------------------------------- relatório
CSS = """
@page{size:A4;margin:16mm 14mm}*{box-sizing:border-box}
body{font:11pt/1.45 "Segoe UI",Arial,sans-serif;color:#1c2530;background:#fff;max-width:190mm;margin:auto}
h1{font-size:19pt;margin:0 0 2mm}h2{font-size:13pt;margin:8mm 0 2mm;break-after:avoid}
p{margin:0 0 2.5mm}table{border-collapse:collapse;width:100%;font-size:10pt}
th{text-align:left;border-bottom:1.5px solid #1c2530;padding:1.5mm 2mm}
td{border-bottom:1px solid #d5dae0;padding:1.4mm 2mm;vertical-align:top}
tr{break-inside:avoid}thead{display:table-header-group}.n{text-align:right;white-space:nowrap}
.tot td{font-weight:600;border-top:1.5px solid #1c2530}.obs{color:#55606d;font-size:10pt}
figure{margin:5mm 0;break-inside:avoid}figure img{max-width:100%;max-height:200mm;border:1px solid #d5dae0}
"""


def relatorio():
    esc = lambda x: html.escape(str(x))
    ds = [(p, ler(p)) for p in dossies()]
    abertas = [p.name for p, d in ds if not d.get("fim")]
    ds = [(p, d) for p, d in ds if d.get("fim")]
    if not ds:
        sys.exit("Ainda não há quedas encerradas.")
    hora = dt.datetime.fromisoformat
    lacres = conferir_lacres()
    ruins = [n for n, e in lacres.items() if e]
    sem_lacre = [p.name for p, _ in ds if p.name not in lacres]

    dias = {}                                 # número pelo dia do início; tempo dividido na meia-noite
    for _, d in ds:
        a, b = hora(d["inicio"]), hora(d["fim"])
        dias.setdefault(a.date(), [0, 0.0])[0] += 1
        while a < b:
            virada = (a + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            ate = min(b, virada)
            dias.setdefault(a.date(), [0, 0.0])[1] += (ate - a).total_seconds()
            a = ate
    total = sum(d["duracao_segundos"] for _, d in ds)
    medidas = [d for _, d in ds if d["origem"].startswith("monitoramento")]
    longas = sum(1 for d in medidas if d["duracao_segundos"] >= 180)
    maior = max(ds, key=lambda x: x[1]["duracao_segundos"])[1]

    def dur(s):
        s = int(round(s))
        h, m = s // 3600, s % 3600 // 60
        return f"{h} h {m:02d} min" if h else (f"{m} min {s % 60:02d} s" if s % 60 else f"{m} min")

    linhas, figuras, protocolos = [], [], 0
    for p, d in ds:
        a, b = hora(d["inicio"]), hora(d["fim"])
        real = d["origem"].startswith("monitoramento")
        f = "%H:%M:%S" if real else "%H:%M"
        l = d.get("light") or {}
        prot = l.get("protocolo")
        protocolos += bool(prot)
        notas = [x for x in (d.get("observacao"), None if real or d["margem_de_erro"].startswith("1 a 3 min") else re.sub(r"^(?=\d)", "margem de ", d["margem_de_erro"])) if x]
        if prot and l.get("hora_servidor_light"):
            notas.append(f"chamado às {hora(l['hora_servidor_light']):%H:%M:%S}, hora do site da Light")
        fim_txt = b.strftime(f) + (f" ({b:%d/%m})" if b.date() != a.date() else "")
        linhas.append(f"<tr><td class=n>{a:%d/%m/%Y}</td><td class=n>{'' if real else '~'}{a.strftime(f)}</td>"
                      f"<td class=n>{'' if real else '~'}{fim_txt}</td><td class=n>{'' if real else '~'}{dur(d['duracao_segundos'])}</td>"
                      f"<td>{'medida' if real else 'estimada'}</td><td>{esc(prot or '–')}</td>"
                      f"<td class=obs>{esc('; '.join(notas))}</td></tr>")
        img = p / "tela_2_protocolo.png"
        if prot and img.exists():
            figuras.append(f"<figure><figcaption>Queda de {a:%d/%m/%Y %H:%M:%S}, protocolo {esc(prot)}</figcaption>"
                           f"<img src='data:image/png;base64,{base64.b64encode(img.read_bytes()).decode()}'></figure>")
    ld = "".join(f"<tr><td>{k:%d/%m/%Y}</td><td class=n>{n}</td><td class=n>{dur(s)}</td></tr>" for k, (n, s) in sorted(dias.items()))
    situ = (f"{len(lacres) - len(ruins)} de {len(lacres)} dossiês lacrados conferem com o original."
            + (" Com diferença: " + ", ".join(ruins) + "." if ruins else "")
            + (" Ainda sem lacre: " + ", ".join(sem_lacre) + "." if sem_lacre else ""))
    ini, fim = hora(ds[0][1]["inicio"]), hora(ds[-1][1]["fim"])
    g = agora()
    doc = f"""<!doctype html><html lang=pt-BR><meta charset=utf-8><title>Quedas de luz</title><style>{CSS}</style>
<h1>Quedas de energia de {ini:%d/%m/%Y} a {fim:%d/%m/%Y}</h1>
<p>Unidade consumidora {esc(E("UC") or "")}, Light. Relatório gerado em {g:%d/%m/%Y às %H:%M}.</p>
<p><b>Foram {len(ds)} quedas e cerca de {dur(total)} sem luz.</b> A mais longa durou {'' if maior['origem'].startswith('monitoramento') else 'cerca de '}{dur(maior['duracao_segundos'])}
e começou em {hora(maior['inicio']):%d/%m às %H:%M}. Chamados abertos pelo monitor na Light, com protocolo: {protocolos}.</p>
<p>Medidas em tempo real: {len(medidas)}, sendo {longas} de 3 minutos ou mais. Reconstruídas depois: {len(ds) - len(medidas)}, com horário estimado, marcado com "~".</p>
{'<p>Em andamento, fora dos totais: ' + esc(', '.join(abertas)) + '.</p>' if abertas else ''}
<h2>Por dia</h2><table><thead><tr><th>Dia<th class=n>Quedas<th class=n>Tempo sem luz</thead>{ld}
<tr class=tot><td>Total<td class=n>{len(ds)}<td class=n>{dur(total)}</table>
<p class=obs>A queda conta no dia em que começou. O tempo é dividido à meia-noite.</p>
<h2>Todas as quedas</h2><table><thead><tr><th class=n>Dia<th class=n>Início<th class=n>Fim<th class=n>Duração<th>Horário<th>Protocolo<th>Observações</thead>{''.join(linhas)}</table>
<h2>Como foi medido</h2>
<p><b>Quedas medidas:</b> um programa verifica a casa a cada poucos segundos. Ele registra falta de luz quando todos os aparelhos ligados só na tomada
(são {len(SEM_NOBREAK)}) param de responder e {'o roteador continua respondendo' if COM_NOBREAK else 'a internet continua funcionando'}, por {CONFIRMAR_S} segundos.
{'O medidor de energia também não pode ter enviado tensão normal nesse intervalo. Ele é lido pelo servidor da casa: quando o servidor também desliga na queda, não há como consultá-lo na hora, e o registro se apoia nos aparelhos e na rede.' if TEM_HA and FASES else 'Não há medidor de energia conectado.'}</p>
<p><b>Quedas estimadas:</b> reconstruídas a partir do consumo gravado pelo medidor e dos registros de início do servidor da casa.
A margem é de 1 a 3 minutos em cada ponta, salvo nota na tabela.
Quedas curtas demais para desligar o servidor não aparecem.</p>
<p><b>Limites:</b> as medições são do morador, com equipamento doméstico não aferido. Elas mostram quando faltou luz na casa, e não a causa.</p>
<h2>Integridade dos arquivos</h2><p>{esc(situ)} Cada dossiê guarda o código SHA-256 dos seus arquivos e o do dossiê anterior,
o que permite notar alterações feitas depois do lacre.</p>
{'<h2>Protocolos da Light</h2>' + ''.join(figuras) if figuras else ''}</html>"""
    pasta = DADOS.parent / "relatorios"
    pasta.mkdir(exist_ok=True)
    base = pasta / f"quedas-de-luz_{g:%Y-%m-%d_%H-%M}"
    base.with_suffix(".html").write_text(doc, "utf-8")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        nav = pw.chromium.launch(executable_path=CHROME)
        pg = nav.new_page()
        pg.set_content(doc)
        pg.pdf(path=str(base) + ".pdf", prefer_css_page_size=True, display_header_footer=True, header_template="<span></span>",
               footer_template="<div style='font-size:8px;width:100%;text-align:center;color:#55606d'>página "
                               "<span class=pageNumber></span> de <span class=totalPages></span></div>")
        nav.close()
    print("Relatório:", str(base) + ".pdf")


# ---------------------------------------------------------------- preparação
def trocar_env(**novos):
    linhas = (ENV if ENV.exists() else AQUI / "env.example").read_text("utf-8").splitlines()
    for k, v in novos.items():
        linhas = [f"{k}={v}" if l.startswith(k + "=") else l for l in linhas]
    ENV.write_text("\n".join(linhas) + "\n", "utf-8")
    try:
        ENV.chmod(0o600)
    except OSError:
        pass


def configurar():
    print("Seus dados ficam só no arquivo .env, nesta pasta. Enter mantém o que já está salvo.\n")

    def pergunta(k, texto, ok, dica):
        while True:
            v = input(f"{texto}{' [já salvo]' if E(k) else ''}: ").strip() or E(k, "")
            if ok(v):
                return v
            print("  ", dica)

    def digitos(n):
        return lambda v: len(re.sub(r"\D", "", v)) in n

    lista = lambda v: bool(v) and all(re.fullmatch(r"[^,:\s]+:\d+", x.strip()) for x in v.split(","))
    print("Home Assistant e roteador são opcionais: para pular, digite um traço (-).\n")
    opc = lambda ok: (lambda v: v == "-" or ok(v))
    novos = {
        "UC": pergunta("UC", "Número da unidade consumidora (na conta de luz)", digitos(range(8, 16)), "só os números, de 8 a 15"),
        "HA_URL": pergunta("HA_URL", "Endereço do Home Assistant, ou - (ex.: http://192.168.0.10:8123)",
                           opc(lambda v: v.startswith("http")), "comece com http:// ou https://, ou digite -"),
        "APARELHOS_SEM_NOBREAK": pergunta("APARELHOS_SEM_NOBREAK", "Aparelhos que desligam sem luz (IP:porta, separados por vírgula)",
                                          lista, "ex.: 192.168.0.21:6053,192.168.0.22:6053"),
        "APARELHOS_COM_NOBREAK": pergunta("APARELHOS_COM_NOBREAK", "Roteador ou outro aparelho no nobreak (IP:porta), ou - para usar a internet",
                                          opc(lista), "ex.: 192.168.0.1:80, ou digite -"),
        "CPF": pergunta("CPF", "CPF do titular da conta", digitos((11, 14)), "precisa ter 11 números"),
        "CEP": pergunta("CEP", "CEP", digitos((8,)), "precisa ter 8 números"),
        "TELEFONE": pergunta("TELEFONE", "Telefone com DDD", digitos((10, 11)), "precisa ter 10 ou 11 números"),
        "PONTO_REFERENCIA": pergunta("PONTO_REFERENCIA", "Ponto de referência", lambda v: 0 < len(v) <= 100, "até 100 letras"),
        "SO_NO_MEU_IMOVEL": pergunta("SO_NO_MEU_IMOVEL", "A luz falta SÓ no seu imóvel? (sim/nao)",
                                     lambda v: v.lower() in ("sim", "nao", "não"), "responda sim ou nao").lower().replace("ã", "a"),
    }
    if novos["HA_URL"] != "-":
        novos["HA_TOKEN"] = pergunta("HA_TOKEN", "Token do Home Assistant", lambda v: len(v) > 20, "cole o token inteiro")
        novos["MEDIDOR_TENSAO"] = pergunta("MEDIDOR_TENSAO", "Sensores de tensão do medidor, separados por vírgula, ou -",
                                           opc(lambda v: "sensor." in v), "ex.: sensor.medidor_fase_a,sensor.medidor_fase_b, ou digite -")
    else:
        novos.update(HA_TOKEN="", MEDIDOR_TENSAO="", HA_NOTIFY="")
    novos = {k: "" if v == "-" else v for k, v in novos.items()}
    trocar_env(**novos)
    print("\nSalvo em", ENV)
    if novos["SO_NO_MEU_IMOVEL"] == "sim":
        print("Atenção: com 'sim' o script guarda as provas, mas não abre chamado sozinho.")


def diagnostico():
    com, sem = situacao(tudo=True)
    for a, v in com.items():
        print(f"rede         {a}: {'responde' if v else 'NÃO RESPONDE'}")
    for a, v in sem.items():
        print(f"sem nobreak  {a}: {'responde' if v else 'não responde'}")
    if TEM_HA:
        print("medidor:", [v for v, _ in leitura_medidor()] or "não configurado")
        try:
            ha("GET", "/api/")
            print("Home Assistant: ok")
        except requests.HTTPError as e:
            print("Home Assistant: recusou o token" if e.response.status_code == 401 else f"Home Assistant: erro {e.response.status_code}")
        except Exception:
            print("Home Assistant: fora do ar")
    else:
        print("Home Assistant: não configurado")
    try:
        print("site da Light:", requests.get(SITE, timeout=15).status_code)
    except Exception:
        print("site da Light: sem acesso")
    if not all(com.values()):
        print("\nA linha 'rede' precisa responder sempre, senão nenhuma queda é detectada.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "monitorar"
    if cmd == "monitorar":
        monitorar()
    elif cmd == "importar":
        importar(sys.argv[2] if len(sys.argv) > 2 else "historico.csv")
    elif cmd == "testar-site":
        pasta = DADOS / "teste-site"
        pasta.mkdir(parents=True, exist_ok=True)
        try:
            r = registrar_na_light(pasta, lambda: False, simular=True)
        except Exception as e:
            sys.exit(f"Não cheguei ao fim: {str(e).splitlines()[0]} | veja tela_erro.png em {pasta}")
        print("OK, cheguei até o fim sem registrar. Botão final:", r["botao_final"], "| imagem em", pasta)
        print("Algo mais:", r["mensagem_enviada"] or "CAMPO NÃO ENCONTRADO, iria sem o texto")
    elif cmd == "configurar":
        configurar()
    elif cmd == "corrigir":
        res = [(p.name, corrigir_fim(p)) for p in dossies()]
        for nome, txt in res:
            if txt:
                print(nome, txt)
        if not any(t for _, t in res):
            print("Nada a corrigir.")
    elif cmd == "listar":
        listar()
    elif cmd == "relatorio":
        relatorio()
    elif cmd == "diagnostico":
        diagnostico()
    elif cmd == "modo" and sys.argv[2:3] in (["real"], ["teste"]):
        trocar_env(MODO=sys.argv[2])
        print("MODO =", sys.argv[2])
    elif cmd == "verificar":
        sys.exit(verificar())
    else:
        sys.exit(__doc__)
