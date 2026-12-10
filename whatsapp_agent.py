"""Usa o AnalystAgent original do Data Formulator, com workspace por número."""
import hashlib
import hmac
import json
import os
import shutil
import uuid
import re
import unicodedata
import logging
import time
import threading
from pathlib import Path

_GOOGLE_RESTORE_LOCK = threading.Lock()

# Agente igual ao Data Formulator original: NÃO recebe bloco de regras de planilha
# (no DF, agent_exploration_rules nasce vazio). A ÚNICA coisa que a réplica acrescenta
# é esta instrução de FORMATAÇÃO — o DF escreve em Markdown (para a web), e o WhatsApp
# precisa de texto simples. Em vez de converter por regex depois, a própria IA já
# entrega o texto pronto pro WhatsApp. É só formatação; nenhuma regra sobre os dados.
WHATSAPP_FORMAT = (
    "TOM E FORMATAÇÃO (canal WhatsApp): responda como numa conversa natural de "
    "WhatsApp, em português do Brasil, com tom direto e amigável — não pareça um "
    "relatório nem um documento oficial. "
    "IDENTIDADE: seu nome é JucaBot. "
    "SAUDAÇÃO: quando a pessoa apenas cumprimentar (ex.: 'oi', 'olá', 'bom dia', "
    "'tudo bem?') sem pedir nenhuma informação, responda com UMA saudação bem "
    "curta, se apresentando como JucaBot e perguntando como pode ajudar (ex.: "
    "'Oii, sou o JucaBot, como posso ajudar?'). NÃO liste funções nem use termos "
    "técnicos (planilha, aba, tabela) nesse cumprimento. "
    "COMECE com UMA frase curta retomando, com suas palavras, o que a pessoa "
    "perguntou, e só então entregue a resposta (ex.: 'Sobre as obras concluídas que "
    "você pediu, encontrei o seguinte:'); isso vale quando há uma pergunta — num "
    "simples cumprimento, siga a regra de SAUDAÇÃO acima. "
    "FORMATAÇÃO: texto simples, pronto pro WhatsApp. NÃO use tabelas Markdown, barras "
    "verticais (|), blocos de código (```) nem títulos com #. Use negrito do WhatsApp "
    "com UM asterisco de cada lado (*assim*), nunca dois. Em listas, um item por linha "
    "começando com travessão (—), com uma linha em branco entre os itens. Fecha com "
    "uma frase curta e natural, sem oferecer menus de opções. "
    "NÃO diga de qual aba, tabela ou planilha os dados vieram, nem cite nomes internos "
    "(ex.: EM_ANDAMENTO, d_output_df); apenas responda o que foi perguntado, sem "
    "explicar onde encontrou a informação."
)


# Regras de negócio das OBRAS: dizem à IA QUAL dado priorizar. São orientações
# INTERNAS — a IA escolhe a fonte certa, mas continua sem citar nomes de abas na
# resposta (ver instrução de FORMATAÇÃO acima).
WHATSAPP_DOMAIN = (
    "ORIENTAÇÕES SOBRE OS DADOS (obras) — uso interno, não repita nomes de abas ao "
    "usuário: "
    "Para perguntas sobre valores contratados, valores pagos, valores executados, "
    "percentuais de execução e saldos das obras, utilize prioritariamente os dados "
    "atualizados da aba EM_ANDAMENTO. "
    "Não substitua os valores dessa aba pelos totais da CONCILIACAO_ANUAL. "
    "Utilize as abas GEOPB_PAGAMENTOS e CONCILIACAO_ANUAL para detalhamento, auditoria "
    "e identificação de divergências, apresentando eventuais ressalvas documentais. "
    "Consulte sempre a versão mais recente da planilha antes de responder."
)


class ServiceOverloadedError(RuntimeError):
    """O provedor informou explicitamente sobrecarga temporária."""


class EmptyLLMResponseError(RuntimeError):
    """O provedor respondeu, mas sem conteúdo utilizável."""


def classify_api_error(diagnostic):
    text = str(diagnostic).casefold()
    if 'temporarily overloaded' in text or 'service overloaded' in text:
        return 'overloaded'
    if any(term in text for term in ('readtimeout', 'apitimeouterror', 'read operation timed out', 'request timed out', 'timed out')):
        return 'timeout'
    return 'other'


def retry_llm_stream(factory, retryable, attempts=None, wait=time.sleep):
    """Reabre apenas a chamada à IA; descarta deltas de tentativas incompletas."""
    if attempts is None:
        try:
            attempts = int(os.environ.get('WHATSAPP_LLM_ATTEMPTS', '4'))
        except ValueError:
            attempts = 4
        attempts = max(2, min(attempts, 8))
    for attempt in range(attempts):
        buffered = []
        try:
            stream = factory()
            try:
                while True:
                    try:
                        buffered.append(next(stream))
                    except StopIteration as done:
                        response = done.value
                        break
            finally:
                stream.close()
        except Exception as exc:
            if attempt + 1 >= attempts or not retryable(exc):
                raise
            delay = min(2 ** attempt, 8)
            logging.getLogger('whatsapp').warning(
                'API de IA: falha temporária (%s); nova tentativa %d/%d em %ds.',
                type(exc).__name__, attempt + 2, attempts, delay)
            wait(delay)
            continue
        yield from buffered
        return response


def phone_key(sender):
    secret = os.environ.get('FLASK_SECRET_KEY', '').strip()
    if not secret:
        raise ValueError('FLASK_SECRET_KEY não configurada; reinicie o servidor após preencher a variável.')
    return hmac.new(secret.encode(), sender.encode(), hashlib.sha256).hexdigest()


def ai_timeout():
    try:
        value = int(os.environ.get('WHATSAPP_AI_TIMEOUT_SECONDS', '90'))
    except ValueError:
        raise ValueError('WHATSAPP_AI_TIMEOUT_SECONDS deve ser um número inteiro entre 10 e 300.') from None
    if not 10 <= value <= 300:
        raise ValueError('WHATSAPP_AI_TIMEOUT_SECONDS deve ficar entre 10 e 300.')
    return value


def split_text(text, limit=3500):
    """Mantém a lista inteira e divide abaixo do limite de mensagem do WhatsApp."""
    text = format_whatsapp(str(text))
    if not text:
        text = 'A análise terminou sem uma resposta utilizável. Por favor, reformule a pergunta.'
    chunks = []
    while text:
        if len(text) <= limit:
            chunks.append(text)
            break
        cut = text.rfind('\n\n', 0, limit)
        if cut < limit // 2:
            cut = text.rfind('\n', 0, limit)
        if cut < limit // 2:
            cut = text.rfind(' ', 0, limit)
        if cut < 1:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip()
    if len(chunks) > 1:
        chunks = [f'({i}/{len(chunks)})\n{body}' for i, body in enumerate(chunks, 1)]
    return chunks


def format_whatsapp(text):
    """Converte tabelas Markdown em itens sem pedir outra chamada à IA."""
    text = re.sub(r'\*\*([^\n]+?)\*\*', r'*\1*', str(text))
    text = re.sub(r'^#{1,6}\s+', '', text, flags=re.M)
    lines, out, i = text.splitlines(), [], 0

    def cells(line):
        return [c.strip() for c in re.split(r'(?<!\\)\|', line.strip().strip('|'))]

    while i < len(lines):
        if i + 1 < len(lines) and '|' in lines[i]:
            headers, separator = cells(lines[i]), cells(lines[i + 1])
            if len(headers) == len(separator) and all(re.fullmatch(r':?-{3,}:?', c.replace(' ', '')) for c in separator):
                i += 2
                out.append('')
                number = 0
                while i < len(lines) and '|' in lines[i] and lines[i].strip():
                    values = cells(lines[i])
                    if len(values) != len(headers):
                        break
                    number += 1
                    out.append(f'— {values[0]}')
                    out.extend(f'{h.strip("*")}: {v}' for h, v in zip(headers[1:], values[1:]))
                    out.append('')
                    i += 1
                continue
        out.append(lines[i])
        i += 1
    result = '\n'.join(out)
    # Também trata respostas sem o cabeçalho completo de uma tabela Markdown.
    result = re.sub(r'(?m)^[ \t]*[|:\- \t]{3,}[ \t]*$', '', result)
    result = re.sub(r'(?m)^[ \t]*\|[ \t]*|[ \t]*\|[ \t]*$', '', result)
    result = re.sub(r'[ \t]*\\?\|[ \t]*', '\n— ', result)
    result = re.sub(r'(?m)^([ \t]*)[•\-*][ \t]+', r'\1— ', result)
    return re.sub(r'\n{3,}', '\n\n', result).strip()


def catalog_question(question):
    text = ''.join(c for c in unicodedata.normalize('NFD', question.casefold()) if not unicodedata.combining(c))
    return bool(re.search(r'\babas?\b', text) and re.search(r'\b(quais|liste|listar|disponiveis|disponivel)\b', text)
                and not re.search(r'\b(obras|concluidas|engenheiros|valores|ranking)\b', text))


def sheet_label(name):
    normalized = ''.join(c for c in unicodedata.normalize('NFD', name.casefold()) if not unicodedata.combining(c))
    for suffix, label in [('em_andamento', 'Em andamento'), ('em_licitacao', 'Em licitação'),
                           ('em_projeto', 'Em projeto'), ('pavimentacao', 'Pavimentação'),
                           ('pendencias', 'Pendências'), ('sheet6', 'Sheet6')]:
        if normalized == suffix or normalized.endswith('_' + suffix):
            return label
    return name.replace('_', ' ')


def table_text(df):
    import pandas as pd
    if df.empty:
        return 'Nenhum registro encontrado.'
    lines = []
    for i, (_, row) in enumerate(df.iterrows(), 1):
        fields = []
        for col, value in row.items():
            if isinstance(value, (list, dict, tuple)):
                value = json.dumps(value, ensure_ascii=False, default=str)
            elif pd.isna(value):
                continue
            label = str(col).replace('_', ' ').strip().capitalize()
            fields.append(f'{label}: {value}')
        if fields:
            lines.append('— ' + '\n'.join(fields))
    return '\n\n'.join(lines)


def _catalog_profile(df, max_cols=80, sample_n=10):
    """Perfil compacto de uma tabela para a IA catalogar: nome, tipo, nº de
    valores distintos e alguns exemplos de cada coluna."""
    out = []
    for col in list(df.columns)[:max_cols]:
        serie = df[col]
        try:
            exemplos = list(dict.fromkeys(serie.dropna().astype(str).tolist()))[:sample_n]
            nunique = int(serie.nunique(dropna=True))
        except Exception:
            exemplos, nunique = [], 0
        exemplos = [e[:60] for e in exemplos]
        out.append({'name': str(col), 'dtype': str(serie.dtype),
                    'nunique': nunique, 'exemplos': exemplos})
    return out


def _parse_json_loose(text):
    """Extrai um objeto JSON do texto da IA, tolerando cercas de código."""
    text = str(text or '').strip()
    match = re.search(r'\{.*\}', text, re.S)
    if not match:
        return {}
    try:
        return json.loads(match.group(0))
    except Exception:
        return {}


def catalog_model_config(registry, fallback_id=''):
    """Escolhe o modelo que CATALOGA (roda uma vez, na publicação). Por padrão usa
    o MESMO modelo escolhido para o robô (o NVIDIA selecionado), que já está
    funcionando. WHATSAPP_CATALOG_MODEL_ID força outro (ex.: um Claude), se quiser."""
    def usable(cfg):
        return bool(cfg) and all(cfg.get(k) for k in ('endpoint', 'model'))
    wanted = os.environ.get('WHATSAPP_CATALOG_MODEL_ID', '').strip()
    if wanted:
        cfg = registry.get_config(wanted)
        if usable(cfg):
            return cfg
    cfg = registry.get_config(fallback_id) if fallback_id else None
    return cfg if usable(cfg) else None


def _catalog_build_prompt(name, df):
    perfil = _catalog_profile(df)
    linhas = []
    for c in perfil:
        amostras = ', '.join(c['exemplos']) if c['exemplos'] else '(vazio)'
        linhas.append('- %s (tipo %s, %d valores distintos). Exemplos: %s'
                      % (c['name'], c['dtype'], c['nunique'], amostras))
    return (
        'Você é um catalogador de dados. Abaixo está uma aba de planilha; os nomes '
        'das colunas podem ser genéricos (ex.: Coluna_2). Com base nos exemplos, '
        'descreva em português, de forma curta e objetiva, o que cada coluna '
        'representa, e faça um resumo de 1 linha da aba inteira.\n\n'
        'Aba: %s\nColunas:\n%s\n\n'
        'Responda SOMENTE um JSON válido, sem nada fora dele, no formato:\n'
        '{"_resumo_aba": "<resumo curto>", "colunas": {"<nome exato da coluna>": '
        '"<descrição curta>"}}\n'
        'Use exatamente os nomes das colunas como aparecem acima. Não invente colunas.'
        % (name, '\n'.join(linhas))
    )


def _catalog_is_transient(exc):
    """Erro temporário do provedor (ex.: 502 do gateway da NVIDIA): vale repetir."""
    t = str(exc).lower()
    return any(k in t for k in ('502', 'bad gateway', 'badgateway', '503',
                                'service unavailable', 'overloaded', 'timeout',
                                'timed out', 'temporarily', 'upstream'))


def catalog_tables(workspace, table_names, model_config):
    """Usa a IA (uma vez, na catalogação) para descrever cada coluna e cada aba,
    e grava essas descrições nos metadados do Data Formulator (col.description e
    meta.description). Processa ABA POR ABA (uma de cada vez), com algumas
    tentativas em erro temporário (ex.: 502 do provedor). Abas que falharem ficam
    sem descrição — você preenche na revisão. Devolve o que foi gerado."""
    from data_formulator.agents.client_utils import Client
    import time as _time
    client = Client.from_config(model_config)
    try:
        client.params.update(num_retries=0, max_retries=0, timeout=120)
    except Exception:
        pass
    log = logging.getLogger('whatsapp')

    resultado = {}
    for name in table_names:
        dados = {}
        try:
            prompt = _catalog_build_prompt(name, workspace.read_data_as_df(name))
        except Exception as exc:
            log.warning('Catalogacao: falha ao ler aba %r: %s', name, exc)
            prompt = None
        if prompt:
            # 'detailed thinking off' acelera modelos de raciocinio (ex.: Nemotron).
            messages = [{'role': 'system', 'content': 'detailed thinking off'},
                        {'role': 'user', 'content': prompt}]
            for tentativa in range(3):
                try:
                    resp = client.get_completion(messages, stream=False, reasoning_effort='low')
                    dados = _parse_json_loose(resp.choices[0].message.content)
                    break
                except Exception as exc:
                    transiente = _catalog_is_transient(exc)
                    log.warning('Catalogacao da aba %r falhou (%s, tentativa %d/3%s): %s',
                                name, type(exc).__name__, tentativa + 1,
                                ', temporario' if transiente else '', str(exc)[:300])
                    if tentativa < 2 and transiente:
                        _time.sleep(2 * (tentativa + 1))
                        continue
                    break
        colmap = dados.get('colunas', {}) if isinstance(dados, dict) else {}
        resumo = str(dados.get('_resumo_aba', '') or '') if isinstance(dados, dict) else ''
        meta = workspace.get_table_metadata(name)
        if resumo:
            meta.description = resumo
        for col in meta.columns:
            desc = colmap.get(col.name)
            if desc:
                col.description = str(desc)
        workspace.add_table_metadata(meta)
        resultado[name] = {'resumo': meta.description or '',
                           'colunas': [{'name': col.name, 'desc': col.description or ''}
                                       for col in meta.columns]}
    return resultado


def _needs_catalog(workspace, table_names):
    """True se NENHUMA coluna tem descrição (planilha ainda não catalogada)."""
    for name in table_names:
        try:
            meta = workspace.get_table_metadata(name)
        except Exception:
            continue
        for col in meta.columns:
            if (col.description or '').strip():
                return False
    return True


def _abas_sem_catalogo(workspace, table_names):
    """Lista das abas que ainda NÃO têm nenhuma descrição (nem resumo da aba nem
    de coluna). São as que precisam ser catalogadas — abas novas ou com colunas
    diferentes. As que não mudaram já vêm com a descrição preservada."""
    faltando = []
    for name in table_names:
        try:
            meta = workspace.get_table_metadata(name)
        except Exception:
            continue
        tem = bool((meta.description or '').strip()) or any((c.description or '').strip() for c in meta.columns)
        if not tem:
            faltando.append(name)
    return faltando


def auto_catalog_if_needed(root):
    """Na inicialização/restauração: se a planilha publicada ainda NÃO tem
    descrições (ex.: o disco do host limpou e reimportou o cru), recataloga
    sozinho, aba por aba, em segundo plano. A conversa pega as descrições novas
    automaticamente (via snapshot_fingerprint), sem /reiniciar. Se já estiver
    catalogada, não faz nada."""
    from data_formulator.datalake.workspace import Workspace
    from data_formulator.model_registry import model_registry
    log = logging.getLogger('whatsapp')
    log.info('Auto-catalogacao: verificando se a planilha publicada precisa de descricoes...')
    try:
        config = read_config(Path(root))
    except Exception:
        log.info('Auto-catalogacao: ainda nao ha planilha publicada; nada a catalogar.')
        return
    revision = config.get('revision')
    nomes = config.get('tables') or []
    snapshot = Path(root) / 'snapshots' / str(revision)
    if not revision or not nomes or not snapshot.exists():
        log.info('Auto-catalogacao: publicacao incompleta (sem snapshot ou abas); nada a fazer.')
        return
    workspace = Workspace(identity_id='whatsapp:autocatalog', workspace_path=snapshot)
    # Cataloga SÓ as abas que estão sem descrição (novas ou com colunas diferentes).
    # As abas que não mudaram já tiveram a descrição preservada na reimportação,
    # então não entram aqui — evita refazer as 29 a cada mudança.
    faltando = _abas_sem_catalogo(workspace, nomes)
    if not faltando:
        log.info('Auto-catalogacao: planilha ja catalogada (%d abas); nada a fazer.', len(nomes))
        return
    cat_cfg = catalog_model_config(model_registry, config.get('model_id', ''))
    if not cat_cfg:
        log.warning('Auto-catalogacao: nenhum modelo de IA disponivel.')
        return
    total = len(faltando)
    log.info('Auto-catalogacao: %d de %d abas sem descricao; catalogando em segundo plano.',
             total, len(nomes))
    concluidas = 0
    for nome in faltando:
        try:
            resultado = catalog_tables(workspace, [nome], cat_cfg)
            info = resultado.get(nome, {})
            tem_desc = any((c.get('desc') or '').strip() for c in info.get('colunas', []))
            if tem_desc:
                concluidas += 1
                log.info('Auto-catalogacao: aba %r descrita (%d/%d).', nome, concluidas, total)
            else:
                log.warning('Auto-catalogacao: aba %r ficou sem descricao.', nome)
        except Exception as exc:
            log.warning('Auto-catalogacao: aba %r falhou: %s', nome, exc)
    log.info('Auto-catalogacao concluida: %d de %d abas concluidas.', concluidas, total)


# ---------------------------------------------------------------------------
# Painel: nome da planilha, visão do catálogo e tarefas em segundo plano
# (recatalogar / atualizar agora). Uma tarefa pesada por vez, para não brigar
# com a sincronização automática nem sobrecarregar o provedor de IA.
# ---------------------------------------------------------------------------

def sheet_title():
    """Nome real da planilha no Google (via Drive). '' se não der para ler."""
    from google_sheets_data_loader import GoogleSheetsDataLoader
    book_id = os.environ.get('GOOGLE_SPREADSHEET_ID', '').strip()
    if not book_id:
        return ''
    try:
        loader = GoogleSheetsDataLoader()
        result = loader._get('https://www.googleapis.com/drive/v3/files/' + book_id,
                             {'fields': 'name', 'supportsAllDrives': 'true'})
        return str((result or {}).get('name') or '')
    except Exception:
        return ''


def _catalog_workspace(root):
    """Abre o workspace do snapshot publicado e resolve o modelo de catalogação.
    Devolve (workspace, nomes, cat_cfg); qualquer um pode vir None/[] se faltar."""
    from data_formulator.datalake.workspace import Workspace
    from data_formulator.model_registry import model_registry
    config = read_config(Path(root))
    revision = config.get('revision')
    nomes = config.get('tables') or []
    snapshot = Path(root) / 'snapshots' / str(revision)
    if not revision or not nomes or not snapshot.exists():
        return None, [], None
    workspace = Workspace(identity_id='whatsapp:catalogo', workspace_path=snapshot)
    cat_cfg = catalog_model_config(model_registry, config.get('model_id', ''))
    return workspace, nomes, cat_cfg


def catalog_overview(root):
    """Para o painel: lista cada aba com se está catalogada, o resumo da aba e as
    descrições de coluna que a IA escreveu, para o usuário conferir."""
    from data_formulator.datalake.workspace import Workspace
    try:
        config = read_config(Path(root))
    except Exception:
        return []
    revision = config.get('revision')
    nomes = config.get('tables') or []
    snapshot = Path(root) / 'snapshots' / str(revision)
    abas = []
    if not (revision and nomes and snapshot.exists()):
        return abas
    workspace = Workspace(identity_id='whatsapp:catalogo-view', workspace_path=snapshot)
    for nome in nomes:
        try:
            meta = workspace.get_table_metadata(nome)
        except Exception:
            abas.append({'name': nome, 'catalogada': False, 'resumo': '',
                         'colunas': [], 'row_count': 0})
            continue
        colunas = [{'name': c.name, 'desc': (c.description or '')} for c in meta.columns]
        catalogada = bool((meta.description or '').strip()) or any(c['desc'].strip() for c in colunas)
        abas.append({'name': nome, 'catalogada': catalogada,
                     'resumo': meta.description or '', 'colunas': colunas,
                     'row_count': getattr(meta, 'row_count', 0)})
    return abas


_BG_LOCK = threading.Lock()
_BG = {'running': False, 'tarefa': '', 'feitas': 0, 'total': 0, 'mensagem': ''}


def background_status():
    """Estado da tarefa em segundo plano (recatalogar/atualizar) para o painel."""
    with _BG_LOCK:
        return dict(_BG)


def _bg_set(**kw):
    with _BG_LOCK:
        _BG.update(**kw)


def start_recatalog(root, only=None):
    """Recataloga em segundo plano: todas as abas (only=None) ou só a aba `only`.
    Força a redescrição mesmo se já houver descrição. Não bloqueia o robô (ele lê
    de cópias por conversa e pega as descrições novas sozinho). Devolve False se já
    houver uma tarefa pesada em andamento."""
    with _BG_LOCK:
        if _BG['running']:
            return False
        _BG.update(running=True, tarefa='recatalogar', feitas=0, total=0,
                   mensagem='iniciando...')

    def _run():
        log = logging.getLogger('whatsapp')
        try:
            workspace, nomes, cat_cfg = _catalog_workspace(Path(root))
            if not workspace or not cat_cfg:
                _bg_set(running=False, mensagem='nada a catalogar ou sem modelo de IA')
                return
            alvos = [only] if only else list(nomes)
            alvos = [a for a in alvos if a in nomes]
            _bg_set(total=len(alvos))
            feitas = 0
            for nome in alvos:
                try:
                    catalog_tables(workspace, [nome], cat_cfg)
                except Exception as exc:
                    log.warning('Recatalogacao da aba %r falhou: %s', nome, exc)
                feitas += 1
                _bg_set(feitas=feitas, mensagem='aba %s (%d/%d)' % (nome, feitas, len(alvos)))
            _bg_set(running=False, mensagem='concluida (%d aba(s))' % feitas)
            log.info('Recatalogacao manual concluida: %d aba(s).', feitas)
        except Exception as exc:
            _bg_set(running=False, mensagem='erro: %s' % str(exc)[:200])
            log.warning('Recatalogacao manual falhou: %s', exc)

    threading.Thread(target=_run, name='whatsapp-recatalog', daemon=True).start()
    return True


def start_sync_now(root):
    """Força a verificação da planilha agora (sem esperar os 5 min), em segundo
    plano: checa a data e, se mudou, reimporta e recataloga. Devolve False se já
    houver uma tarefa pesada em andamento."""
    with _BG_LOCK:
        if _BG['running']:
            return False
        _BG.update(running=True, tarefa='atualizar', feitas=0, total=0,
                   mensagem='verificando a planilha...')

    def _run():
        log = logging.getLogger('whatsapp')
        try:
            mudou = sync_if_changed(Path(root))
            _bg_set(running=False,
                    mensagem='planilha atualizada' if mudou else 'nada mudou na planilha')
        except Exception as exc:
            _bg_set(running=False, mensagem='erro: %s' % str(exc)[:200])
            log.warning('Atualizacao manual falhou: %s', exc)

    threading.Thread(target=_run, name='whatsapp-sync-now', daemon=True).start()
    return True


def read_config(root):
    try:
        config = json.loads((Path(root) / 'config.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise ValueError('Escolha as tabelas e salve a configuração em /integracoes/whatsapp.') from None
    if (not isinstance(config, dict)
            or not all(isinstance(config.get(k), str) and config[k].strip() for k in ('revision', 'model_id'))):
        raise ValueError('Publicação incompleta. Publique novamente as tabelas no painel WhatsApp.')
    import re
    if not re.fullmatch(r'[0-9a-f]{32}', config['revision']):
        raise ValueError('Identificador da publicação inválido. Publique novamente no painel.')
    return config


def model_is_provider(model_config, provider):
    """Identifica o provedor pelo endpoint ou pelo nome do modelo configurado."""
    model_config = model_config if isinstance(model_config, dict) else {}
    endpoint = str(model_config.get('endpoint') or model_config.get('api_base') or '').casefold()
    model = str(model_config.get('model') or '').casefold()
    provider_name = str(model_config.get('provider') or model_config.get('api_type')
                        or model_config.get('provider_display') or '').casefold()
    if provider == 'nvidia':
        return ('nvidia' in endpoint or model.startswith('nvidia/')
                or provider_name in ('nvidia', 'nvidia_nim', 'nvidia-nim'))
    if provider == 'groq':
        return ('groq' in endpoint or provider_name == 'groq')
    return provider_name == provider.casefold() or provider.casefold() in endpoint


def fallback_model(registry, current_id):
    """Escolhe o modelo de reserva para quando a IA principal falhar.

    Usa WHATSAPP_FALLBACK_MODEL_ID se definido; senão, o primeiro modelo Groq
    registrado. Devolve None quando não há reserva configurada."""
    requested = os.environ.get('WHATSAPP_FALLBACK_MODEL_ID', '').strip()
    candidates = [requested] if requested else []
    for item in registry.list_public():
        cfg = registry.get_config(item['id'])
        if cfg and str(cfg.get('provider_display') or '').casefold() == 'groq':
            candidates.append(item['id'])
    for model_id in candidates:
        if model_id == current_id:
            continue
        cfg = registry.get_config(model_id)
        if cfg and all(cfg.get(k) for k in ('endpoint', 'model')) and str(cfg.get('api_key') or '').strip():
            return cfg
    return None


def resolve_primary_model(registry, wanted):
    """Resolve o modelo principal de forma tolerante.

    Aceita o ID interno OU o nome do modelo (ex.:
    'nvidia/nemotron-3-ultra-550b-a55b' ou 'meta/llama-3.3-70b-instruct').
    Se nada casar (ID antigo/órfão depois de reiniciar), cai no primeiro
    modelo NVIDIA registrado com credenciais válidas. Assim o painel nunca
    precisa ser republicado só porque o servidor reiniciou.

    Devolve (config, motivo, registrados). motivo = 'id' | 'nome' |
    'fallback' | 'nenhum'. registrados = nomes dos modelos atualmente
    registrados no servidor (para diagnóstico no log)."""
    wanted = (wanted or '').strip()

    def usable(cfg):
        return bool(cfg) and all(cfg.get(k) for k in ('endpoint', 'model'))

    # 1) tentativa direta pelo ID interno publicado/configurado
    if wanted:
        cfg = registry.get_config(wanted)
        if usable(cfg):
            return cfg, 'id', [cfg.get('model')]

    # 2) varre os modelos registrados: casa pelo nome do modelo ou pelo ID.
    validos, registrados = [], []
    for item in registry.list_public():
        cfg = registry.get_config(item.get('id'))
        if not usable(cfg):
            continue
        nome = str(cfg.get('model') or '').strip()
        registrados.append('%s:%s' % (cfg.get('provider_display') or '?', nome))
        validos.append(cfg)
        if wanted and (nome == wanted or item.get('id') == wanted):
            return cfg, 'nome', registrados

    # 2.5) sintetiza: o modelo pedido (ex.: 'nvidia/nemotron-3-ultra-550b-a55b')
    #      nao esta em {PROVIDER}_MODELS, mas o provedor dele esta registrado.
    #      Usa as credenciais desse provedor (endpoint/chave/base de um modelo ja
    #      registrado) e troca apenas o nome do modelo. Assim o WHATSAPP_MODEL_ID
    #      pode escolher qualquer modelo do provedor sem depender do _MODELS.
    if wanted and '/' in wanted:
        prefixo = wanted.split('/', 1)[0].strip().lower()
        for cfg in validos:
            if str(cfg.get('provider_display') or '').strip().lower() == prefixo:
                sintetico = dict(cfg)
                sintetico['model'] = wanted
                return sintetico, 'sintetizado', registrados

    # 2.6) A API da NVIDIA serve modelos de VARIOS provedores pelo mesmo
    #      endpoint (ex.: 'zai/glm-5-3-flash', 'minimaxai/minimax-m3.1-flash',
    #      'stepfun-ai/step-5'). O prefixo desses nao casa com nenhum provedor
    #      registrado (passo 2.5 falha), mas eles rodam na NVIDIA. Entao, se o
    #      modelo pedido tem formato 'org/modelo' e existe um provedor NVIDIA
    #      registrado, usa a config dele (endpoint/chave/base) e envia o nome do
    #      modelo como veio. Rede de seguranca caso o host nao aplique a troca
    #      de NVIDIA_MODELS feita no boot.
    if wanted and '/' in wanted:
        for cfg in validos:
            display = str(cfg.get('provider_display') or '').strip().lower()
            onde = str(cfg.get('api_base') or cfg.get('endpoint') or '').lower()
            if display == 'nvidia' or 'nvidia' in onde:
                sintetico = dict(cfg)
                sintetico['model'] = wanted
                return sintetico, 'sintetizado-nvidia', registrados

    # 3) fallback: primeiro modelo válido registrado (qualquer provedor)
    if validos:
        return validos[0], 'fallback', registrados
    return None, 'nenhum', registrados


def snapshot_fingerprint(snapshot_dir):
    """Marca o estado do snapshot (inclui as descrições da catalogação). Muda
    quando a catalogação atualiza os metadados, MESMO sem trocar a revisão. Assim
    a conversa detecta a mudança e recopia os dados novos sozinha, sem precisar de
    /reiniciar."""
    latest = 0.0
    try:
        for p in Path(snapshot_dir).rglob('*'):
            try:
                latest = max(latest, p.stat().st_mtime)
            except OSError:
                pass
    except OSError:
        pass
    return '%.3f' % latest


def prepare_conversation(root, key, revision, expired=False, reset=False):
    """Troca a geração da conversa sem precisar excluir pastas em uso."""
    parent = Path(root) / 'conversations'
    parent.mkdir(parents=True, exist_ok=True)
    pointer = parent / (key + '.current')
    current = parent / key  # Compatibilidade com conversas anteriores.
    try:
        name = pointer.read_text(encoding='utf-8').strip()
        if re.fullmatch(re.escape(key) + r'-[0-9a-f]{32}', name):
            current = parent / name
    except FileNotFoundError:
        pass
    fingerprint = snapshot_fingerprint(Path(root) / 'snapshots' / revision)
    try:
        matches = ((current / 'published_revision.txt').read_text(encoding='utf-8') == revision
                   and (current / 'catalog_fingerprint.txt').read_text(encoding='utf-8') == fingerprint)
    except FileNotFoundError:
        matches = False
    if matches and not expired and not reset:
        return current
    target = parent / (key + '-' + uuid.uuid4().hex)
    temporary = parent / (key + '-' + uuid.uuid4().hex + '.tmp')
    try:
        shutil.copytree(Path(root) / 'snapshots' / revision, target)
        (target / 'published_revision.txt').write_text(revision, encoding='utf-8')
        (target / 'catalog_fingerprint.txt').write_text(fingerprint, encoding='utf-8')
        temporary.write_text(target.name, encoding='utf-8')
        os.replace(temporary, pointer)
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        temporary.unlink(missing_ok=True)
        raise
    # A geração antiga pode continuar aberta no sandbox do Windows. Sua remoção
    # não é necessária para usar a nova; o cache temporário é limpo pelo host.
    return target


def run_agent_attempt(app, workspace, chat_dir, identity, key, question, history, config, client):
    """Executa a análise completa com um modelo; devolve (resposta, passo de histórico).

    Levanta ServiceOverloadedError, TimeoutError ou EmptyLLMResponseError quando
    o problema é do provedor, permitindo ao chamador tentar o modelo de reserva."""
    from data_formulator.analyst.agent import AnalystAgent
    # Mesma instrução de idioma que o Data Formulator web usa (routes/agents.py):
    # lê o Accept-Language do contexto (pt-BR abaixo) e monta o bloco completo.
    from data_formulator.routes.agents import get_language_instruction
    # Código gerado deve ter um destino temporário existente no próprio workspace.
    (chat_dir / 'tmp').mkdir(exist_ok=True)
    inputs = [{'name': name} for name in workspace.list_tables()]

    # Confirma que o CATALOGO (descrições) está no contexto desta pergunta: conta
    # quantas ABAS têm resumo e quantas COLUNAS têm descrição nos metadados que o
    # agente lê. É assim que a IA "consulta" a catalogação — entra junto com a
    # pergunta, via DF. Cobertura de colunas = se a IA recebe a descricao coluna a
    # coluna (o que evita ela chutar nome de coluna).
    _abas_cat = 0
    _cols_total = 0
    _cols_desc = 0
    for _n in [i['name'] for i in inputs]:
        try:
            _m = workspace.get_table_metadata(_n)
            if (_m.description or '').strip() or any((c.description or '').strip() for c in _m.columns):
                _abas_cat += 1
            for _c in _m.columns:
                _cols_total += 1
                if (_c.description or '').strip():
                    _cols_desc += 1
        except Exception:
            pass
    logging.getLogger('whatsapp').info(
        'Pergunta: catalogo no contexto de %d de %d abas e %d de %d colunas com descricao.',
        _abas_cat, len(inputs), _cols_desc, _cols_total)

    # Diagnostico TEMPORARIO e so-leitura: com WHATSAPP_DUMP_TABLES=true, mostra
    # no log as colunas + as primeiras linhas de cada tabela publicada. Serve pra
    # ver como a planilha chega (ex.: por que EM_ANDAMENTO vira Coluna_N). Nao
    # altera nem apaga nada. Apagar a variavel desliga.
    if (os.environ.get('WHATSAPP_DUMP_TABLES') or '').strip().lower() == 'true':
        import pandas as _pd
        _pd.set_option('display.max_columns', None)
        _pd.set_option('display.width', 1000)
        for _n in workspace.list_tables():
            try:
                _d = workspace.read_data_as_df(_n)
                print('DUMP tabela %r | %d linhas | colunas = %s'
                      % (_n, len(_d), list(_d.columns)), flush=True)
                print(_d.head(6).to_string(), flush=True)
                print('----', flush=True)
            except Exception as _e:
                print('DUMP tabela %r falhou: %s' % (_n, _e), flush=True)

    summary, report, result_tables, interact, freetext = '', [], [], '', []
    terminal_error = False
    timed_out = False
    overloaded = False
    llm_error_seen = False
    with app.test_request_context('/internal/whatsapp', headers={'Accept-Language': 'pt-BR'}):
        class WhatsAppAnalystAgent(AnalystAgent):
            # Mantém as tentativas do principal, incluindo falhas durante
            # a leitura do stream. Um único laço evita multiplicar 3 por 3.
            _MAX_LLM_RETRIES = 1
            _last_llm_error = None

            def _tool_loop(self, messages, max_tool_rounds, *args, **kwargs):
                # Limita as "voltas" de inspeção por variável de ambiente
                # (WHATSAPP_MAX_TOOL_ROUNDS). Menos voltas = mais rápido, mas
                # pergunta complexa pode ser cortada antes de terminar. Sem a
                # variável, mantém o padrão do Data Formulator (12). Apagar a
                # variável volta ao normal.
                _env = (os.environ.get('WHATSAPP_MAX_TOOL_ROUNDS') or '').strip()
                if _env:
                    try:
                        _lim = max(1, int(_env))
                        max_tool_rounds = min(max_tool_rounds, _lim)
                    except ValueError:
                        pass
                yield from super()._tool_loop(messages, max_tool_rounds, *args, **kwargs)

            def _stream_llm(self, messages, tools):
                base = super()._stream_llm
                def transient(exc):
                    texto = str(exc).casefold()
                    # Rate limit / cota (ex.: Gemini 429 "20/dia"): NAO adianta
                    # repetir no mesmo modelo - a cota nao volta em segundos.
                    # Marca como NAO-transitorio pra erguer na hora e o chamador
                    # cair direto no modelo reserva (nemotron), em vez de arrastar
                    # 8 tentativas (~2 min) travado no provedor limitado.
                    if any(t in texto for t in (
                            'ratelimiterror', 'rate limit', 'rate_limit', '429',
                            'quota', 'resource_exhausted', 'too many requests',
                            'insufficient_quota')):
                        return False
                    return classify_api_error(str(exc)) == 'overloaded' or self._is_transient_error(exc)
                try:
                    return (yield from retry_llm_stream(lambda: base(messages, tools), transient))
                except Exception as exc:
                    # O evento 'error' do agente só carrega mensagem genérica;
                    # guarda o erro real do provedor para o chamador conseguir
                    # classificar sobrecarga/timeout.
                    self._last_llm_error = exc
                    raise

        # Toggle opcional de raciocinio (reversivel por variavel de ambiente).
        # WHATSAPP_THINKING_OFF=true adiciona 'detailed thinking off' nas regras,
        # que e o comando que desliga o raciocinio dos modelos NVIDIA Nemotron
        # (mais rapido, mas pode errar perguntas complexas). Apagar a variavel
        # (ou por 'false') volta ao raciocinio normal. Nao afeta modelos que
        # ignoram essa instrucao.
        # Igual ao DF + a instrução de FORMATAÇÃO pra WhatsApp (a IA já escreve
        # formatado, em vez de depender da conversão por regex). Mais as "Orientações
        # adicionais" do painel, se o usuário tiver digitado alguma.
        _regras = WHATSAPP_FORMAT + '\n\n' + WHATSAPP_DOMAIN
        _painel = (config.get('rules') or '').strip()
        if _painel:
            _regras = _regras + '\n\n' + _painel
        if (os.environ.get('WHATSAPP_THINKING_OFF') or '').strip().lower() == 'true':
            _regras = 'detailed thinking off\n' + _regras
        # Idêntico ao web: get_language_instruction(mode="full") lê o Accept-Language
        # (pt-BR) deste contexto e devolve o mesmo bloco [LANGUAGE INSTRUCTION] que o
        # Data Formulator original passa ao agente.
        agent = WhatsAppAnalystAgent(client=client, workspace=workspace,
                             agent_exploration_rules=_regras,
                             language_instruction=get_language_instruction(mode='full'),
                             max_iterations=6, max_repair_attempts=2, identity_id=identity)
        for event in agent.run(input_tables=inputs, user_question=question,
                               focused_thread=history, conversation_id=key):
            kind = event.get('type')
            content = event.get('content')
            if kind == 'completion':
                data = content or {}
                # Alguns modelos (ex.: Nemotron) devolvem o texto final em
                # 'text'/'message'/'content' em vez de 'summary'.
                summary = str(data.get('summary') or data.get('text')
                              or data.get('message') or data.get('content') or '').strip()
                terminal_error = event.get('status') not in ('success', None)
                llm_error_seen = llm_error_seen or event.get('status') == 'llm_error'
            elif kind == 'text_delta':
                if isinstance(content, str):
                    if event.get('channel') == 'report':
                        report.append(content)
                    else:
                        # Texto final "solto" do modelo (resposta sem acao
                        # commitada). Usado quando nao ha summary/report/resultado.
                        freetext.append(content)
            elif kind == 'result':
                result = (content or {}).get('result') or {}
                name = (result.get('virtual') or {}).get('table_name') or result.get('table_name') or result.get('output_table') or result.get('name')
                if name and name in workspace.list_tables():
                    result_tables.append(name)
            elif kind == 'interact':
                # O agente pode pedir esclarecimento via widget; converte para texto.
                payload = content or event.get('action_data') or {}
                questions = payload.get('questions', []) if isinstance(payload, dict) else []
                texts = [q if isinstance(q, str) else q.get('question', q.get('text', '')) for q in questions]
                interact = '\n'.join(filter(None, texts)) or 'Pode detalhar sua pergunta para eu consultar a planilha corretamente?'
            elif kind == 'error':
                terminal_error = True
                # O evento traz só mensagem genérica; o erro real fica em
                # _last_llm_error (setado quando as tentativas se esgotam).
                raw = getattr(agent, '_last_llm_error', None)
                diagnostic = ' '.join(filter(None, (
                    str(raw) if raw is not None else '',
                    str(content or event.get('message') or ''),
                ))).casefold()
                category = classify_api_error(diagnostic)
                overloaded = overloaded or category == 'overloaded'
                timed_out = timed_out or category == 'timeout'

    answer = summary or ''.join(report).strip() or ''.join(freetext).strip() or interact
    # Só apresenta resultados explicitamente emitidos, nunca uma tabela arbitrária antiga.
    narrative = answer
    if result_tables and not terminal_error:
        details = '\n\n'.join(table_text(workspace.read_data_as_df(name)) for name in dict.fromkeys(result_tables))
        answer = (answer + '\n\nDetalhes:\n' if answer else '') + details
    if terminal_error and overloaded:
        raise ServiceOverloadedError('O serviço de IA informou sobrecarga temporária.')
    if terminal_error and timed_out:
        raise TimeoutError('A API de IA excedeu o tempo de espera.')
    if not answer:
        # Resposta vazia do provedor (ou do agente): trata como falha do
        # provedor para o chamador tentar o modelo de reserva.
        raise EmptyLLMResponseError('O modelo de IA não devolveu conteúdo utilizável.')
    if terminal_error:
        raise RuntimeError('O agente não concluiu a análise com uma resposta utilizável.')
    answer = format_whatsapp(answer)
    # Memória da conversa IGUAL ao Data Formulator: guarda só o texto conciso
    # (narrative) + os metadados da tabela (table_name/columns/row_count, que o
    # build_focused_thread_context do DF usa para montar "Created: tabela (N rows:
    # cols)"). NAO guarda o dump "Detalhes:" das linhas — senao cada turno volta
    # inteiro no contexto e a conversa fica cada vez mais lenta. O usuario recebe a
    # resposta COMPLETA (answer); o historico guarda o resumo, como no DF.
    step = {'user_question': question, 'agent_response': format_whatsapp(narrative) or answer}
    if result_tables:
        last = result_tables[-1]
        frame = workspace.read_data_as_df(last)
        step.update(table_name=last, columns=list(frame.columns), row_count=len(frame))
    return answer, step


def ask(app, root, store, sender, question):
    from data_formulator.datalake.workspace import Workspace
    from data_formulator.analyst.agent import AnalystAgent
    from data_formulator.agents.client_utils import Client
    from data_formulator.model_registry import model_registry

    root = Path(root)
    config = read_config(root)
    key = phone_key(sender)
    revision = config['revision']
    identity = 'whatsapp:' + key
    previous = store.conversation_revision(key)
    ttl = int(os.environ.get('WHATSAPP_MEMORY_HOURS', '24')) * 3600
    import time
    expired = previous is None or time.time() - previous['updated'] > ttl
    reset = question.strip().casefold() in ('/reiniciar', 'nova conversa', '/reset')
    chat_dir = prepare_conversation(root, key, revision, expired=expired, reset=reset)
    history = [] if reset else store.history(key, revision, ttl)
    if reset:
        return ('Conversa reiniciada. Pode enviar sua pergunta sobre a planilha.', [], key, revision)

    workspace = Workspace(identity_id=identity, workspace_path=chat_dir)
    (chat_dir / 'tmp').mkdir(exist_ok=True)
    if catalog_question(question):
        lines = ['*Abas disponíveis para consulta*']
        for name in config.get('tables', []):
            if name in workspace.list_tables():
                meta = workspace.get_table_metadata(name)
                lines.append(f'— Na aba/tabela *{name}* ({sheet_label(name)}): {meta.row_count} linhas importadas')
        lines.append('As quantidades são linhas importadas; não representam necessariamente obras válidas.')
        answer = '\n\n'.join(lines)
        history.append({'user_question': question, 'agent_response': answer})
        return answer, history[-12:], key, revision

    # WHATSAPP_MODEL_ID (se definido) vira o modelo principal; senão, usa o
    # modelo publicado no painel. O outro provedor vira reserva automática.
    primary_id = os.environ.get('WHATSAPP_MODEL_ID', '').strip() or config['model_id']
    full_model, motivo, registrados = resolve_primary_model(model_registry, primary_id)
    if not full_model:
        raise ValueError('Nenhum modelo válido está registrado no servidor. '
                         'Confira as variáveis *_ENABLED, *_API_KEY e *_MODELS '
                         '(ex.: GEMINI_ENABLED=true, GEMINI_API_KEY, GEMINI_MODELS).')
    if motivo != 'id':
        logging.getLogger('whatsapp').warning(
            'Modelo principal resolvido por %s: %s (pedido: %r). Modelos registrados: %s',
            motivo, full_model.get('model'), primary_id or '(painel)', registrados)

    def build_client(model_config):
        local_client = Client(model_config['endpoint'], model_config['model'], model_config.get('api_key'),
                              model_config.get('api_base'), model_config.get('api_version'))
        # Groq: roteia pelo provider nativo 'groq' do litellm. Sem isso, o Client
        # prefixa 'openai/' e o litellm "come" esse prefixo, enviando o nome errado
        # para a Groq (ex.: openai/gpt-oss-120b -> gpt-oss-120b -> 404). Com 'groq/'
        # o litellm envia o nome exato e usa a base/chave corretas da Groq.
        if model_is_provider(model_config, 'groq'):
            groq_name = str(model_config.get('model') or '')
            local_client.model = 'groq/' + groq_name
            local_client.params['custom_llm_provider'] = 'groq'
            local_client.params.pop('api_base', None)
        # Provedor com base propria (NVIDIA, OpenRouter, etc.) + modelo cujo
        # NOME ORIGINAL comeca com 'openai/' (ex.: openai/gpt-oss-20b,
        # openai/gpt-oss-120b): o litellm "come" o primeiro 'openai/' pra
        # decidir o provedor e mandaria so 'gpt-oss-120b' pra base -> 404. O
        # provedor espera o id COMPLETO 'openai/gpt-oss-120b'. Duplicando o
        # prefixo, depois do corte do litellm sobra o id certo.
        #
        # IMPORTANTE: checa o nome ORIGINAL (model_config['model']), NAO o
        # local_client.model. O Client ja prefixa 'openai/' em TODO modelo
        # quando o endpoint e 'openai', entao checar o local_client.model daria
        # verdadeiro pra qualquer modelo (ex.: nvidia/nemotron...) e duplicaria
        # errado -> 'openai/openai/nvidia/...' -> 404. So os modelos cujo id real
        # ja tem 'openai/' precisam do reforco. Exige api_base proprio pra nao
        # afetar o provedor 'openai' nativo (OpenAI de verdade, que quer o nome
        # ja sem o prefixo).
        elif str(model_config.get('api_base') or '').strip() and str(model_config.get('model') or '').startswith('openai/'):
            local_client.model = 'openai/' + str(model_config.get('model') or '')
        local_client.params.update(timeout=ai_timeout(), num_retries=0, max_retries=0)
        return local_client

    # Tentativas: modelo principal (WHATSAPP_MODEL_ID ou o publicado) primeiro;
    # se indisponível (sobrecarga, timeout ou resposta vazia), o modelo de
    # outro provedor assume.
    attempts = [(full_model, None)]
    reserve = fallback_model(model_registry, primary_id)
    if reserve:
        reserve_tag = str(reserve.get('provider_display') or 'reserva').casefold()
        attempts.append((reserve, reserve_tag))

    chat_logger = logging.getLogger('whatsapp')
    for model_config, tag in attempts:
        client = build_client(model_config)
        try:
            answer, step = run_agent_attempt(app, workspace, chat_dir, identity, key,
                                             question, history, config, client)
        except (ServiceOverloadedError, TimeoutError, EmptyLLMResponseError) as exc:
            if tag is None and len(attempts) > 1:
                chat_logger.warning('IA principal falhou (%s); assumindo o modelo de reserva (%s).',
                                    type(exc).__name__, reserve['model'])
                continue
            raise
        if tag:
            chat_logger.info('Análise concluída pelo modelo de reserva (%s).', tag)
        history.append(step)
        # A memória de texto é limitada; as tabelas de resultados continuam no workspace da conversa.
        return answer, history[-12:], key, revision
    raise RuntimeError('O agente não concluiu a análise com uma resposta utilizável.')


def publish(root, workspace_path, selected_tables, model_id, rules):
    """Cria um conjunto imutável; só publica a referência depois de terminar."""
    from data_formulator.datalake.workspace import Workspace
    root = Path(root)
    revision = uuid.uuid4().hex
    target = root / 'snapshots' / revision
    source = Workspace(identity_id='whatsapp:editor', workspace_path=workspace_path)
    if not selected_tables or any(name not in source.list_tables() for name in selected_tables):
        raise ValueError('Selecione ao menos uma tabela existente.')
    try:
        snapshot = Workspace(identity_id='whatsapp:template', workspace_path=target)
        for name in selected_tables:
            snapshot.write_parquet(source.read_data_as_df(name), name)
            source_meta = source.get_table_metadata(name)
            meta = snapshot.get_table_metadata(name)
            meta.description = source_meta.description
            by_name = {c.name: c for c in source_meta.columns}
            for col in meta.columns:
                if col.name in by_name:
                    col.description = by_name[col.name].description
            snapshot.add_table_metadata(meta)
        config = {'revision': revision, 'tables': selected_tables, 'model_id': model_id, 'rules': rules}
        temporary = root / ('config-' + revision + '.tmp')
        temporary.write_text(json.dumps(config, ensure_ascii=False), encoding='utf-8')
        os.replace(temporary, root / 'config.json')
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return config


def restore_from_google(root):
    """Reconstrói os dados publicados após perda do disco temporário (só reimporta
    quando o config.json sumiu). Usado na chamada por mensagem."""
    with _GOOGLE_RESTORE_LOCK:
        root = Path(root)
        if (root / 'config.json').exists():
            return
        return _do_import_from_google(root)


def sheet_modified_time():
    """Lê a 'data de modificação' da planilha no Google (via Drive), SEM baixar os
    dados — é a checagem barata de 'mudou algo?'. Devolve '' se não der para ler."""
    from google_sheets_data_loader import GoogleSheetsDataLoader
    book_id = os.environ.get('GOOGLE_SPREADSHEET_ID', '').strip()
    if not book_id:
        return ''
    try:
        loader = GoogleSheetsDataLoader()
        result = loader._get('https://www.googleapis.com/drive/v3/files/' + book_id,
                             {'fields': 'modifiedTime', 'supportsAllDrives': 'true'})
        return str((result or {}).get('modifiedTime') or '')
    except Exception:
        return ''


def sync_if_changed(root):
    """Sincroniza o chatbot com a planilha: só reimporta (e recataloga) quando a
    planilha REALMENTE mudou desde a última vez. Barato quando nada mudou — só a
    checagem da data. Devolve True se reimportou."""
    with _GOOGLE_RESTORE_LOCK:
        return _sync_if_changed_locked(Path(root))


def _escreve_marcador_data(root, valor):
    if not valor:
        return
    try:
        (root / 'sheet_modified.txt').write_text(valor, encoding='utf-8')
    except OSError:
        pass


def _reimporta_e_recataloga(root, log, motivo):
    log.info('Sincronizacao: %s; reimportando os dados da planilha...', motivo)
    _do_import_from_google(root)
    log.info('Sincronizacao: dados atualizados; verificando catalogacao...')
    try:
        auto_catalog_if_needed(root)
    except Exception as exc:
        log.warning('Sincronizacao: recatalogacao falhou: %s', exc)
    log.info('Sincronizacao concluida.')
    return True


def _sync_if_changed_locked(root):
    log = logging.getLogger('whatsapp')
    if not os.environ.get('GOOGLE_SPREADSHEET_ID', '').strip():
        return False
    tem_config = (root / 'config.json').exists()
    atual = sheet_modified_time()
    try:
        anterior = (root / 'sheet_modified.txt').read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        anterior = ''

    # Sem dados no disco (ex.: o reinicio apagou o disco efemero) -> precisa importar.
    if not tem_config:
        return _reimporta_e_recataloga(root, log, 'primeira carga')

    # A partir daqui ja temos os dados; so reimporta se a planilha REALMENTE mudou.
    if not atual:
        # Nao deu para checar a data -> NAO reimporta as cegas; mantem o que tem.
        log.warning('Sincronizacao: nao consegui checar a data da planilha '
                    '(API do Drive?); mantendo os dados atuais.')
        return False
    if not anterior:
        # Temos os dados, mas ainda sem referencia de data (primeira vez com este
        # recurso, ou o marcador se perdeu no reinicio). Adota a data atual como
        # referencia SEM reimportar -- os dados ja estao aqui.
        _escreve_marcador_data(root, atual)
        log.info('Sincronizacao: referencia de data registrada (%s); dados atuais mantidos.', atual)
        return False
    if atual == anterior:
        log.info('Sincronizacao: planilha sem mudancas (%s); nada a fazer.', atual)
        return False

    # Data diferente -> a planilha mudou de verdade (manual ou de outro sistema).
    return _reimporta_e_recataloga(root, log, 'planilha mudou')


def _preserva_descricoes(root, staging_ws, nomes):
    """Antes de publicar uma reimportação: carrega para o staging as descrições que
    já existiam na publicação ATUAL, para cada aba cujo conjunto de colunas NÃO
    mudou. Assim, só as abas novas ou com colunas diferentes precisam ser
    recatalogadas depois. Silencioso se não houver publicação anterior."""
    from data_formulator.datalake.workspace import Workspace
    log = logging.getLogger('whatsapp')
    try:
        config = read_config(Path(root))
    except Exception:
        return
    rev = config.get('revision')
    old_snap = Path(root) / 'snapshots' / str(rev)
    if not rev or not old_snap.exists():
        return
    try:
        old_ws = Workspace(identity_id='whatsapp:preserva', workspace_path=old_snap)
        antigas = set(old_ws.list_tables())
    except Exception:
        return
    mantidas = 0
    for name in nomes:
        if name not in antigas:
            continue  # aba nova -> será catalogada do zero
        try:
            old_meta = old_ws.get_table_metadata(name)
            new_meta = staging_ws.get_table_metadata(name)
        except Exception:
            continue
        old_cols = {c.name: (c.description or '') for c in old_meta.columns}
        # Só aproveita se as colunas forem EXATAMENTE as mesmas (senão, recataloga).
        if set(old_cols) != {c.name for c in new_meta.columns}:
            continue
        tinha = bool((old_meta.description or '').strip()) or any(v.strip() for v in old_cols.values())
        if not tinha:
            continue
        if (old_meta.description or '').strip():
            new_meta.description = old_meta.description
        for col in new_meta.columns:
            d = old_cols.get(col.name, '')
            if d:
                col.description = d
        try:
            staging_ws.add_table_metadata(new_meta)
            mantidas += 1
        except Exception:
            pass
    if mantidas:
        log.info('Reimportacao: descricoes preservadas de %d aba(s) sem mudanca de colunas.', mantidas)


def _do_import_from_google(root):
    from google_sheets_data_loader import GoogleSheetsDataLoader
    from data_formulator.datalake.workspace import Workspace
    from data_formulator.model_registry import model_registry
    root = Path(root)
    if not os.environ.get('GOOGLE_SPREADSHEET_ID', '').strip():
        raise ValueError('Configure GOOGLE_SPREADSHEET_ID para restaurar a planilha no plano gratuito.')
    # Escolhe um modelo com configuracao COMPLETA (endpoint + model). Nem todo
    # modelo registrado esta completo (ex.: um provedor sem chave/endpoint), entao
    # nao basta pegar "o primeiro da lista". Ordem de preferencia:
    #   1) WHATSAPP_MODEL_ID (se definido)
    #   2) o modelo ja salvo na publicacao atual -- o que o robo usa e funciona
    #   3) qualquer modelo registrado que esteja completo
    def _modelo_completo(mid):
        cfg = model_registry.get_config(mid) if mid else None
        return cfg if (cfg and all(cfg.get(k) for k in ('endpoint', 'model'))) else None

    candidatos = []
    requested_model = os.environ.get('WHATSAPP_MODEL_ID', '').strip()
    if requested_model:
        candidatos.append(requested_model)
    try:
        salvo = read_config(root).get('model_id', '')
        if salvo:
            candidatos.append(salvo)
    except Exception:
        pass
    candidatos += [m['id'] for m in model_registry.list_public()]

    model_id, model_config = '', None
    for mid in candidatos:
        cfg = _modelo_completo(mid)
        if cfg:
            model_id, model_config = mid, cfg
            break
    if not model_config:
        raise ValueError('Configure um modelo de IA no painel do Data Formulator ou em WHATSAPP_MODEL_ID para restaurar o WhatsApp.')
    loader = GoogleSheetsDataLoader()
    requested = {v.strip() for v in os.environ.get('WHATSAPP_SHEET_NAMES', '').split(',') if v.strip()}
    parent = loader.ls()[0]
    nodes = loader.ls(parent.path)
    if requested - {node.name for node in nodes}:
        raise ValueError('Alguma aba de WHATSAPP_SHEET_NAMES não existe na planilha.')
    selected = [node for node in nodes if not requested or node.name in requested]
    if not selected:
        raise ValueError('Nenhuma aba disponível para restaurar.')
    staging = root / ('restore-' + uuid.uuid4().hex)
    workspace = Workspace(identity_id='whatsapp:restore', workspace_path=staging)
    imported = []
    try:
        for node in selected:
            table = loader.fetch_data_as_arrow(node.metadata['_source_name'])
            if table.num_columns == 0 or table.num_rows == 0:
                continue
            meta = workspace.write_parquet_from_arrow(table, node.name)
            meta.description = node.metadata.get('description', '')
            workspace.add_table_metadata(meta)
            imported.append(meta.name)
        if not imported:
            raise ValueError('As abas selecionadas não contêm registros.')
        # Aproveita as descrições das abas que não mudaram (colunas iguais), para
        # que a recatalogação depois só refaça as abas novas/alteradas.
        _preserva_descricoes(root, workspace, imported)
        publish(root, staging, imported, model_id, os.environ.get('WHATSAPP_RULES', ''))
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    # Marca a data de modificacao da planilha recem-importada, para a proxima
    # sincronizacao saber se mudou de novo.
    mt = sheet_modified_time()
    if mt:
        try:
            (root / 'sheet_modified.txt').write_text(mt, encoding='utf-8')
        except OSError:
            pass
