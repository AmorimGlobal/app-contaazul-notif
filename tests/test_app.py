"""Testes da varredura de adimplência, com Bitrix, Conta Azul e Redis falsos.

Rodar na raiz do repositório:  python -m unittest discover -s tests -v
"""
import json
import os
import sys
import unittest
from datetime import date
from urllib.parse import parse_qsl, urlparse, parse_qs

os.environ.update({"CRON_SECRET": "segredo-teste", "CONTAAZUL_CLIENT_ID": "cid", "CONTAAZUL_CLIENT_SECRET": "csec",
                   "APP_URL": "https://app.exemplo", "PORTAL_URL": "https://portal.exemplo",
                   "BITRIX_CLIENT_ID": "local.teste", "BITRIX_CLIENT_SECRET": "bsec", "KV_URL": ""})
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import app as A  # noqa: E402

BITRIX_REAL, CONTA_AZUL_REAL = A._bitrix, A._conta_azul

A.CA_INTERVALO = 0
HOJE = date(2026, 12, 1)


class RedisFalso:
    def __init__(self): self.d = {}
    def get(self, k): return self.d.get(k)
    def set(self, k, v, ex=None, nx=False):
        if nx and k in self.d: return None
        self.d[k] = v.encode() if isinstance(v, str) else v
        return True
    def delete(self, k): return 1 if self.d.pop(k, None) is not None else 0
    def lpush(self, k, v): self.d.setdefault(k, []).insert(0, v)
    def ltrim(self, k, a, b): self.d[k] = self.d.get(k, [])[a:b + 1]
    def lrange(self, k, a, b): return self.d.get(k, [])[a:b + 1]


def php_parse(q):
    raiz = {}
    for chave, valor in parse_qsl(q, keep_blank_values=True):
        partes = chave.replace("]", "").split("[")
        no = raiz
        for p in partes[:-1]:
            no = no.setdefault(p, {})
        no[partes[-1]] = valor
    def listas(x):
        if isinstance(x, dict):
            x = {k: listas(v) for k, v in x.items()}
            if x and all(k.isdigit() for k in x):
                return [x[k] for k in sorted(x, key=int)]
        return x
    return listas(raiz)


class BitrixFalso:
    def __init__(self, negocios, contatos, atividades):
        self.negocios, self.contatos, self.atividades = negocios, contatos, atividades
        self.badges, self.chamadas, self.proximo = {}, [], 9000

    def _pagina(self, lista, params):
        s = int(params.get('start') or 0)
        return {'result': lista[s:s + 50], 'total': len(lista), **({'next': s + 50} if s + 50 < len(lista) else {})}

    def __call__(self, metodo, params=None):
        params = params or {}
        self.chamadas.append(metodo)
        if metodo == 'batch':
            res, err = {}, {}
            for k, cmd in params['cmd'].items():
                m, q = cmd.split('?', 1)
                try:
                    r = self(m, php_parse(q))
                    res[k] = r.get('result')
                except A.ErroBitrix as e:
                    err[k] = str(e)
            return {'result': {'result': res, 'result_error': err}}
        f = params.get('filter') or {}
        if metodo == 'crm.deal.list':
            lista = [n for n in self.negocios if str(n['CATEGORY_ID']) == str(f.get('CATEGORY_ID')) and n['SEM'] == f.get('STAGE_SEMANTIC_ID')
                     and ('ID' not in f or str(n['ID']) == str(f['ID']))]
            return self._pagina(lista, params)
        if metodo == 'crm.contact.list':
            ids = {str(i) for i in (f['ID'] if isinstance(f['ID'], list) else [f['ID']])}
            return {'result': [c for c in self.contatos if str(c['ID']) in ids]}
        if metodo == 'crm.activity.list':
            lista = [a for a in self.atividades if a['COMPLETED'] == 'N' and str(a['OWNER_TYPE_ID']) == str(f.get('OWNER_TYPE_ID'))
                     and a['PROVIDER_TYPE_ID'] == f.get('PROVIDER_TYPE_ID')
                     and ('OWNER_ID' not in f or str(a['OWNER_ID']) in {str(x) for x in (f['OWNER_ID'] if isinstance(f['OWNER_ID'], list) else [f['OWNER_ID']])})]
            return self._pagina([{'ID': a['ID'], 'OWNER_ID': a['OWNER_ID'], 'PROVIDER_PARAMS': a['PROVIDER_PARAMS']} for a in lista], params)
        if metodo == 'crm.activity.configurable.add':
            code = params['fields']['badgeCode']
            if code not in self.badges:
                raise A.ErroBitrix('badge inexistente')
            self.proximo += 1
            self.atividades.append({'ID': str(self.proximo), 'OWNER_ID': str(params['ownerId']), 'OWNER_TYPE_ID': str(params['ownerTypeId']),
                                    'COMPLETED': 'N', 'PROVIDER_PARAMS': {'badgeCode': code}, 'layout': params['layout'],
                                    'PROVIDER_TYPE_ID': params['fields']['typeId']})
            return {'result': {'activity': {'id': self.proximo}}}
        if metodo == 'crm.activity.configurable.update':
            for a in self.atividades:
                if str(a['ID']) == str(params['id']):
                    a['COMPLETED'] = 'Y' if str(params['fields']['completed']) == '1' else 'N'
            return {'result': True}
        if metodo == 'crm.activity.badge.get':
            return {'result': {'badge': self.badges.get(params['code'])}}
        if metodo == 'crm.activity.badge.add':
            self.badges[params['code']] = dict(params)
            return {'result': True}
        raise AssertionError('método inesperado ' + metodo)

    def abertas(self, nid):
        return sorted(a['PROVIDER_PARAMS']['badgeCode'] for a in self.atividades
                      if a['COMPLETED'] == 'N' and str(a['OWNER_ID']) == str(nid) and str(a['OWNER_TYPE_ID']) == '2')


def parcela(cid, nome, venc, status, nao_pago, total=500):
    return {'id': f"p-{cid}-{venc}", 'data_vencimento': venc, 'status': 'X', 'status_traduzido': status,
            'total': total, 'nao_pago': nao_pago, 'pago': total - nao_pago, 'cliente': {'id': cid, 'nome': nome}}


PARCELAS = [
    parcela('A', 'Maria Souza', '2026-10-05', 'ATRASADO', 500),
    parcela('A', 'Maria Souza', '2026-11-05', 'RECEBIDO_PARCIAL', 1000, total=1200),
    parcela('A', 'Maria Souza', '2026-12-05', 'EM_ABERTO', 500),          # ainda não venceu
    parcela('B', 'Bruno Lima', '2026-11-10', 'RECEBIDO', 0),
    parcela('B', 'Bruno Lima', '2026-12-01', 'EM_ABERTO', 500),           # vence hoje: não está vencida
    parcela('B', 'Bruno Lima', '2026-09-10', 'RENEGOCIADO', 500),         # renegociada não conta
    parcela('D1', 'Carla Dias', '2026-06-01', 'RECEBIDO', 0),
    parcela('D2', 'Carla  Dias', '2025-03-01', 'PERDIDO', 300),            # o mesmo cliente cadastrado de novo, com parcela perdida
    parcela('E', 'Eva', '2026-01-01', 'ATRASADO', 100),                   # só um nome: não casa por nome
]
CONTRATOS = [{'id': 'k1', 'status': 'ATIVO', 'cliente': {'id': 'C', 'nome': 'José da Silva'}}]
PESSOAS = [{'id': 'A', 'nome': 'Maria Souza', 'documento': '123.456.789-09', 'email': 'maria@x.com'},
           {'id': 'B', 'nome': 'Bruno Lima', 'documento': '', 'email': 'Bruno@X.com'}]


class ContaAzulFalsa:
    def __init__(self, pessoas_ok=True, so_um_ano=False):
        self.janelas, self.pessoas_ok, self.so_um_ano = [], pessoas_ok, so_um_ano
        self.estado = {'chamadas': 0}

    def __call__(self, caminho, params=None):
        self.estado['chamadas'] += 1
        p = params or {}
        if caminho.endswith('/contas-a-receber/buscar'):
            de, ate = p['data_vencimento_de'], p['data_vencimento_ate']
            if self.so_um_ano and (date.fromisoformat(ate) - date.fromisoformat(de)).days > 366:
                raise A.ErroContaAzul(caminho + ': HTTP 400 {"error":"intervalo maior que 1 ano"}')
            self.janelas.append((de, ate))
            itens = [x for x in PARCELAS if de <= x['data_vencimento'] <= ate]
            return {'itens_totais': len(itens), 'itens': itens[(p['pagina'] - 1) * p['tamanho_pagina']:p['pagina'] * p['tamanho_pagina']]}
        if caminho == '/v1/contratos':
            return {'itens_totais': len(CONTRATOS), 'items': CONTRATOS if p['pagina'] == 1 else []}
        if caminho == '/v1/pessoas':
            if not self.pessoas_ok:
                raise A.ErroContaAzul('/v1/pessoas: HTTP 404 Not Found')
            return {'itens_totais': len(PESSOAS), 'itens': PESSOAS if p['pagina'] == 1 else []}
        raise AssertionError(caminho)


def neg(i, contato=None, cpf='', cat=1, sem='P'):
    return {'ID': str(i), 'TITLE': f"Negócio {i}", 'CONTACT_ID': contato, 'CATEGORY_ID': cat, 'SEM': sem, A.CAMPO_CPF_NEGOCIO: cpf}


def ativ(i, dono, code, tipo='ADIMPLENCIA'):
    return {'ID': str(i), 'OWNER_ID': str(dono), 'OWNER_TYPE_ID': '2', 'COMPLETED': 'N', 'PROVIDER_PARAMS': {'badgeCode': code},
            'PROVIDER_TYPE_ID': tipo}


def cenario():
    negocios = [neg(1, 11), neg(2, 12), neg(3, 13), neg(4, 14), neg(5, 15), neg(6, None, cpf='12345678909'),
                neg(7, 17), neg(99, 11, sem='S')] + [neg(100 + i) for i in range(120)]
    contatos = [
        {'ID': '11', 'NAME': 'Maria', 'LAST_NAME': 'S.', 'EMAIL': [], A.CAMPO_CPF_CONTATO: '123.456.789-09'},
        {'ID': '12', 'NAME': 'Fulano', 'LAST_NAME': 'Qualquer', 'EMAIL': [{'VALUE': 'bruno@x.com', 'VALUE_TYPE': 'WORK'}]},
        {'ID': '13', 'NAME': 'José', 'SECOND_NAME': 'da', 'LAST_NAME': 'Silva', 'EMAIL': []},
        {'ID': '14', 'NAME': 'Ninguém', 'LAST_NAME': 'Achado', 'EMAIL': []},
        {'ID': '15', 'NAME': 'Carla', 'LAST_NAME': 'Dias', 'EMAIL': []},
        {'ID': '17', 'NAME': 'Eva', 'LAST_NAME': '', 'EMAIL': []},
    ]
    atividades = [ativ(501, 2, 'adimplente'), ativ(502, 1, 'adimplente'), ativ(503, 4, 'inadimplente'),
                  ativ(504, 99, 'adimplente'), ativ(505, 3, 'quente', 'LEAD_SCORE')]
    return BitrixFalso(negocios, contatos, atividades)


class Testes(unittest.TestCase):
    def setUp(self):
        A.kv_store = RedisFalso()
        A._redis_json_set(A.MARCADOS_CHAVE, ['99'])

    def test_regra_da_parcela(self):
        v = lambda p: A._parcela_vencida(p, HOJE)
        self.assertTrue(v(parcela('x', 'n', '2026-11-30', 'ATRASADO', 10)))
        self.assertFalse(v(parcela('x', 'n', '2026-12-01', 'EM_ABERTO', 10)), "vence hoje: ainda não")
        self.assertTrue(v(parcela('x', 'n', '2026-11-01', 'EM_ABERTO', 10)), "status atrasado na API ou não, venceu e não pagou")
        self.assertFalse(v(parcela('x', 'n', '2026-11-01', 'RECEBIDO', 0)))
        self.assertFalse(v(parcela('x', 'n', '2026-11-01', 'RENEGOCIADO', 10)))
        self.assertTrue(v(parcela('x', 'n', '2026-11-01', 'RECEBIDO_PARCIAL', 10)))
        self.assertTrue(v(parcela('x', 'n', '2026-11-01', 'PERDIDO', 10)))
        self.assertFalse(v(parcela('x', 'n', '2026-11-01', 'ATRASADO', 0)))

    def test_periodo_todo_numa_chamada(self):
        ca = ContaAzulFalsa()
        itens = A._ca_receber(ca, date(2020, 1, 1), date(2029, 11, 30))
        self.assertEqual((ca.janelas, len(itens)), ([('2020-01-01', '2029-11-30')], len(PARCELAS)))

    def test_janelas_de_um_ano_se_a_conta_azul_recusar(self):
        ca = ContaAzulFalsa(so_um_ano=True)
        itens = A._ca_receber(ca, date(2020, 1, 1), date(2029, 11, 30))
        self.assertEqual(len(itens), len(PARCELAS))
        self.assertGreater(len(ca.janelas), 9)
        self.assertEqual(ca.janelas[0][0], '2020-01-01')
        self.assertEqual(ca.janelas[-1][1], '2029-11-30')
        for (d1, a1), (d2, _) in zip(ca.janelas, ca.janelas[1:]):
            self.assertEqual((date.fromisoformat(d2) - date.fromisoformat(a1)).days, 1, "sem buraco nem sobreposição")
        for d, a in ca.janelas:
            self.assertLessEqual((date.fromisoformat(a) - date.fromisoformat(d)).days, 365)

    def test_simular_nao_grava_e_casa_certo(self):
        bx = cenario()
        r = A.varrer(bx, ContaAzulFalsa, simular=True, hoje=HOJE)
        self.assertEqual(r['negocios'], 127)
        self.assertEqual(r['achados_por'], {'CPF/CNPJ': 2, 'e-mail': 1, 'nome': 2})
        self.assertEqual(sorted(r['exemplos']['inadimplente']), [1, 5, 6])
        self.assertEqual(sorted(r['exemplos']['adimplente']), [2, 3])
        self.assertIn(7, r['exemplos']['sem_conta_azul'], "um nome solto ('Eva') não casa")
        self.assertIn(4, r['exemplos']['sem_conta_azul'])
        self.assertEqual(r['tags'], {'iguais': 1, 'novas': 3, 'trocadas': 1, 'tiradas': 2})
        self.assertNotIn('configurable.add', " ".join(bx.chamadas))
        self.assertEqual(r['conta_azul']['clientes_com_parcela_vencida'], 3)
        self.assertNotIn('Maria', json.dumps(r, ensure_ascii=False), "o resumo não leva nome de cliente")

    def test_grava_troca_tira_e_depois_fica_quieto(self):
        bx = cenario()
        r = A.varrer(bx, ContaAzulFalsa, hoje=HOJE)
        self.assertEqual((r['escritas'], r['pendentes'], r['erros']), (7, 0, []))
        self.assertEqual(set(bx.badges), {'adimplente', 'inadimplente'})
        self.assertEqual(bx.badges['inadimplente']['type'], 'failure')
        self.assertEqual(bx.abertas(1), ['inadimplente'])
        self.assertEqual(bx.abertas(2), ['adimplente'])
        self.assertEqual(bx.abertas(3), ['adimplente', 'quente'], "a tag de classificação (app-bitrix-lead) fica")
        self.assertEqual({a['PROVIDER_TYPE_ID'] for a in bx.atividades if int(a['ID']) > 9000}, {'ADIMPLENCIA'})
        self.assertEqual(bx.abertas(4), [])
        self.assertEqual(bx.abertas(99), [], "saiu do Development: perde a tag")
        self.assertEqual(bx.abertas(5), ['inadimplente'], "cadastro repetido na Conta Azul: vale o pior")
        texto = next(a for a in bx.atividades if a['OWNER_ID'] == '1' and a['COMPLETED'] == 'N')['layout']
        valor = texto['body']['blocks']['texto_principal']['properties']['value']
        self.assertIn("2 parcelas vencidas sem pagamento, R$ 1.500,00 em aberto. A mais antiga venceu em 05/10/2026.", valor)
        self.assertIn("achado pelo CPF/CNPJ", valor)
        self.assertEqual(texto['header']['title'], 'Financeiro: Inadimplente')
        r2 = A.varrer(bx, ContaAzulFalsa, hoje=HOJE)
        self.assertEqual((r2['escritas'], r2['tags']['iguais'], r2['conta_azul']['foto']), (0, 5, 'guardada'))
        self.assertEqual(A._redis_json(A.MARCADOS_CHAVE), ['1', '2', '3', '5', '6'])
        # o negócio 2 é concluído: na rodada seguinte perde a tag, e sai da lista
        next(n for n in bx.negocios if n['ID'] == '2')['SEM'] = 'S'
        r3 = A.varrer(bx, ContaAzulFalsa, hoje=HOJE)
        self.assertEqual((r3['escritas'], r3['tags']['tiradas']), (1, 1))
        self.assertEqual(bx.abertas(2), [])
        self.assertEqual(A._redis_json(A.MARCADOS_CHAVE), ['1', '3', '5', '6'])
        lotes = [c for c in bx.chamadas if c == 'batch']
        self.assertTrue(lotes, "as buscas e as escritas vão em lote")

    def test_sem_api_de_pessoas_casa_pelo_nome(self):
        bx = cenario()
        r = A.varrer(bx, lambda: ContaAzulFalsa(pessoas_ok=False), simular=True, hoje=HOJE)
        self.assertIn('indisponível', r['conta_azul']['pessoas'])
        self.assertEqual(r['achados_por'], {'CPF/CNPJ': 0, 'e-mail': 0, 'nome': 2})
        self.assertIsNone(A._redis_json(A.PESSOAS_CHAVE), "tenta as pessoas de novo na próxima")

    def test_um_negocio_so(self):
        bx = cenario()
        r = A.varrer(bx, ContaAzulFalsa, simular=True, negocio=1, hoje=HOJE)
        self.assertEqual(r['detalhe']['situacao'], 'inadimplente')
        self.assertEqual(r['detalhe']['tags_atuais'], ['adimplente'])
        r = A.varrer(bx, ContaAzulFalsa, simular=True, negocio=99, hoje=HOJE)
        self.assertIn('não está em andamento', r['detalhe']['situacao'])

    def test_diagnostico_mostra_formato_sem_valores(self):
        r = A.diagnostico_conta_azul(ContaAzulFalsa(pessoas_ok=False), HOJE)
        self.assertTrue(r['contas_a_receber_periodo_longo']['ok'])
        self.assertFalse(r['pessoas']['ok'])
        self.assertIn('HTTP 404', r['pessoas']['erro'])
        formato = r['contas_a_receber_periodo_longo']['formato_do_primeiro_item']
        self.assertEqual(formato['cliente'], {'id': 'str', 'nome': 'str'})
        self.assertEqual(formato['nao_pago'], 'int')
        texto = json.dumps(r, ensure_ascii=False)
        self.assertNotIn('Maria', texto, "nenhum valor de cliente sai no diagnóstico")
        self.assertEqual(A.app.test_client().get('/contaazul/diagnostico').status_code, 403)

    def test_rotas_pedem_a_chave(self):
        c = A.app.test_client()
        self.assertEqual(c.get('/adimplencia/varrer').status_code, 403)
        self.assertEqual(c.get('/adimplencia/varrer?chave=errada').status_code, 403)
        self.assertEqual(c.get('/adimplencia/log').status_code, 403)
        self.assertEqual(c.get('/contaazul/conectar').status_code, 403)
        bx = cenario()
        A._bitrix, A._conta_azul = (lambda *a, **k: bx), ContaAzulFalsa
        self.addCleanup(setattr, A, '_bitrix', BITRIX_REAL)
        self.addCleanup(setattr, A, '_conta_azul', CONTA_AZUL_REAL)
        r = c.get('/adimplencia/varrer?simular=1', headers={'Authorization': 'Bearer segredo-teste'})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        r = c.get('/adimplencia/varrer?chave=segredo-teste')
        self.assertEqual((r.status_code, r.get_json()['escritas']), (200, 7))
        log = c.get('/adimplencia/log?chave=segredo-teste').get_json()
        self.assertEqual(len(log), 2)
        self.assertNotIn('Maria', json.dumps(log, ensure_ascii=False))
        os.environ['CRON_SECRET'] = ''
        try:
            self.assertEqual(c.get('/adimplencia/varrer?chave=').status_code, 403, "sem CRON_SECRET ninguém entra")
        finally:
            os.environ['CRON_SECRET'] = 'segredo-teste'

    def test_conectar_e_callback(self):
        c = A.app.test_client()
        r = c.get('/contaazul/conectar?chave=segredo-teste')
        self.assertEqual(r.status_code, 302)
        u = urlparse(r.headers['Location'])
        q = parse_qs(u.query)
        self.assertEqual(u.netloc, 'auth.contaazul.com')
        self.assertEqual(q['redirect_uri'], ['https://app.exemplo/contaazul/callback'])
        self.assertEqual(q['scope'], ['openid profile aws.cognito.signin.user.admin'])
        estado = q['state'][0]
        enviados = []

        class Resp:
            status_code, text = 200, ''
            def json(self): return {'access_token': 'AT', 'refresh_token': 'RT', 'expires_in': 3600}
        orig = A.requests.post
        A.requests.post = lambda url, data=None, headers=None, timeout=None: (enviados.append((url, data, headers)), Resp())[1]
        try:
            self.assertEqual(c.get('/contaazul/callback?state=outro&code=x').status_code, 400)
            r = c.get(f'/contaazul/callback?state={estado}&code=COD')
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
            self.assertEqual(c.get(f'/contaazul/callback?state={estado}&code=COD').status_code, 400, "o mesmo link não vale duas vezes")
        finally:
            A.requests.post = orig
        url, data, headers = enviados[0]
        self.assertEqual(url, 'https://auth.contaazul.com/oauth2/token')
        self.assertEqual(data['grant_type'], 'authorization_code')
        self.assertTrue(headers['Authorization'].startswith('Basic '))
        self.assertEqual(json.loads(A.kv_store.get(A.CA_CHAVE_TOKENS))['refresh_token'], 'RT')

    def test_chamador_renova_token_e_espera_no_429(self):
        import time as _t
        A.kv_store.set(A.CA_CHAVE_TOKENS, json.dumps({'access_token': 'velho', 'refresh_token': 'RT1', 'expira_em': _t.time() + 999}))
        respostas = [(401, {}), (429, {}), (200, {'itens': []})]
        vistos, renovados = [], []

        class R:
            def __init__(self, s, j): self.status_code, self._j, self.content, self.text = s, j, b'x', ''
            def json(self): return self._j

        def get(url, params=None, headers=None, timeout=None):
            vistos.append(headers['Authorization'])
            return R(*respostas.pop(0))

        def post(url, data=None, headers=None, timeout=None):
            renovados.append(data)
            return R(200, {'access_token': 'novo', 'expires_in': 3600})
        og, op, os_ = A.requests.get, A.requests.post, _t.sleep
        A.requests.get, A.requests.post, _t.sleep = get, post, (lambda s: None)
        try:
            ca = A._conta_azul()
            self.assertEqual(ca('/v1/x'), {'itens': []})
        finally:
            A.requests.get, A.requests.post, _t.sleep = og, op, os_
        self.assertEqual(vistos, ['Bearer velho', 'Bearer novo', 'Bearer novo'])
        self.assertEqual(renovados[0]['grant_type'], 'refresh_token')
        self.assertEqual(json.loads(A.kv_store.get(A.CA_CHAVE_TOKENS))['refresh_token'], 'RT1', "sem refresh novo, guarda o anterior")


class PortalFalso:
    """Responde às chamadas HTTP que o app faz ao Bitrix (requests.post/get), para a instalação e a renovação."""
    def __init__(self, admin=True, token_valido='T1'):
        self.admin, self.token_valido, self.chamadas, self.renovacoes = admin, token_valido, [], []

    def post(self, url, json=None, timeout=None, **_):
        metodo = url.rsplit('/rest/', 1)[1]
        self.chamadas.append((metodo, json.get('auth')))
        if json.get('auth') != self.token_valido:
            return Resp({'error': 'expired_token'}, 401)
        respostas = {'user.admin': self.admin, 'crm.activity.type.add': True,
                     'crm.activity.badge.get': {'badge': None}, 'crm.activity.badge.add': True, 'profile': {'ID': '1'}}
        return Resp({'result': respostas[metodo]})

    def get(self, url, params=None, timeout=None, **_):
        self.renovacoes.append(params)
        self.token_valido = 'T2'
        return Resp({'access_token': 'T2', 'refresh_token': 'R2'})


class Resp:
    def __init__(self, j, status=200):
        self._j, self.status_code, self.content, self.text = j, status, b'x', ''

    def json(self):
        return self._j


class TestesBitrix(unittest.TestCase):
    def setUp(self):
        A.kv_store = RedisFalso()
        self.orig = (A.requests.post, A.requests.get)
        self.addCleanup(lambda: setattr(A.requests, 'post', self.orig[0]) or setattr(A.requests, 'get', self.orig[1]))

    def usar(self, portal):
        A.requests.post, A.requests.get = portal.post, portal.get

    def test_instalacao_por_administrador_guarda_o_acesso_e_registra_tipo_e_tags(self):
        portal = PortalFalso(admin=True)
        self.usar(portal)
        r = A.app.test_client().post('/bitrix', data={'AUTH_ID': 'T1', 'REFRESH_ID': 'R1', 'member_id': 'm'})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertIn('BX24.installFinish', r.get_data(as_text=True))
        self.assertEqual(json.loads(A.kv_store.get(A.BX_CHAVE_TOKENS)), {'access_token': 'T1', 'refresh_token': 'R1'})
        metodos = [m for m, _ in portal.chamadas]
        self.assertIn('crm.activity.type.add', metodos)
        self.assertEqual(metodos.count('crm.activity.badge.add'), 2)

    def test_quem_nao_e_administrador_so_ve_a_situacao(self):
        A.kv_store.set(A.BX_CHAVE_TOKENS, json.dumps({'access_token': 'ADM', 'refresh_token': 'RADM'}))
        self.usar(PortalFalso(admin=False))
        r = A.app.test_client().post('/bitrix', data={'AUTH_ID': 'T1', 'REFRESH_ID': 'R1'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(json.loads(A.kv_store.get(A.BX_CHAVE_TOKENS))['access_token'], 'ADM', "o acesso do admin continua")
        self.assertIn('não conectada', r.get_data(as_text=True))
        self.assertEqual(A.app.test_client().get('/bitrix').status_code, 400)

    def test_acesso_vencido_renova_e_guarda_o_refresh_novo(self):
        A.kv_store.set(A.BX_CHAVE_TOKENS, json.dumps({'access_token': 'T1', 'refresh_token': 'R1'}))
        portal = PortalFalso(token_valido='T-que-ja-venceu')
        self.usar(portal)
        bx = A._bitrix()
        self.assertEqual(bx('profile')['result'], {'ID': '1'})
        self.assertEqual(portal.renovacoes[0]['refresh_token'], 'R1')
        self.assertEqual(portal.renovacoes[0]['client_id'], 'local.teste')
        self.assertEqual(json.loads(A.kv_store.get(A.BX_CHAVE_TOKENS)), {'access_token': 'T2', 'refresh_token': 'R2'})

    def test_sem_instalacao_a_varredura_explica(self):
        r = A.app.test_client().get('/adimplencia/varrer?chave=segredo-teste')
        self.assertEqual(r.status_code, 502)
        self.assertIn('não foi instalado', r.get_json()['error'])


if __name__ == '__main__':
    unittest.main(verbosity=1)
