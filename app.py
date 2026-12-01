"""
app-contaazul-notif: tag "Adimplente" / "Inadimplente" na capa dos negócios do Bitrix24, pela Conta Azul.

Regras (combinadas em 01/12/2026):
  - basta UMA parcela vencida e não paga para "Inadimplente" (parcela recebida ou
    renegociada não conta: a renegociada virou parcelas novas; a "perdida" conta);
  - achado na Conta Azul e nada vencido: "Adimplente";
  - não achado na Conta Azul: sem tag (não dá para afirmar nada);
  - só os negócios em andamento do funil 2.Development.

Uma vez por dia o cron da Vercel (vercel.json) chama /adimplencia/varrer:
  1. a "foto" da Conta Azul: as parcelas a receber desde ADIMPLENCIA_DESDE e os
     contratos, agrupados por cliente;
  2. os negócios em andamento do Development e os contatos deles;
  3. cada negócio é casado com o cliente da Conta Azul pelo CPF/CNPJ, pelo e-mail ou
     pelo nome completo; o mesmo cliente cadastrado duas vezes na Conta Azul conta
     como um só (inadimplente se qualquer um dos dois for);
  4. a tag só muda quando a situação muda (a timeline não ganha card novo todo dia),
     e sai do negócio que deixou o Development.

O app é um "aplicativo local" do Bitrix (não um webhook) porque a tag da capa é uma
atividade configurável, e o Bitrix só deixa um aplicativo criar essas atividades. O
tipo de atividade é próprio (ADIMPLENCIA): a limpeza de tags do app-bitrix-lead, que
conclui as atividades do tipo dele, não alcança estas.

Configuração e instalação: README.md.
"""
import html
import json
import os
import re
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone

import redis
import requests
from flask import Flask, jsonify, redirect, request

app = Flask(__name__)

PORTAL_URL = os.getenv("PORTAL_URL", "").rstrip("/")  # https://<portal>.bitrix24.com.br
BITRIX_CLIENT_ID = os.getenv("BITRIX_CLIENT_ID", "")    # código e chave do aplicativo local
BITRIX_CLIENT_SECRET = os.getenv("BITRIX_CLIENT_SECRET", "")
CA_CLIENT_ID = os.getenv("CONTAAZUL_CLIENT_ID", "")
CA_CLIENT_SECRET = os.getenv("CONTAAZUL_CLIENT_SECRET", "")
CA_AUTH_URL = os.getenv("CONTAAZUL_AUTH_URL", "https://auth.contaazul.com/login")
CA_TOKEN_URL = os.getenv("CONTAAZUL_TOKEN_URL", "https://auth.contaazul.com/oauth2/token")
CA_API_URL = os.getenv("CONTAAZUL_API_URL", "https://api-v2.contaazul.com")
CA_ESCOPO = "openid profile aws.cognito.signin.user.admin"
CA_INTERVALO = 1.25  # segundos entre chamadas: a Conta Azul aceita 50 por minuto
ADIMPLENCIA_DESDE = os.getenv("ADIMPLENCIA_DESDE", "2020-01-01")  # vencidas antes disso não contam
STATUS_NAO_CONTA = {'RECEBIDO', 'RENEGOCIADO', 'ACQUITTED', 'RENEGOTIATED'}

FUNIL_DEVELOPMENT = 1
CAMPO_CPF_CONTATO = "UF_CRM_1616509553"     # contato: "CPF | ID REGISTER"
CAMPO_CPF_NEGOCIO = "UF_CRM_1709728855977"  # negócio: "CPF / Documento"
TIPO_ATIVIDADE = 'ADIMPLENCIA'
# "success" é o verde das tags; "failure" o vermelho. As tags valem para o portal todo.
BADGE_ADIMPLENTE = {'code': 'adimplente', 'title': 'Financeiro', 'value': 'Adimplente', 'type': 'success'}
BADGE_INADIMPLENTE = {'code': 'inadimplente', 'title': 'Financeiro', 'value': 'Inadimplente', 'type': 'failure'}
BADGES = {b['code']: b for b in (BADGE_ADIMPLENTE, BADGE_INADIMPLENTE)}

BX_CHAVE_TOKENS = 'bitrix_tokens'
CA_CHAVE_TOKENS = 'contaazul_tokens'
FOTO_CHAVE, FOTO_VALIDADE_S = 'adimplencia:foto', 6 * 3600        # rodar de novo não relê a Conta Azul
PESSOAS_CHAVE, PESSOAS_VALIDADE_S = 'adimplencia:pessoas', 7 * 24 * 3600
MARCADOS_CHAVE = 'adimplencia:marcados'  # negócios em que o app pôs a tag (para achar quem saiu do funil)
LOG_CHAVE = 'adimplencia:log'
ESCRITAS_POR_RODADA = 400  # o que passar disso fica para a próxima rodada

try:
    kv_store = redis.from_url(os.getenv("KV_URL") or os.getenv("REDIS_URL"))
except Exception as e:  # sem Redis configurado (ou nos testes)
    print(f"Redis indisponível: {e}")
    kv_store = None


class ErroBitrix(Exception):
    pass


class ErroContaAzul(Exception):
    pass


# =====================================================================
# Utilidades
# =====================================================================

def _redis_json(chave):
    try:
        bruto = kv_store.get(chave) if kv_store else None
        return json.loads(bruto) if bruto else None
    except Exception:
        return None


def _redis_json_set(chave, valor, validade_s=None):
    try:
        if kv_store:
            kv_store.set(chave, json.dumps(valor, ensure_ascii=False, default=str), ex=validade_s)
    except Exception as e:
        print(f"Não consegui guardar {chave} no Redis: {e}")


def _registrar(evento):
    """Guarda as últimas 30 varreduras (só contagens), para conferir quando o cron rodou."""
    try:
        if kv_store:
            kv_store.lpush(LOG_CHAVE, json.dumps(evento, ensure_ascii=False, default=str))
            kv_store.ltrim(LOG_CHAVE, 0, 29)
    except Exception as e:
        print(f"Não consegui registrar a varredura: {e}")


def _chave_ok():
    """?chave=<CRON_SECRET> ou o cabeçalho que o cron da Vercel manda. Sem CRON_SECRET, ninguém entra:
    a resposta da varredura diz quem está inadimplente."""
    import hmac
    segredo = os.getenv("CRON_SECRET", "")
    if not segredo:
        return False
    cabecalho = request.headers.get('Authorization', '')
    return hmac.compare_digest(cabecalho.encode(), f"Bearer {segredo}".encode()) or \
        hmac.compare_digest((request.values.get('chave') or '').encode(), segredo.encode())


def _app_url():
    return (os.getenv("APP_URL") or f"https://{os.getenv('VERCEL_PROJECT_PRODUCTION_URL', '')}").rstrip('/')


def _hoje_br():
    return datetime.now(timezone(timedelta(hours=-3))).date()


def _normalizar(valor):
    """Minúscula, sem acento, espaços simples."""
    texto = unicodedata.normalize("NFD", str(valor or "").replace("_", " ").lower())
    return " ".join("".join(c for c in texto if unicodedata.category(c) != "Mn").split())


def _nome_chave(v):
    """'José  da Silva-Souza' -> 'jose da silva souza' (para casar os nomes da Conta Azul com os do Bitrix)."""
    return " ".join(re.sub(r'[^a-z0-9 ]', ' ', _normalizar(v)).split())


def _so_digitos(v):
    return re.sub(r'\D', '', str(v or ''))


def _data_br(iso):
    s = str(iso or '')[:10]
    return f"{s[8:10]}/{s[5:7]}/{s[:4]}" if len(s) == 10 else s


def _reais(v):
    return "R$ " + f"{float(v or 0):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


# =====================================================================
# Bitrix: acesso do aplicativo local (OAuth, guardado no Redis)
# =====================================================================

def _bx_salvar(tokens):
    if not kv_store:
        raise ErroBitrix("Redis indisponível para guardar o acesso ao Bitrix")
    kv_store.set(BX_CHAVE_TOKENS, json.dumps(tokens))


def _bx_renovar(refresh_token):
    r = requests.get(f"{PORTAL_URL}/oauth/token/", timeout=30, params={
        'grant_type': 'refresh_token', 'client_id': BITRIX_CLIENT_ID,
        'client_secret': BITRIX_CLIENT_SECRET, 'refresh_token': refresh_token})
    try:
        j = r.json()
    except ValueError:
        j = {}
    if 'access_token' not in j:
        raise ErroBitrix(f"o Bitrix não renovou o acesso ({j.get('error') or r.status_code}): reinstale o aplicativo")
    # o refresh_token muda a cada renovação: guarda sempre o último, ou o próximo dia falha
    novo = {'access_token': j['access_token'], 'refresh_token': j.get('refresh_token') or refresh_token}
    _bx_salvar(novo)
    return novo


def _bitrix(tokens=None):
    """Chamador do REST com o acesso guardado; renova quando o Bitrix diz que venceu."""
    tokens = tokens or _redis_json(BX_CHAVE_TOKENS)
    if not tokens:
        raise ErroBitrix("o aplicativo ainda não foi instalado no Bitrix (README.md, passo 3)")
    estado = {'t': tokens}

    def chamar(metodo, params=None):
        for tentativa in range(2):
            r = requests.post(f"{PORTAL_URL}/rest/{metodo}", timeout=60,
                              json={**(params or {}), 'auth': estado['t']['access_token']})
            try:
                j = r.json()
            except ValueError:
                raise ErroBitrix(f"{metodo}: resposta inválida (HTTP {r.status_code})")
            if j.get('error') in ('expired_token', 'invalid_token') and tentativa == 0 and estado['t'].get('refresh_token'):
                estado['t'] = _bx_renovar(estado['t']['refresh_token'])
                continue
            if j.get('error'):
                raise ErroBitrix(f"{metodo}: {j.get('error')} {j.get('error_description', '')}".strip())
            return j
    return chamar


def _php_query(dados, prefixo=''):
    """{'filter': {'ID': 1}, 'select': ['a']} -> 'filter[ID]=1&select[0]=a' (formato dos comandos do batch)."""
    from urllib.parse import quote
    partes = []
    itens = dados.items() if isinstance(dados, dict) else enumerate(dados)
    for k, v in itens:
        chave = f"{prefixo}[{k}]" if prefixo else str(k)
        if isinstance(v, (dict, list, tuple)):
            partes.append(_php_query(v, chave))
        else:
            partes.append(f"{quote(chave, safe='[]')}={quote('' if v is None else str(v), safe='')}")
    return '&'.join(p for p in partes if p)


def _lote(bx, comandos):
    """Várias chamadas numa ida só (batch do Bitrix, 50 por vez).
    comandos = {chave: (metodo, params)} -> (resultados, erros, proximos), por chave."""
    resultados, erros, proximos = {}, {}, {}
    chaves = list(comandos)
    for i in range(0, len(chaves), 50):
        parte = chaves[i:i + 50]
        r = bx('batch', {'halt': 0, 'cmd': {k: f"{comandos[k][0]}?{_php_query(comandos[k][1] or {})}" for k in parte}})
        r = r.get('result') or {}
        for destino, campo in ((resultados, 'result'), (erros, 'result_error'), (proximos, 'result_next')):
            if isinstance(r.get(campo), dict):
                destino.update(r[campo])
    return resultados, erros, proximos


def _listar_em_lote(bx, metodo, params):
    """Todas as páginas de um *.list: a primeira diz o total, as outras vêm num batch só."""
    j = bx(metodo, {**params, 'start': 0})
    saida = list(j.get('result') or [])
    inicios = list(range(50, int(j.get('total') or 0), 50))
    if inicios:
        res, erros, _ = _lote(bx, {f"p{s}": (metodo, {**params, 'start': s}) for s in inicios})
        if erros:
            raise ErroBitrix(f"{metodo}: {json.dumps(erros, ensure_ascii=False)[:200]}")
        for s in inicios:
            saida += res.get(f"p{s}") or []
    return saida


def _garantir_badge(bx, badge):
    """Registra a tag no portal na primeira vez; depois só confere no Redis."""
    chave = f"badge:{badge['code']}"
    try:
        if kv_store and kv_store.get(chave):
            return
    except Exception:
        pass
    try:
        existe = bool((bx('crm.activity.badge.get', {'code': badge['code']}).get('result') or {}).get('badge'))
    except ErroBitrix:
        existe = False
    if not existe:
        try:
            bx('crm.activity.badge.add', dict(badge))
        except ErroBitrix as e:
            raise ErroBitrix(f"a tag \"{badge['value']}\" ainda não existe no Bitrix e o aplicativo não pôde criá-la "
                             f"(precisa de administrador; README.md, passo 5): {e}")
    try:
        if kv_store:
            kv_store.set(chave, '1')
    except Exception:
        pass


# =====================================================================
# Conta Azul: conexão (OAuth 2.0) e chamadas
# =====================================================================

def _ca_retorno():
    return os.getenv("CONTAAZUL_REDIRECT_URI") or f"{_app_url()}/contaazul/callback"


def _ca_pedir_token(dados):
    import base64
    basic = base64.b64encode(f"{CA_CLIENT_ID}:{CA_CLIENT_SECRET}".encode()).decode()
    r = requests.post(CA_TOKEN_URL, data=dados, timeout=30,
                      headers={'Authorization': f"Basic {basic}", 'Content-Type': 'application/x-www-form-urlencoded'})
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code != 200 or 'access_token' not in j:
        raise ErroContaAzul(f"a Conta Azul recusou o token (HTTP {r.status_code}: {j.get('error') or r.text[:120]})")
    return j


def _ca_tokens_salvar(novo, anterior=None):
    dados = {'access_token': novo['access_token'],
             # a Conta Azul pode mandar um refresh_token novo a cada renovação: guarda sempre o último
             'refresh_token': novo.get('refresh_token') or (anterior or {}).get('refresh_token'),
             'expira_em': time.time() + int(novo.get('expires_in') or 3600) - 120}
    if not kv_store:
        raise ErroContaAzul("Redis indisponível para guardar o token da Conta Azul")
    kv_store.set(CA_CHAVE_TOKENS, json.dumps(dados))
    return dados


def _conta_azul():
    """Chamador da API da Conta Azul: renova o token sozinho e respeita o limite de chamadas."""
    tokens = _redis_json(CA_CHAVE_TOKENS)
    if not tokens:
        raise ErroContaAzul("a Conta Azul não está conectada (README.md, passo 4)")
    estado = {'t': tokens, 'ultima': 0.0, 'chamadas': 0}

    def renovar():
        estado['t'] = _ca_tokens_salvar(_ca_pedir_token(
            {'grant_type': 'refresh_token', 'refresh_token': estado['t'].get('refresh_token')}), estado['t'])

    def chamar(caminho, params=None):
        if time.time() >= float(estado['t'].get('expira_em') or 0):
            renovar()
        for tentativa in range(4):
            espera = CA_INTERVALO - (time.time() - estado['ultima'])
            if espera > 0:
                time.sleep(espera)
            estado['ultima'] = time.time()
            estado['chamadas'] += 1
            r = requests.get(CA_API_URL + caminho, params=params, timeout=40,
                             headers={'Authorization': f"Bearer {estado['t']['access_token']}"})
            if r.status_code == 401 and tentativa == 0:
                renovar()
                continue
            if r.status_code == 429:
                time.sleep(5 * (tentativa + 1))
                continue
            if r.status_code >= 400:
                raise ErroContaAzul(f"{caminho}: HTTP {r.status_code} {r.text[:200]}")
            return r.json() if r.content else {}
        raise ErroContaAzul(f"{caminho}: a Conta Azul segue recusando por excesso de chamadas")
    chamar.estado = estado
    return chamar


def _ca_paginas(ca, caminho, params, tamanho, limite=200):
    """Junta as páginas de uma listagem da Conta Azul (a lista vem em 'itens' ou 'items')."""
    saida = []
    for pagina in range(1, limite + 1):
        j = ca(caminho, {**params, 'pagina': pagina, 'tamanho_pagina': tamanho}) or {}
        itens = j if isinstance(j, list) else next(
            (j[k] for k in ('itens', 'items') if isinstance(j.get(k), list)), [])
        saida += itens
        total = None if isinstance(j, list) else j.get('itens_totais')
        if len(itens) < tamanho or (isinstance(total, int) and len(saida) >= total):
            break
    return saida


def _ca_receber(ca, de, ate):
    """As parcelas a receber com vencimento entre as duas datas. Pede o período todo de uma vez
    (cada chamada conta no limite); se a Conta Azul recusar o período longo, pede de ano em ano."""
    caminho = '/v1/financeiro/eventos-financeiros/contas-a-receber/buscar'
    try:
        return _ca_paginas(ca, caminho, {'data_vencimento_de': de.isoformat(), 'data_vencimento_ate': ate.isoformat()}, 1000)
    except ErroContaAzul as e:
        if 'HTTP 400' not in str(e) and 'HTTP 422' not in str(e):
            raise
    saida, inicio = [], de
    while inicio <= ate:
        fim = min(ate, inicio + timedelta(days=365))
        saida += _ca_paginas(ca, caminho, {'data_vencimento_de': inicio.isoformat(), 'data_vencimento_ate': fim.isoformat()}, 1000)
        inicio = fim + timedelta(days=1)
    return saida


def _valor_em_aberto(p):
    try:
        if p.get('nao_pago') is not None:
            return float(p.get('nao_pago') or 0)
        return float(p.get('total') or 0) - float(p.get('pago') or 0)
    except (TypeError, ValueError):
        return 0.0


def _parcela_vencida(p, hoje):
    """Venceu antes de hoje e ainda tem valor a receber (recebida ou renegociada não conta)."""
    status = str(p.get('status_traduzido') or p.get('status') or '').upper()
    vencimento = str(p.get('data_vencimento') or '')[:10]
    return status not in STATUS_NAO_CONTA and bool(vencimento) and vencimento < hoje.isoformat() \
        and _valor_em_aberto(p) > 0.009


def foto_conta_azul(ca, hoje):
    """Cada cliente da Conta Azul com as parcelas vencidas em aberto: {id: {nome, parcelas, contratos, vencidas}}."""
    clientes = {}

    def cliente(c):
        c = c or {}
        cid = str(c.get('id') or c.get('uuid') or '')
        if not cid:
            return None
        x = clientes.setdefault(cid, {'nome': '', 'parcelas': 0, 'contratos': 0, 'vencidas': []})
        x['nome'] = x['nome'] or str(c.get('nome') or '')
        return x

    parcelas = _ca_receber(ca, date.fromisoformat(ADIMPLENCIA_DESDE), hoje + timedelta(days=3 * 365))
    for p in parcelas:
        x = cliente(p.get('cliente'))
        if not x:
            continue
        x['parcelas'] += 1
        if _parcela_vencida(p, hoje):
            x['vencidas'].append({'vencimento': str(p.get('data_vencimento'))[:10],
                                  'em_aberto': round(_valor_em_aberto(p), 2)})
    foto = {'hoje': hoje.isoformat(), 'clientes': clientes, 'parcelas': len(parcelas)}
    # Contratos: quem tem contrato e nenhuma parcela vencida também é "Adimplente".
    try:
        contratos = _ca_paginas(ca, '/v1/contratos', {
            'data_inicio': '2015-01-01', 'data_fim': (hoje + timedelta(days=5 * 365)).isoformat()}, 50)
        for c in contratos:
            x = cliente(c.get('cliente'))
            if x:
                x['contratos'] += 1
        foto['contratos'] = len(contratos)
    except ErroContaAzul as e:
        foto['contratos'] = f"não li: {str(e)[:120]}"
    return foto


def _ca_pessoas(ca):
    """CPF/CNPJ e e-mail dos clientes ({id: {documento, email}}), pela API de pessoas da Conta Azul.
    A documentação pública não mostra essa API: se ela recusar, o casamento fica só pelo nome (e a
    resposta da varredura diz o motivo)."""
    mapa = {}
    try:
        lista = _ca_paginas(ca, "/v1/pessoas", {}, 100, limite=80)
    except ErroContaAzul as e:
        return mapa, f"indisponível ({str(e)[:120]})"
    for p in lista:
        pid = str(p.get('id') or p.get('uuid') or '')
        if not pid:
            continue
        documento = next((_so_digitos(p.get(k)) for k in ('documento', 'cpf', 'cnpj', 'cpf_cnpj')
                          if _so_digitos(p.get(k))), '')
        email = p.get('email') or p.get('emails') or ''
        if isinstance(email, list):
            email = email[0] if email else ''
        if isinstance(email, dict):
            email = email.get('email') or email.get('endereco') or ''
        mapa[pid] = {'documento': documento, 'email': str(email).strip().lower()}
    return mapa, f"{len(mapa)} pessoas, {sum(1 for p in mapa.values() if p['documento'])} com CPF/CNPJ"


# =====================================================================
# A varredura: negócios do Development x clientes da Conta Azul
# =====================================================================

def _contatos(bx, ids):
    ids = sorted({int(i) for i in ids if str(i or '').isdigit() and int(i) > 0})
    comandos = {f"c{i}": ('crm.contact.list', {
        'filter': {'ID': ids[i:i + 50]},
        'select': ['ID', 'NAME', 'SECOND_NAME', 'LAST_NAME', 'EMAIL', CAMPO_CPF_CONTATO]}) for i in range(0, len(ids), 50)}
    res, erros, _ = _lote(bx, comandos) if comandos else ({}, {}, {})
    if erros:
        raise ErroBitrix(f"crm.contact.list: {json.dumps(erros, ensure_ascii=False)[:200]}")
    return {str(c['ID']): c for lista in res.values() for c in (lista or [])}


def _tags_atuais(bx, donos):
    """negócio -> [(atividade, código)] das tags abertas deste app nesses negócios.
    Filtra pelo dono, 25 negócios por comando: menos de 1 s para o Development inteiro
    (a mesma busca sem o dono, no portal todo, levou 30 s em 01/12/2026)."""
    donos = sorted({int(d) for d in donos if str(d).isdigit()})
    filtro = {'OWNER_TYPE_ID': 2, 'COMPLETED': 'N', 'PROVIDER_ID': 'CONFIGURABLE_REST_APP', 'PROVIDER_TYPE_ID': TIPO_ATIVIDADE}
    params = lambda parte: {'filter': {**filtro, 'OWNER_ID': parte}, 'order': {'ID': 'ASC'},
                            'select': ['ID', 'OWNER_ID', 'PROVIDER_PARAMS']}
    partes = {f"a{i}": donos[i:i + 25] for i in range(0, len(donos), 25)}
    res, erros, proximos = _lote(bx, {k: ('crm.activity.list', params(p)) for k, p in partes.items()}) if partes else ({}, {}, {})
    if erros:
        raise ErroBitrix(f"crm.activity.list: {json.dumps(erros, ensure_ascii=False)[:200]}")
    for k in proximos:  # mais de 50 atividades abertas num grupo: lê o grupo inteiro
        res[k] = _listar_em_lote(bx, 'crm.activity.list', params(partes[k]))
    tags = {}
    for lista in res.values():
        for a in lista or []:
            codigo = (a.get('PROVIDER_PARAMS') or {}).get('badgeCode')
            if codigo in BADGES:
                tags.setdefault(str(a['OWNER_ID']), []).append((a['ID'], codigo))
    return tags


def _indice_conta_azul(clientes, pessoas):
    """CPF/CNPJ, e-mail e nome -> os ids de cliente da Conta Azul (pode ser mais de um: cadastro repetido)."""
    por = {'CPF/CNPJ': {}, 'e-mail': {}, 'nome': {}}
    for cid, x in clientes.items():
        p = pessoas.get(cid) or {}
        if len(p.get('documento') or '') >= 11:
            por['CPF/CNPJ'].setdefault(p['documento'], set()).add(cid)
        if '@' in (p.get('email') or ''):
            por['e-mail'].setdefault(p['email'], set()).add(cid)
        nome = _nome_chave(x.get('nome'))
        if len(nome.split()) >= 2:  # só nome e sobrenome: um nome solto casaria gente demais
            por['nome'].setdefault(nome, set()).add(cid)
    return por


def _casar(negocio, contato, indice):
    """(ids da Conta Azul, como achou) para um negócio; ((), None) se não achou."""
    contato = contato or {}
    documentos = [d for d in (_so_digitos(negocio.get(CAMPO_CPF_NEGOCIO)), _so_digitos(contato.get(CAMPO_CPF_CONTATO)))
                  if len(d) >= 11]
    emails = [str(e.get('VALUE') or '').strip().lower() for e in (contato.get('EMAIL') or []) if isinstance(e, dict)]
    nome = _nome_chave(" ".join(str(contato.get(k) or '') for k in ('NAME', 'SECOND_NAME', 'LAST_NAME')))
    for como, chaves in (('CPF/CNPJ', documentos), ('e-mail', emails), ('nome', [nome] if nome else [])):
        achados = set().union(*[indice[como].get(k, set()) for k in chaves]) if chaves else set()
        if achados:
            return tuple(sorted(achados)), como
    return (), None


def _texto(situacao, vencidas, nomes, como, hoje):
    if situacao == 'inadimplente':
        n = len(vencidas)
        s = "s" if n > 1 else ""
        linhas = [f"Conta Azul: {n} parcela{s} vencida{s} sem pagamento, "
                  f"{_reais(sum(v['em_aberto'] for v in vencidas))} em aberto. "
                  f"A mais antiga venceu em {_data_br(min(v['vencimento'] for v in vencidas))}."]
    else:
        linhas = ["Conta Azul: nenhuma parcela vencida em aberto."]
    linhas.append(f"Cliente na Conta Azul: {', '.join(n for n in nomes if n) or '(sem nome)'} (achado pelo {como}).")
    linhas.append(f"Conferido em {_data_br(hoje)}. O app confere todo dia e troca a tag quando a situação muda.")
    return "\n".join(linhas)


def _cmd_por_tag(negocio_id, situacao, texto):
    b = BADGES[situacao]
    return ('crm.activity.configurable.add', {
        'ownerTypeId': 2, 'ownerId': int(negocio_id),
        'layout': {
            'icon': {'code': 'info'},
            'header': {'title': f"Financeiro: {b['value']}"},
            'body': {'logo': {'code': 'document'},
                     'blocks': {'texto_principal': {'type': 'text', 'properties': {'value': texto}}}},
        },
        'fields': {'typeId': TIPO_ATIVIDADE, 'completed': 0, 'badgeCode': b['code'], 'direction': 1},
    })


def _cmd_tirar_tag(atividade_id):
    return ('crm.activity.configurable.update', {'id': atividade_id, 'fields': {'completed': 1}})


def varrer(bx, abrir_conta_azul, simular=False, negocio=None, atualizar=False, hoje=None):
    hoje = hoje or _hoje_br()
    conta_azul = {}

    def ca():
        if 'ca' not in conta_azul:
            conta_azul['ca'] = abrir_conta_azul()
        return conta_azul['ca']

    # 1. A foto da Conta Azul (do Redis se tiver menos de 6 h e for de hoje)
    foto = None if atualizar else _redis_json(FOTO_CHAVE)
    origem = 'guardada'
    if not foto or foto.get('hoje') != hoje.isoformat():
        foto, origem = foto_conta_azul(ca(), hoje), 'lida agora'
        _redis_json_set(FOTO_CHAVE, foto, FOTO_VALIDADE_S)
    pessoas = None if atualizar else _redis_json(PESSOAS_CHAVE)
    if pessoas is None:
        mapa, info = _ca_pessoas(ca())
        pessoas = {'mapa': mapa, 'info': info}
        if mapa:  # se a API recusou, tenta de novo na próxima rodada
            _redis_json_set(PESSOAS_CHAVE, pessoas, PESSOAS_VALIDADE_S)
    clientes = foto['clientes']
    indice = _indice_conta_azul(clientes, pessoas['mapa'])

    # 2. Os negócios em andamento do Development, os contatos e as tags que já estão lá
    filtro = {'CATEGORY_ID': FUNIL_DEVELOPMENT, 'STAGE_SEMANTIC_ID': 'P'}
    if negocio:
        filtro['ID'] = negocio
    negocios = _listar_em_lote(bx, 'crm.deal.list', {
        'filter': filtro, 'order': {'ID': 'ASC'}, 'select': ['ID', 'TITLE', 'CONTACT_ID', CAMPO_CPF_NEGOCIO]})
    contatos = _contatos(bx, [n.get('CONTACT_ID') for n in negocios])
    marcados = {str(x) for x in (_redis_json(MARCADOS_CHAVE) or [])}
    donos = [negocio] if negocio else [n['ID'] for n in negocios] + sorted(marcados)
    tags_atuais = _tags_atuais(bx, donos)

    # 3. A situação de cada negócio e o que muda
    resumo = {'hoje': hoje.isoformat(), 'simular': simular,
              'conta_azul': {'foto': origem, 'clientes': len(clientes), 'parcelas': foto.get('parcelas'),
                             'contratos': foto.get('contratos'), 'pessoas': pessoas.get('info'),
                             'clientes_com_parcela_vencida': sum(1 for x in clientes.values() if x['vencidas']),
                             'chamadas': conta_azul['ca'].estado['chamadas'] if 'ca' in conta_azul else 0},
              'negocios': len(negocios), 'achados_por': {'CPF/CNPJ': 0, 'e-mail': 0, 'nome': 0},
              'adimplentes': 0, 'inadimplentes': 0, 'sem_conta_azul': 0,
              'tags': {'iguais': 0, 'novas': 0, 'trocadas': 0, 'tiradas': 0}}
    exemplos = {'inadimplente': [], 'adimplente': [], 'sem_conta_azul': []}
    comandos, detalhe = [], None
    em_andamento, com_tag = {str(n['ID']) for n in negocios}, set()
    if not negocio:  # saiu do Development (ou foi concluído): a tag sai; vem primeiro, são poucos
        for nid, atuais in tags_atuais.items():
            if nid not in em_andamento:
                comandos += [_cmd_tirar_tag(aid) for aid, _ in atuais]
                resumo['tags']['tiradas'] += 1
    for n in negocios:
        nid = str(n['ID'])
        cids, como = _casar(n, contatos.get(str(n.get('CONTACT_ID') or '')), indice)
        atuais = tags_atuais.get(nid, [])
        if not cids:
            resumo['sem_conta_azul'] += 1
            exemplos['sem_conta_azul'].append(int(nid))
            situacao, texto = None, None
        else:
            resumo['achados_por'][como] += 1
            vencidas = [v for c in cids for v in clientes[c]['vencidas']]
            situacao = 'inadimplente' if vencidas else 'adimplente'
            resumo[situacao + 's'] += 1
            exemplos[situacao].append(int(nid))
            texto = _texto(situacao, vencidas, [clientes[c]['nome'] for c in cids], como, hoje)
            com_tag.add(nid)
        if negocio:
            detalhe = {'negocio': int(nid), 'titulo': n.get('TITLE'), 'situacao': situacao or 'sem tag (não achado na Conta Azul)',
                       'achado_pelo': como, 'texto': texto, 'tags_atuais': [c for _, c in atuais]}
        if situacao and [c for _, c in atuais] == [situacao]:
            resumo['tags']['iguais'] += 1
            continue
        comandos += [_cmd_tirar_tag(aid) for aid, _ in atuais]
        if situacao:
            comandos.append(_cmd_por_tag(nid, situacao, texto))
            resumo['tags']['trocadas' if atuais else 'novas'] += 1
        elif atuais:
            resumo['tags']['tiradas'] += 1
    if detalhe:
        resumo['detalhe'] = detalhe
    elif negocio:
        resumo['detalhe'] = {'negocio': negocio, 'situacao': 'o negócio não está em andamento no 2.Development'}
    if simular:
        resumo['exemplos'] = {k: v[:30] for k, v in exemplos.items()}
        resumo['escritas_previstas'] = len(comandos)
        return resumo

    # 4. Grava (as tags precisam existir no portal antes da primeira)
    feitas, erros = 0, []
    agora = comandos[:ESCRITAS_POR_RODADA]
    if any(m == 'crm.activity.configurable.add' for m, _ in agora):
        for b in BADGES.values():
            _garantir_badge(bx, b)
    if agora:
        _, falhas, _ = _lote(bx, {f"e{i}": cmd for i, cmd in enumerate(agora)})
        feitas = len(agora) - len(falhas)
        erros = [f"{k}: {json.dumps(v, ensure_ascii=False)[:160]}" for k, v in list(falhas.items())[:10]]
    # quem tem (ou vai ter) a tag; quem saiu do Development fica na lista até a tag sair de fato
    if negocio:
        marcados |= com_tag
    else:
        saiu = {nid for nid in tags_atuais if nid not in em_andamento}
        marcados = com_tag | (saiu if feitas < len(comandos) else set())
    _redis_json_set(MARCADOS_CHAVE, sorted(marcados, key=int))
    resumo.update({'escritas': feitas, 'pendentes': len(comandos) - len(agora), 'erros': erros})
    return resumo


# =====================================================================
# Rotas
# =====================================================================

PAGINA = """<!DOCTYPE html><html><head><meta charset="UTF-8">
<script src="//api.bitrix24.com/api/v1/"></script>
<style>body{{font-family:sans-serif;max-width:640px;margin:32px auto;padding:0 16px;color:#333}}
td{{padding:4px 12px 4px 0}}</style></head><body>
<h2>Adimplência (Conta Azul)</h2>{corpo}
<script>BX24.init(function(){{BX24.installFinish();}});</script>
</body></html>"""


@app.route('/bitrix', methods=['GET', 'POST'])
def bitrix_handler():
    """Instalação e tela do aplicativo local. Só o acesso de um administrador fica guardado: é com ele
    que a varredura roda (se qualquer um que abrisse o app trocasse o acesso, ela rodaria com as
    permissões dessa pessoa)."""
    auth = request.values.get('AUTH_ID') or request.values.get('auth[access_token]')
    refresh = request.values.get('REFRESH_ID') or request.values.get('auth[refresh_token]')
    if not auth:
        return PAGINA.format(corpo="<p>Abra este aplicativo pelo Bitrix24.</p>"), 400
    bx = _bitrix({'access_token': auth})
    avisos = []
    try:
        admin = bx('user.admin').get('result') is True
    except ErroBitrix as e:
        return PAGINA.format(corpo=f"<p>Não consegui falar com o Bitrix: {html.escape(str(e))}</p>"), 502
    if admin and refresh:
        _bx_salvar({'access_token': auth, 'refresh_token': refresh})
        try:
            bx('crm.activity.type.add', {'fields': {'TYPE_ID': TIPO_ATIVIDADE, 'NAME': 'Situação financeira',
                                                    'IS_CONFIGURABLE_TYPE': 'Y'}})
        except ErroBitrix as e:
            if 'exist' not in str(e).lower():
                avisos.append(f"tipo de atividade: {e}")
        for b in BADGES.values():
            try:
                _garantir_badge(bx, b)
            except ErroBitrix as e:
                avisos.append(str(e))
    ultimo = None
    try:
        bruto = kv_store.lrange(LOG_CHAVE, 0, 0) if kv_store else []
        ultimo = json.loads(bruto[0]) if bruto else None
    except Exception:
        pass
    linhas = [
        ("Acesso ao Bitrix", "guardado" if _redis_json(BX_CHAVE_TOKENS) else "falta: um administrador precisa abrir o app"),
        ("Conta Azul", "conectada" if _redis_json(CA_CHAVE_TOKENS) else "não conectada (README.md, passo 4)"),
    ]
    if ultimo:
        linhas.append(("Última varredura", f"{ultimo.get('quando', '')[:16].replace('T', ' ')} UTC · HTTP {ultimo.get('http')}"))
        if ultimo.get('error'):
            linhas.append(("Erro", ultimo['error']))
        else:
            linhas.append(("Negócios no Development", ultimo.get('negocios')))
            linhas.append(("Adimplentes / inadimplentes / não achados",
                           f"{ultimo.get('adimplentes')} / {ultimo.get('inadimplentes')} / {ultimo.get('sem_conta_azul')}"))
    corpo = "<table>" + "".join(f"<tr><td>{html.escape(str(a))}</td><td><b>{html.escape(str(b))}</b></td></tr>"
                                for a, b in linhas) + "</table>"
    if admin:
        corpo = "<p>Acesso de administrador guardado. A varredura roda todo dia às 7h.</p>" + corpo
    if avisos:
        corpo += "<p>Atenção:</p><ul>" + "".join(f"<li>{html.escape(a)}</li>" for a in avisos) + "</ul>"
    return PAGINA.format(corpo=corpo)


@app.route('/contaazul/conectar', methods=['GET'])
def contaazul_conectar():
    """Manda para o login da Conta Azul; ela volta em /contaazul/callback com o código."""
    import secrets
    from urllib.parse import urlencode
    if not _chave_ok():
        return jsonify({"error": "chave inválida"}), 403
    if not (CA_CLIENT_ID and CA_CLIENT_SECRET):
        return jsonify({"error": "faltam CONTAAZUL_CLIENT_ID e CONTAAZUL_CLIENT_SECRET nas variáveis da Vercel"}), 503
    if not kv_store:
        return jsonify({"error": "Redis indisponível"}), 503
    estado = secrets.token_urlsafe(24)
    kv_store.set(f"contaazul:estado:{estado}", '1', ex=900)
    return redirect(CA_AUTH_URL + '?' + urlencode({
        'response_type': 'code', 'client_id': CA_CLIENT_ID, 'redirect_uri': _ca_retorno(),
        'state': estado, 'scope': CA_ESCOPO}))


@app.route('/contaazul/callback', methods=['GET'])
def contaazul_callback():
    estado, codigo = request.args.get('state') or '', request.args.get('code') or ''
    if request.args.get('error'):
        motivo = request.args.get('error_description') or request.args.get('error')
        return f"<p>A Conta Azul não autorizou: {html.escape(motivo)}</p>", 400
    if not (estado and codigo and kv_store and kv_store.delete(f"contaazul:estado:{estado}")):
        return "<p>Link vencido ou já usado. Abra /contaazul/conectar de novo.</p>", 400
    try:
        _ca_tokens_salvar(_ca_pedir_token({'grant_type': 'authorization_code', 'code': codigo, 'redirect_uri': _ca_retorno()}))
    except ErroContaAzul as e:
        return f"<p>Não deu para conectar: {html.escape(str(e))}</p>", 502
    return "<p>Conta Azul conectada. Pode fechar esta janela.</p>"


def _formato(x, nivel=0):
    """Só os nomes dos campos (e os de dentro), nunca os valores: o resultado pode ser mostrado sem expor cliente."""
    if isinstance(x, dict):
        return {k: _formato(v, nivel + 1) for k, v in sorted(x.items())} if nivel < 2 else sorted(x)
    if isinstance(x, list):
        return [_formato(x[0], nivel + 1)] if x else []
    return type(x).__name__


def diagnostico_conta_azul(ca, hoje):
    """Uma chamada pequena a cada API que a varredura usa: confere se respondem e o formato do que voltam.
    Foi o que ficou sem conferir na construção (01/12/2026), porque a documentação pública não mostra
    a API de pessoas e não diz se aceita um período de vencimento longo."""
    testes = {
        'contas_a_receber_30_dias': ('/v1/financeiro/eventos-financeiros/contas-a-receber/buscar', {
            'data_vencimento_de': (hoje - timedelta(days=30)).isoformat(), 'data_vencimento_ate': hoje.isoformat()}),
        'contas_a_receber_periodo_longo': ('/v1/financeiro/eventos-financeiros/contas-a-receber/buscar', {
            'data_vencimento_de': ADIMPLENCIA_DESDE, 'data_vencimento_ate': (hoje + timedelta(days=3 * 365)).isoformat()}),
        'contratos': ('/v1/contratos', {'data_inicio': '2015-01-01', 'data_fim': (hoje + timedelta(days=5 * 365)).isoformat()}),
        'pessoas': ('/v1/pessoas', {}),
    }
    saida = {}
    for nome, (caminho, params) in testes.items():
        try:
            j = ca(caminho, {**params, 'pagina': 1, 'tamanho_pagina': 10}) or {}
            itens = j if isinstance(j, list) else next((j[k] for k in ('itens', 'items') if isinstance(j.get(k), list)), [])
            saida[nome] = {'ok': True, 'total': None if isinstance(j, list) else j.get('itens_totais'),
                           'chaves_da_resposta': sorted(j) if isinstance(j, dict) else 'lista',
                           'formato_do_primeiro_item': _formato(itens[0]) if itens else None}
        except ErroContaAzul as e:
            saida[nome] = {'ok': False, 'erro': str(e)[:300]}
    return saida


@app.route('/contaazul/diagnostico', methods=['GET'])
def contaazul_diagnostico():
    """Depois de conectar: ?chave=... mostra se cada API da Conta Azul responde e o formato (sem valores)."""
    if not _chave_ok():
        return jsonify({"error": "chave inválida"}), 403
    try:
        return jsonify(diagnostico_conta_azul(_conta_azul(), _hoje_br()))
    except ErroContaAzul as e:
        return jsonify({"error": str(e)}), 502


@app.route('/adimplencia/varrer', methods=['GET', 'POST'])
def adimplencia_varrer():
    """O cron da Vercel chama todo dia. Na mão: ?chave=...&simular=1 (só calcula), &negocio=123
    (um negócio só), &atualizar=1 (relê a Conta Azul mesmo com a foto recente)."""
    if not _chave_ok():
        return jsonify({"error": "chave inválida"}), 403
    inicio = time.time()
    sim = lambda k: request.values.get(k) in ('1', 'true', 'sim')
    negocio = _so_digitos(request.values.get('negocio')) or None
    simular = sim('simular')
    trava = 'adimplencia:trava'
    if not simular and kv_store:
        try:
            if not kv_store.set(trava, '1', nx=True, ex=600):
                return jsonify({"status": "em_andamento", "motivo": "outra varredura está rodando"}), 409
        except Exception as e:
            print(f"Trava no Redis falhou, seguindo sem ela: {e}")
    codigo = 200
    try:
        resposta = varrer(_bitrix(), _conta_azul, simular=simular,
                          negocio=int(negocio) if negocio else None, atualizar=sim('atualizar'))
    except (ErroBitrix, ErroContaAzul) as e:
        resposta, codigo = {"error": str(e)}, 502
    except Exception as e:
        resposta, codigo = {"error": f"{type(e).__name__}: {e}"}, 500
    finally:
        if not simular and kv_store:
            try:
                kv_store.delete(trava)
            except Exception:
                pass
    resposta['segundos'] = round(time.time() - inicio, 1)
    _registrar({'quando': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'http': codigo,
                **{k: v for k, v in resposta.items() if k not in ('exemplos', 'detalhe')}})
    return jsonify(resposta), codigo


@app.route('/adimplencia/log', methods=['GET'])
def adimplencia_log():
    """As últimas 30 varreduras (só contagens, sem nomes)."""
    if not _chave_ok():
        return jsonify({"error": "chave inválida"}), 403
    try:
        return jsonify([json.loads(x) for x in (kv_store.lrange(LOG_CHAVE, 0, 29) if kv_store else [])])
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/', methods=['GET'])
def inicio():
    return "app-contaazul-notif: tag de adimplência no Bitrix24. Configuração no README.md do repositório."
