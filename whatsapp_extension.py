"""Webhook oficial do WhatsApp, fila local e painel de configuração."""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path

import requests
from flask import request, Response, jsonify, render_template_string, session, redirect, url_for

from whatsapp_store import Store
from whatsapp_agent import (ask, split_text, publish, read_config, phone_key,
                            restore_from_google, model_is_provider,
                            catalog_tables, catalog_model_config, auto_catalog_if_needed,
                            sync_if_changed, sheet_title, catalog_overview,
                            start_recatalog, start_sync_now, background_status)

log = logging.getLogger('whatsapp')
# Garante que as mensagens INFO do WhatsApp (ex.: auto-catalogação) apareçam no log
# do host, mesmo que o nível raiz esteja em WARNING.
log.setLevel(logging.INFO)


def log_failure(stage, exc):
    """Localiza falhas sem registrar valores, perguntas, URLs ou credenciais."""
    import traceback
    frames = traceback.extract_tb(exc.__traceback__)
    location = ' > '.join(f'{Path(f.filename).name}:{f.lineno}:{f.name}' for f in frames[-6:])
    missing = ''
    if isinstance(exc, KeyError) and exc.args:
        field = str(exc.args[0])
        if re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,70}', field):
            missing = f'; campo ausente={field}'
    # Mensagens de erro de importação citam apenas nomes de módulos/atributos,
    # nunca credenciais ou conteúdo de células: são seguras de registrar e
    # essenciais para diagnosticar falhas de dependência ou import parcial.
    if isinstance(exc, ImportError):
        missing += f'; detalhe={str(exc)[:200]}'
    log.error('%s: %s%s; local=%s', stage, type(exc).__name__, missing, location)


def env_true(name):
    return os.environ.get(name, '').lower() in ('true', '1', 'yes')


def same(left, right):
    return hmac.compare_digest(str(left).encode('utf-8'), str(right).encode('utf-8'))


def valid_signature(body, signature, secret):
    if not secret or not signature:
        return False
    expected = 'sha256=' + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def incoming(payload, phone_id, now=None):
    now = time.time() if now is None else now
    items = []
    if payload.get('object') != 'whatsapp_business_account':
        return items
    for entry in payload.get('entry', []):
        for change in entry.get('changes', []):
            value = change.get('value') or {}
            if str((value.get('metadata') or {}).get('phone_number_id', '')) != phone_id:
                continue
            for msg in value.get('messages', []):
                sender = str(msg.get('from', ''))
                if not re.fullmatch(r'\d{8,20}', sender):
                    continue
                if msg.get('type') != 'text':
                    continue
                text = (msg.get('text') or {}).get('body', '')
                try:
                    received = float(msg.get('timestamp', 0))
                except (ValueError, TypeError):
                    continue
                message_id = msg.get('id')
                if (not isinstance(message_id, str) or not message_id or len(message_id) > 500
                        or not isinstance(text, str) or not text.strip() or len(text) > 8000
                        or received > now + 300 or now - received > 23 * 3600):
                    continue
                items.append({'id': message_id, 'sender': sender, 'body': text.strip(), 'received': received})
    return items


def send_text(sender, text, reply_to=None):
    token = os.environ['WHATSAPP_ACCESS_TOKEN']
    version = os.environ['WHATSAPP_GRAPH_VERSION']
    phone_id = os.environ['WHATSAPP_PHONE_NUMBER_ID']
    payload = {'messaging_product': 'whatsapp', 'to': sender, 'type': 'text',
               'text': {'body': text, 'preview_url': False}}
    if reply_to:
        payload['context'] = {'message_id': reply_to}
    response = requests.post(f'https://graph.facebook.com/{version}/{phone_id}/messages',
                             headers={'Authorization': f'Bearer {token}'}, json=payload, timeout=30)
    if response.status_code not in (200, 201):
        # Não inclui resposta bruta ou token em logs nem no painel.
        raise ValueError(f'Meta recusou o envio (HTTP {response.status_code}). Confira token, número e permissões.')
    data = response.json()
    messages = data.get('messages') or []
    if not messages or not messages[0].get('id'):
        raise requests.exceptions.RequestException('Meta não confirmou o ID da mensagem')
    return messages[0]['id']


def send_typing(message_id):
    """Mostra o indicador 'digitando...' para o usuário no WhatsApp enquanto a IA
    analisa. Dura ~25s na Meta, então precisa ser reenviado para continuar. Também
    marca a mensagem como lida. Nunca quebra o fluxo: se falhar (token, versão da
    API antiga, etc.), apenas não mostra o indicador. Requer uma versão recente do
    WHATSAPP_GRAPH_VERSION (v23.0 ou mais nova)."""
    token = os.environ.get('WHATSAPP_ACCESS_TOKEN')
    version = os.environ.get('WHATSAPP_GRAPH_VERSION')
    phone_id = os.environ.get('WHATSAPP_PHONE_NUMBER_ID')
    if not (token and version and phone_id and message_id):
        return
    payload = {'messaging_product': 'whatsapp', 'status': 'read',
               'message_id': message_id, 'typing_indicator': {'type': 'text'}}
    try:
        resp = requests.post(f'https://graph.facebook.com/{version}/{phone_id}/messages',
                             headers={'Authorization': f'Bearer {token}'}, json=payload, timeout=10)
        # Diagnostico: registra CADA reenvio do 'digitando' (batimento), para
        # confirmar que ele reinicia os ~25s de 10 em 10s. Falha e logada como aviso.
        if resp.status_code == 200:
            log.info('Digitando reenviado: HTTP 200 (reinicia os ~25s).')
        else:
            corpo = (resp.text or '')[:300]
            log.warning('Digitando recusado pela Meta: HTTP %s | %s', resp.status_code, corpo)
    except Exception as exc:
        log.warning('Digitando falhou (rede/timeout): %s', exc)


class Worker:
    def __init__(self, app, root, store):
        self.app, self.root, self.store = app, Path(root), store
        self.wake = threading.Event()

    def start(self):
        # O mesmo bloqueio funciona em Windows e Linux e é liberado pelo SO
        # até em encerramento abrupto. Adquirir antes de recuperar a fila.
        from filelock import FileLock, Timeout
        self._guard = FileLock(str(getattr(self, '_lock_path', str(self.store.path) + '.worker.lock')))
        try:
            self._guard.acquire(timeout=0)
        except Timeout:
            raise RuntimeError('Já existe um servidor consumindo esta fila WhatsApp. Feche a outra instância; use um worker no Render.') from None
        self.store.recover()
        threading.Thread(target=self.run, name='whatsapp-worker', daemon=True).start()

    def run(self):
        while True:
            job = None
            try:
                job = self.store.next_job()
                if job:
                    self.process(job)
                    continue
            except Exception as exc:
                log_failure('Fila WhatsApp', exc)
                if job:
                    self.store.mark_job(job['id'], 'failed', 'Falha interna da fila; confira o diagnóstico no terminal.')
            self.wake.wait(2)
            self.wake.clear()

    def process(self, job):
        if time.time() - job['received'] > 23 * 3600:
            self.store.mark_job(job['id'], 'expired', 'Mensagem fora da janela de resposta')
            return
        if job['status'] != 'ready':
            # Mostra "digitando..." para o usuário enquanto a IA analisa. O
            # indicador da Meta expira em ~25s, então uma thread o reenvia a cada
            # 20s até a resposta ficar pronta (ou dar erro).
            parar_digitando = threading.Event()

            def _manter_digitando():
                # Reenvia a cada 10s porque o indicador da Meta expira em ~25s.
                # Margem folgada pra nunca abrir brecha (o "digitando" sumir): cada
                # reenvio reinicia a contagem dos ~25s.
                send_typing(job['id'])
                while not parar_digitando.wait(10):
                    send_typing(job['id'])

            threading.Thread(target=_manter_digitando, name='whatsapp-typing', daemon=True).start()
            try:
                if env_true('WHATSAPP_RESTORE_FROM_GOOGLE'):
                    restore_from_google(self.root)
                answer, history, key, revision = ask(self.app, self.root, self.store, job['sender'], job['body'])
                self.store.ready(job['id'], split_text(answer), key, revision, history)
            except Exception as exc:
                log_failure('Análise WhatsApp interrompida', exc)
                # Nunca manda uma resposta de dados parcial ou inventada.
                timeout = isinstance(exc, TimeoutError) or 'timeout' in type(exc).__name__.casefold()
                overloaded = type(exc).__name__ == 'ServiceOverloadedError'
                notice = ('O serviço da IA está temporariamente sobrecarregado e não conseguiu concluir a consulta. Tente novamente em instantes. Sua pergunta não precisa ser alterada.' if overloaded else
                          'A IA demorou além do tempo permitido e a consulta foi interrompida. Tente novamente em instantes. Sua pergunta não precisa ser reformulada.' if timeout else
                          'Não consegui concluir essa consulta agora. Tente novamente em instantes. Se persistir, informe o administrador.')
                created = self.store.error_reply(job['id'], notice)
                if created:
                    job['error'] = 'A análise não concluiu; enviada uma orientação ao usuário.'
            finally:
                parar_digitando.set()
        for part in self.store.pending_parts(job['id']):
            self.store.mark_part(job['id'], part['seq'], 'sending')
            try:
                meta_id = send_text(job['sender'], part['body'], reply_to=job['id'] if part['seq'] == 0 else None)
            except requests.exceptions.RequestException:
                self.store.mark_part(job['id'], part['seq'], 'uncertain', error='Sem confirmação do envio; não reenviado para evitar duplicidade.')
                self.store.mark_job(job['id'], 'uncertain', 'Verifique no WhatsApp se a mensagem chegou.')
                return
            except ValueError as exc:
                self.store.mark_part(job['id'], part['seq'], 'failed', error=str(exc))
                self.store.mark_job(job['id'], 'failed', str(exc))
                return
            self.store.mark_part(job['id'], part['seq'], 'accepted', meta_id=meta_id)
        self.store.mark_job(job['id'], 'analysis_failed' if job.get('error') else 'accepted', job.get('error'))


PANEL = '''<!DOCTYPE html><html lang="pt-BR"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Configurações do Chatbot WhatsApp</title>
<script src="https://cdn.tailwindcss.com?plugins=forms,container-queries"></script>
<script>globalThis.tailwind=globalThis.tailwind||{};globalThis.tailwind.config={darkMode:'class',theme:{extend:{colors:{
'light-primary':'#00482E','light-on-primary':'#FFFFFF','light-primary-container':'#156142',
'light-secondary-container':'#CCEAD6','light-on-secondary-container':'#506A5B',
'light-surface':'#F7FAF5','light-surface-container-lowest':'#FFFFFF','light-surface-container-low':'#F2F4EF',
'light-on-surface':'#191C1A','light-on-surface-variant':'#404943','light-outline':'#707972','light-outline-variant':'#BFC9C1',
'light-warning':'#9B4500','light-warning-container':'#FFDBCA','light-on-warning-container':'#331200',
'light-success':'#006D30','light-success-container':'#95F8A7','light-on-success-container':'#00210A',
'light-error':'#BA1A1A','light-error-container':'#FFDAD6','light-on-error-container':'#93000A'},
borderRadius:{'sm':'6px','DEFAULT':'8px','md':'12px','lg':'16px','full':'9999px'},
fontFamily:{'display':['"Red Hat Text"','sans-serif'],'headline':['"Red Hat Text"','sans-serif'],'body':['"Instrument Sans"','sans-serif'],'mono':['"Spline Sans Mono"','monospace']}}}};</script>
<link href="https://fonts.googleapis.com/css2?family=Instrument+Sans:wght@400;500;600;700&amp;family=Red+Hat+Text:wght@500;600;700&amp;family=Spline+Sans+Mono:wght@400;500&amp;display=swap" rel="stylesheet">
<link href="https://fonts.googleapis.com/css2?family=Material+Symbols+Outlined:wght,FILL@100..700,0..1&amp;display=block" rel="stylesheet">
<style>.material-symbols-outlined{display:inline-block;width:1em;height:1em;line-height:1!important;vertical-align:middle}
.fld{width:100%;border-radius:8px;border:1px solid #BFC9C1;background:#FFFFFF;padding:10px 14px;font-size:14px;color:#191C1A}
.fld:focus{outline:none;border-color:#00482E;box-shadow:0 0 0 3px rgba(0,72,46,.15)}</style>
</head>
<body class="bg-light-surface text-light-on-surface font-body antialiased">
<div class="flex flex-col">
<main class="w-full max-w-5xl mx-auto lg:pr-[340px] px-4 sm:px-6 py-6 sm:py-8 flex flex-col gap-6">

<header class="flex flex-col gap-3">
<a href="/chatbot-whatsapp" class="inline-flex items-center gap-1 text-sm font-semibold text-light-primary hover:text-light-primary-container w-fit"><span class="material-symbols-outlined text-[18px]" aria-hidden="true">arrow_back</span><span>Voltar ao Chatbot WhatsApp</span></a>
<div class="flex items-center gap-3"><div class="w-10 h-10 rounded-md bg-light-secondary-container/70 text-light-primary flex items-center justify-center shrink-0"><span class="material-symbols-outlined text-[24px]" aria-hidden="true">table_view</span></div>
<h1 class="font-display text-3xl sm:text-4xl font-semibold">Configurações do Chatbot WhatsApp</h1></div>
<p class="text-sm text-light-on-surface-variant max-w-prose">Prepare e confira os dados no sistema. Depois publique somente as tabelas que o WhatsApp poderá consultar.</p>
</header>

<section><article class="bg-light-surface-container-lowest border border-light-outline-variant rounded-md p-6 shadow-sm flex flex-col gap-4">
<div class="flex items-center gap-2"><span class="material-symbols-outlined text-[20px] text-light-primary" aria-hidden="true">table_chart</span><h2 class="font-headline text-lg font-semibold">Origem da planilha</h2></div>
<form method="get" class="flex flex-col gap-1 max-w-md"><label class="text-xs font-semibold">De onde deseja importar?</label>
<select name="source" onchange="this.form.submit()" class="fld"><option value="sessions" selected>Sessões do sistema</option><option value="google">Conta de serviço Google</option></select>
<noscript><button class="mt-2 px-4 py-2 rounded bg-light-primary text-light-on-primary">Selecionar</button></noscript></form></article></section>

{% if message %}<div class="px-4 py-3 rounded-md bg-light-error-container/60 border border-light-error/25 text-light-on-error-container text-sm">{{message}}</div>{% endif %}

<section><article class="bg-light-surface-container-lowest border border-light-outline-variant rounded-md p-6 shadow-sm flex flex-col gap-4">
<div class="flex items-center gap-2"><span class="material-symbols-outlined text-[20px] text-light-primary" aria-hidden="true">grid_on</span><h2 class="font-headline text-lg font-semibold">1. Escolha a sessão com a planilha pronta</h2></div>
{% if not workspaces %}<p class="text-sm text-light-on-warning-container">Nenhuma sessão local encontrada. Este servidor usa a <a class="underline text-light-primary" href="/integracoes/whatsapp?source=google">conta de serviço Google</a> como origem dos dados.</p>{% endif %}
<form method="get" class="flex flex-col sm:flex-row gap-2"><select name="workspace" required class="fld flex-1"><option value="">Selecione</option>{% for w in workspaces %}<option value="{{w.id}}" {% if w.id==selected %}selected{% endif %}>{{w.name}}</option>{% endfor %}</select>
<button class="inline-flex items-center justify-center gap-1 px-4 py-2 rounded bg-light-primary text-light-on-primary text-sm font-semibold shrink-0">Abrir tabelas</button></form>
{% if tables %}<form method="post" class="flex flex-col gap-4 pt-3 border-t border-light-outline-variant/60"><input type="hidden" name="csrf" value="{{csrf}}"><input type="hidden" name="workspace" value="{{selected}}">
<h3 class="font-headline text-base font-semibold">2. Tabelas que serão usadas</h3>
<div class="grid grid-cols-1 sm:grid-cols-2 gap-2">{% for t in tables %}<label class="flex items-center gap-2 p-3 rounded bg-light-surface-container-low border border-light-outline-variant/60 cursor-pointer hover:border-light-primary">
<input type="checkbox" name="tables" value="{{t.name}}" checked class="rounded border-light-outline text-light-primary">
<span class="text-sm truncate">{{t.name}}</span><span class="font-mono text-xs text-light-on-surface-variant ml-auto tabular-nums">{{t.rows}}</span></label>{% endfor %}</div>
<div class="flex flex-col gap-1 max-w-md"><label class="text-xs font-semibold">Modelo NVIDIA do Chatbot</label>
<select name="model_id" required class="fld">{% for m in models %}<option value="{{m.id}}">{{m.model}}</option>{% endfor %}</select>
{% if not models %}<p class="text-sm text-light-on-error-container">Cadastre um modelo NVIDIA no Data Formulator para publicar o Chatbot.</p>{% endif %}</div>
<div class="flex flex-col gap-1"><label class="text-xs font-semibold">Orientações adicionais para responder sobre os dados</label>
<textarea name="rules" rows="4" maxlength="10000" placeholder="Explique aqui regras próprias da sua planilha." class="fld">{{config.get('rules','')}}</textarea></div>
<div class="flex flex-wrap items-center justify-between gap-3 pt-3 border-t border-light-outline-variant/60">
<p class="text-sm text-light-on-surface-variant">Publicar cria uma cópia para consulta; não modifica sua planilha. Uma nova publicação reinicia a memória do WhatsApp no próximo contato.</p>
<button class="inline-flex items-center gap-2 px-4 py-2.5 rounded bg-light-primary text-light-on-primary shadow-sm hover:bg-light-primary-container text-sm font-semibold"><span class="material-symbols-outlined text-[18px]" aria-hidden="true">publish</span>Publicar para o WhatsApp</button></div>
</form>{% endif %}</article></section>

{% if config.get('revision') %}<section><article class="bg-light-surface-container-lowest border border-light-outline-variant rounded-md p-6 shadow-sm flex flex-col gap-4">
<div class="flex items-center justify-between gap-2"><div class="flex items-center gap-2"><span class="material-symbols-outlined text-[20px] text-light-primary" aria-hidden="true">science</span><h2 class="font-headline text-lg font-semibold">Teste</h2></div><span class="text-sm text-light-on-surface-variant">Sem envio para o WhatsApp</span></div>
<form method="post" action="/integracoes/whatsapp/testar" class="flex flex-col sm:flex-row gap-2"><input type="hidden" name="csrf" value="{{csrf}}">
<textarea name="question" maxlength="8000" rows="2" required placeholder="Digite uma pergunta para testar a resposta do robô..." class="fld flex-1"></textarea>
<button class="inline-flex items-center justify-center gap-1 px-4 py-2.5 rounded bg-light-primary text-light-on-primary text-sm font-semibold shrink-0"><span class="material-symbols-outlined text-[18px]" aria-hidden="true">play_arrow</span>Testar</button></form>
<p class="text-xs text-light-on-surface-variant">Usa sua API de IA e uma conversa de teste separada. Não envia mensagem para ninguém.</p>
</article></section>{% endif %}

<section><article class="bg-light-surface-container-lowest border border-light-outline-variant rounded-md p-6 shadow-sm flex flex-col gap-3">
<div class="flex items-center gap-2"><span class="material-symbols-outlined text-[20px] text-light-primary" aria-hidden="true">forum</span><h2 class="font-headline text-lg font-semibold">Mensagens e webhook</h2></div>
<p class="text-sm">Tabelas publicadas: <strong>{{config.get('tables',[])|join(', ') or 'nenhuma'}}</strong></p>
<p class="text-sm break-all">Webhook da Meta: <code class="font-mono text-xs bg-light-surface-container-low px-1.5 py-0.5 rounded">{{webhook}}</code></p>
<p class="text-sm">Mensagens: {{stats}}</p>
<div class="overflow-x-auto"><table class="w-full text-sm"><thead><tr class="text-left text-light-on-surface-variant border-b border-light-outline-variant"><th class="py-2 pr-3">Horário</th><th class="py-2 pr-3">Estado</th><th class="py-2">Detalhe</th></tr></thead>
<tbody>{% for job in jobs %}<tr class="border-b border-light-outline-variant/40"><td class="py-2 pr-3 font-mono text-xs">{{job.when}}</td><td class="py-2 pr-3">{{job.status}}</td><td class="py-2 text-light-on-surface-variant">{{job.error or ''}}</td></tr>{% endfor %}</tbody></table></div>
<p class="text-xs text-light-on-surface-variant">Envie <code>/reiniciar</code> no WhatsApp para começar outra conversa. As chaves e tokens ficam nas variáveis do servidor.</p>
</article></section>
</main>

<aside aria-label="Status" class="mx-4 mb-6 lg:mb-0 lg:mx-0 lg:fixed lg:top-6 lg:right-6 lg:w-80 z-40 flex flex-col gap-4">
{% if sheet_name or book_id %}<div id="catmodal" class="bg-light-surface-container-lowest border border-light-primary/30 rounded-md p-4 shadow-md flex flex-col gap-4">
<div class="flex items-start justify-between gap-2"><div class="flex items-center gap-2 min-w-0">
<div class="w-9 h-9 rounded bg-light-secondary-container/70 text-light-primary flex items-center justify-center shrink-0"><span class="material-symbols-outlined text-[20px]" aria-hidden="true">link</span></div>
<div class="min-w-0"><p class="text-xs font-semibold text-light-on-surface-variant">Conectado à planilha</p><p class="font-headline text-base font-semibold truncate">{{sheet_name or ('ID ' + book_id)}}</p></div></div>
<button type="button" onclick="document.getElementById('catmodal').style.display='none'" aria-label="Fechar" class="w-8 h-8 rounded text-light-on-surface-variant hover:bg-light-surface-container-low shrink-0"><span class="material-symbols-outlined text-[18px]" aria-hidden="true">close</span></button></div>
<a href="/integracoes/whatsapp/catalogo" class="w-full inline-flex items-center justify-between gap-2 px-4 py-2.5 rounded bg-light-primary text-light-on-primary shadow-sm hover:bg-light-primary-container text-sm font-semibold"><span>Ver abas, catálogo e atualizar</span><span class="material-symbols-outlined text-[18px]" aria-hidden="true">arrow_forward</span></a>
</div>{% endif %}
<article class="bg-light-surface-container-lowest border border-light-outline-variant rounded-md p-4 shadow-sm flex flex-col gap-3">
<div class="flex items-center gap-2"><span class="material-symbols-outlined text-[20px] text-light-primary" aria-hidden="true">hub</span><h2 class="font-headline text-base font-semibold">Estado das conexões</h2></div>
<div class="flex flex-col gap-1.5">
{% for item in conexoes %}<div class="px-3 py-2.5 rounded bg-light-surface-container-low border border-light-outline-variant/60 flex items-center justify-between gap-2">
<span class="text-xs font-semibold text-light-on-surface-variant">{{item.nome}}</span>
{% if item.ok %}<span class="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full bg-light-success-container/70 text-light-on-success-container text-xs font-semibold"><span class="w-1.5 h-1.5 rounded-full bg-light-success"></span>{{item.rotulo}}</span>
{% else %}<span class="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full bg-light-warning-container/75 text-light-on-warning-container text-xs font-semibold"><span class="w-1.5 h-1.5 rounded-full bg-light-warning"></span>{{item.rotulo}}</span>{% endif %}
</div>{% endfor %}</div></article>
</aside>
</div></body></html>'''


GOOGLE_PANEL = '''<!DOCTYPE html><html lang="pt-BR"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Configurações do Chatbot WhatsApp</title>
<script src="https://cdn.tailwindcss.com?plugins=forms,container-queries"></script>
<script>globalThis.tailwind=globalThis.tailwind||{};globalThis.tailwind.config={darkMode:'class',theme:{extend:{colors:{
'light-primary':'#00482E','light-on-primary':'#FFFFFF','light-primary-container':'#156142',
'light-secondary-container':'#CCEAD6','light-on-secondary-container':'#506A5B',
'light-surface':'#F7FAF5','light-surface-container-lowest':'#FFFFFF','light-surface-container-low':'#F2F4EF',
'light-on-surface':'#191C1A','light-on-surface-variant':'#404943','light-outline':'#707972','light-outline-variant':'#BFC9C1',
'light-warning':'#9B4500','light-warning-container':'#FFDBCA','light-on-warning-container':'#331200',
'light-success':'#006D30','light-success-container':'#95F8A7','light-on-success-container':'#00210A'},
borderRadius:{'sm':'6px','DEFAULT':'8px','md':'12px','lg':'16px','full':'9999px'},
fontFamily:{'display':['"Red Hat Text"','sans-serif'],'headline':['"Red Hat Text"','sans-serif'],'body':['"Instrument Sans"','sans-serif'],'mono':['"Spline Sans Mono"','monospace']}}}};</script>
<link href="https://fonts.googleapis.com/css2?family=Instrument+Sans:wght@400;500;600;700&amp;family=Red+Hat+Text:wght@500;600;700&amp;family=Spline+Sans+Mono:wght@400;500&amp;display=swap" rel="stylesheet">
<link href="https://fonts.googleapis.com/css2?family=Material+Symbols+Outlined:wght,FILL@100..700,0..1&amp;display=block" rel="stylesheet">
<style>.material-symbols-outlined{display:inline-block;width:1em;height:1em;line-height:1!important;vertical-align:middle}
.fld{width:100%;border-radius:8px;border:1px solid #BFC9C1;background:#FFFFFF;padding:10px 14px;font-size:14px;color:#191C1A}
.fld:focus{outline:none;border-color:#00482E;box-shadow:0 0 0 3px rgba(0,72,46,.15)}</style>
</head>
<body class="bg-light-surface text-light-on-surface font-body antialiased">
<div class="flex flex-col">
<main class="w-full max-w-5xl mx-auto lg:pr-[340px] px-4 sm:px-6 py-6 sm:py-8 flex flex-col gap-6">

<header class="flex flex-col gap-3">
<a href="/chatbot-whatsapp" class="inline-flex items-center gap-1 text-sm font-semibold text-light-primary hover:text-light-primary-container w-fit"><span class="material-symbols-outlined text-[18px]" aria-hidden="true">arrow_back</span><span>Voltar ao Chatbot WhatsApp</span></a>
<div class="flex items-center gap-3"><div class="w-10 h-10 rounded-md bg-light-secondary-container/70 text-light-primary flex items-center justify-center shrink-0"><span class="material-symbols-outlined text-[24px]" aria-hidden="true">table_view</span></div>
<h1 class="font-display text-3xl sm:text-4xl font-semibold">Configurações do Chatbot WhatsApp</h1></div>
<p class="text-sm text-light-on-surface-variant max-w-prose">Prepare, conecte e publique a planilha Google que o robô usa como base para responder no WhatsApp.</p>
</header>

<section><article class="bg-light-surface-container-lowest border border-light-outline-variant rounded-md p-6 shadow-sm flex flex-col gap-4">
<div class="flex items-center gap-2"><span class="material-symbols-outlined text-[20px] text-light-primary" aria-hidden="true">table_chart</span><h2 class="font-headline text-lg font-semibold">Origem da planilha</h2></div>
<form method="get" action="/integracoes/whatsapp" class="flex flex-col gap-1 max-w-md"><label class="text-xs font-semibold">De onde deseja importar?</label>
<select name="source" onchange="this.form.submit()" class="fld"><option value="sessions">Sessões do sistema</option><option value="google" selected>Conta de serviço Google</option></select>
<noscript><button class="mt-2 px-4 py-2 rounded bg-light-primary text-light-on-primary">Selecionar</button></noscript></form>
<p class="text-sm text-light-on-surface-variant">Usa o JSON configurado no servidor. Não é necessário enviar a chave nesta tela.</p>
</article></section>

{% if message %}<div class="px-4 py-3 rounded-md bg-light-warning-container/40 border border-light-warning/25 text-light-on-warning-container text-sm">{{message}}</div>{% endif %}

<section><article class="bg-light-surface-container-lowest border border-light-outline-variant rounded-md p-6 shadow-sm flex flex-col gap-4">
<div class="flex flex-wrap items-center justify-between gap-2">
<div class="flex items-center gap-2"><span class="material-symbols-outlined text-[20px] text-light-primary" aria-hidden="true">grid_on</span><h2 class="font-headline text-lg font-semibold">1. Escolha a planilha</h2></div>
<form method="post" action="/integracoes/whatsapp?source=google"><input type="hidden" name="csrf" value="{{csrf}}">
<button name="action" value="books" class="inline-flex items-center gap-1 px-4 py-2 rounded bg-light-surface-container-lowest text-light-primary border border-light-outline-variant hover:border-light-primary text-sm font-semibold"><span class="material-symbols-outlined text-[18px]" aria-hidden="true">refresh</span>Atualizar lista de planilhas</button></form>
</div>
{% if books %}<form method="post" action="/integracoes/whatsapp?source=google" class="flex flex-col gap-1"><input type="hidden" name="csrf" value="{{csrf}}">
<label class="text-xs font-semibold">Planilha do Google Drive</label>
<div class="flex flex-col sm:flex-row gap-2"><select name="book_id" required class="fld flex-1">{% for b in books %}<option value="{{b.id}}">{{b.name}}</option>{% endfor %}</select>
<button name="action" value="open" class="inline-flex items-center justify-center gap-1 px-4 py-2 rounded bg-light-primary text-light-on-primary text-sm font-semibold shrink-0">Abrir abas</button></div></form>{% endif %}
<form method="post" action="/integracoes/whatsapp?source=google" class="flex flex-col gap-1 pt-3 border-t border-light-outline-variant/60"><input type="hidden" name="csrf" value="{{csrf}}">
<label class="text-xs font-semibold text-light-on-surface-variant">Ou abrir direto pelo ID da planilha</label>
<div class="flex flex-col sm:flex-row gap-2"><input name="book_id" value="{{book_id}}" required maxlength="200" placeholder="Cole aqui o ID da planilha Google" class="fld flex-1 font-mono text-xs">
<button name="action" value="open" class="inline-flex items-center justify-center gap-1 px-4 py-2 rounded bg-light-surface-container-lowest text-light-primary border border-light-outline-variant hover:border-light-primary text-sm font-semibold shrink-0"><span class="material-symbols-outlined text-[18px]" aria-hidden="true">open_in_new</span>Abrir pelo ID</button></div></form>
<p class="text-sm text-light-on-surface-variant">Habilite as APIs Google Drive e Sheets. A planilha deve estar compartilhada com o client_email do JSON.</p>
</article></section>

{% if tabs %}<section><article class="bg-light-surface-container-lowest border border-light-outline-variant rounded-md p-6 shadow-sm flex flex-col gap-4">
<div class="flex items-center gap-2"><span class="material-symbols-outlined text-[20px] text-light-primary" aria-hidden="true">view_list</span><h2 class="font-headline text-lg font-semibold">2. Selecione as abas</h2></div>
<form method="post" action="/integracoes/whatsapp?source=google" class="flex flex-col gap-4"><input type="hidden" name="csrf" value="{{csrf}}"><input type="hidden" name="book_id" value="{{book_id}}">
<label class="flex items-center gap-2 text-sm font-semibold"><input type="checkbox" checked onchange="this.closest('form').querySelectorAll('input[name=tabs]').forEach(x=>x.checked=this.checked)" class="rounded border-light-outline text-light-primary"> Todas as abas</label>
<div class="grid grid-cols-1 sm:grid-cols-2 gap-2">
{% for t in tabs %}<label class="flex items-center gap-2 p-3 rounded bg-light-surface-container-low border border-light-outline-variant/60 cursor-pointer hover:border-light-primary">
<input type="checkbox" name="tabs" value="{{t.id}}" checked class="rounded border-light-outline text-light-primary">
<span class="material-symbols-outlined text-[18px] text-light-primary" aria-hidden="true">table_rows</span>
<span class="text-sm truncate">{{t.name}}</span></label>{% endfor %}</div>
<div class="flex flex-col gap-1 max-w-md pt-3 border-t border-light-outline-variant/60"><label class="text-xs font-semibold">Modelo NVIDIA do Chatbot</label>
<select name="model_id" required class="fld">{% for m in models %}<option value="{{m.id}}">{{m.model}}</option>{% endfor %}</select>
{% if not models %}<p class="text-sm text-light-on-warning-container">Nenhum modelo NVIDIA configurado. Configure a API NVIDIA no Data Formulator antes de publicar.</p>{% endif %}</div>
<div class="flex flex-col gap-1"><label class="text-xs font-semibold">Orientações adicionais para o robô</label>
<textarea name="rules" maxlength="10000" rows="4" class="fld"></textarea></div>
<div class="pt-3 border-t border-light-outline-variant/60 flex flex-wrap items-center justify-between gap-3">
<p class="text-sm text-light-on-surface-variant">Cria uma cópia para consulta, sem alterar sua planilha no Google.</p>
<div class="flex flex-wrap gap-2">
<button name="action" value="publish" class="inline-flex items-center gap-1 px-4 py-2.5 rounded bg-light-surface-container-lowest text-light-primary border border-light-outline-variant hover:border-light-primary text-sm font-semibold">Publicar direto</button>
<button name="action" value="catalogar" class="inline-flex items-center gap-2 px-4 py-2.5 rounded bg-light-primary text-light-on-primary shadow-sm hover:bg-light-primary-container text-sm font-semibold"><span class="material-symbols-outlined text-[18px]" aria-hidden="true">publish</span>Publicar e catalogar com IA</button></div></div>
</form>
<p class="text-xs text-light-on-surface-variant">"Publicar e catalogar" publica na hora e a IA descreve cada aba (você acompanha o progresso). Deixa as respostas mais rápidas e certeiras.</p>
</article></section>{% endif %}

<p class="text-xs text-light-on-surface-variant">A importação cria uma cópia para consulta; não altera o Google Sheets. Para atualizar, importe novamente. Abas vazias são ignoradas. No plano gratuito, a escolha pode se perder ao reiniciar — para recarga automática, configure GOOGLE_SPREADSHEET_ID e WHATSAPP_RESTORE_FROM_GOOGLE=true nas variáveis do servidor.</p>
</main>

<aside aria-label="Status" class="mx-4 mb-6 lg:mb-0 lg:mx-0 lg:fixed lg:top-6 lg:right-6 lg:w-80 z-40 flex flex-col gap-4">
{% if sheet_name or book_id %}<div id="catmodal" class="bg-light-surface-container-lowest border border-light-primary/30 rounded-md p-4 shadow-md flex flex-col gap-4">
<div class="flex items-start justify-between gap-2"><div class="flex items-center gap-2 min-w-0">
<div class="w-9 h-9 rounded bg-light-secondary-container/70 text-light-primary flex items-center justify-center shrink-0"><span class="material-symbols-outlined text-[20px]" aria-hidden="true">link</span></div>
<div class="min-w-0"><p class="text-xs font-semibold text-light-on-surface-variant">Conectado à planilha</p><p class="font-headline text-base font-semibold truncate">{{sheet_name or ('ID ' + book_id)}}</p></div></div>
<button type="button" onclick="document.getElementById('catmodal').style.display='none'" aria-label="Fechar" class="w-8 h-8 rounded text-light-on-surface-variant hover:bg-light-surface-container-low shrink-0"><span class="material-symbols-outlined text-[18px]" aria-hidden="true">close</span></button></div>
<a href="/integracoes/whatsapp/catalogo" class="w-full inline-flex items-center justify-between gap-2 px-4 py-2.5 rounded bg-light-primary text-light-on-primary shadow-sm hover:bg-light-primary-container text-sm font-semibold"><span>Ver abas, catálogo e atualizar</span><span class="material-symbols-outlined text-[18px]" aria-hidden="true">arrow_forward</span></a>
</div>{% endif %}
<article class="bg-light-surface-container-lowest border border-light-outline-variant rounded-md p-4 shadow-sm flex flex-col gap-3">
<div class="flex items-center gap-2"><span class="material-symbols-outlined text-[20px] text-light-primary" aria-hidden="true">hub</span><h2 class="font-headline text-base font-semibold">Estado das conexões</h2></div>
<div class="flex flex-col gap-1.5">
{% for item in conexoes %}<div class="px-3 py-2.5 rounded bg-light-surface-container-low border border-light-outline-variant/60 flex items-center justify-between gap-2">
<span class="text-xs font-semibold text-light-on-surface-variant">{{item.nome}}</span>
{% if item.ok %}<span class="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full bg-light-success-container/70 text-light-on-success-container text-xs font-semibold"><span class="w-1.5 h-1.5 rounded-full bg-light-success"></span>{{item.rotulo}}</span>
{% else %}<span class="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full bg-light-warning-container/75 text-light-on-warning-container text-xs font-semibold"><span class="w-1.5 h-1.5 rounded-full bg-light-warning"></span>{{item.rotulo}}</span>{% endif %}
</div>{% endfor %}</div></article>
</aside>
</div></body></html>'''


GOOGLE_CATALOG = '''<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Revisar catalogação</title>
<style>body{font:16px system-ui;max-width:850px;margin:30px auto;padding:20px;background:#f6f8fb}section{background:white;padding:20px;margin:18px 0;border-radius:10px}label{display:block;margin:10px 0;font-weight:600}input[type=text],textarea{width:100%;font:inherit;padding:8px;box-sizing:border-box;font-weight:400}textarea{min-height:48px}button{font:inherit;padding:12px 22px;cursor:pointer;background:#128c7e;color:white;border:none;border-radius:8px}.col{margin:8px 0;padding:10px;background:#f6f8fb;border-radius:6px}.cn{font-family:monospace;font-weight:bold;display:block;margin-bottom:4px}</style>
<a href="/integracoes/whatsapp?source=google">Voltar</a><h1>Revisar catalogação da IA</h1>
<p>A IA leu os dados e descreveu cada aba e cada coluna. Confira, ajuste o que quiser e publique. Essas descrições ajudam o robô a responder mais rápido e certo.</p>
<form method="post" action="/integracoes/whatsapp?source=google">
<input type="hidden" name="csrf" value="{{csrf}}">
<input type="hidden" name="action" value="publicar-catalogo">
<input type="hidden" name="staging_id" value="{{staging_id}}">
<input type="hidden" name="book_id" value="{{book_id}}">
<input type="hidden" name="model_id" value="{{model_id}}">
<input type="hidden" name="rules" value="{{rules}}">
{% for t in tables %}<section>
<h2>Aba: {{t.name}}</h2>
<label>Resumo da aba<textarea name="T_{{t.i}}">{{t.resumo}}</textarea></label>
{% for c in t.colunas %}<div class="col"><span class="cn">{{c.name}}</span>
<input type="text" name="C_{{t.i}}_{{c.j}}" value="{{c.desc}}" maxlength="500" placeholder="descrição da coluna"></div>
{% endfor %}</section>{% endfor %}
<button type="submit">Publicar oficialmente para o WhatsApp</button>
</form></html>'''


CATALOG_STEP = '''<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Catalogando</title>
<style>body{font:16px system-ui;max-width:700px;margin:40px auto;padding:20px;background:#f6f8fb;text-align:center}progress{width:100%;height:22px}button{font:inherit;padding:12px 22px;cursor:pointer;background:#128c7e;color:white;border:none;border-radius:8px;margin-top:16px}.ok{color:#176943;font-size:20px;font-weight:bold}.muted{color:#53677d}a{color:#128c7e}</style></head>
<body>
<h1>Catalogando com IA</h1>
<p><strong>{{done}}</strong> de <strong>{{total}}</strong> abas prontas.</p>
<progress value="{{done}}" max="{{total}}"></progress>
{% if current %}<p class="muted">Última aba descrita: {{current}}</p>{% endif %}
{% if not finished %}
<p>Processando a próxima aba... não feche esta página.</p>
<form id="next" method="post" action="/integracoes/whatsapp?source=google">
<input type="hidden" name="csrf" value="{{csrf}}">
<input type="hidden" name="action" value="catalogar-passo">
<input type="hidden" name="revision" value="{{revision}}">
<input type="hidden" name="idx" value="{{idx}}">
<button type="submit">Continuar manualmente</button>
</form>
<script>setTimeout(function(){var f=document.getElementById('next');if(f){f.submit();}},400);</script>
{% else %}
<p class="ok">✅ Catalogação concluída!</p>
<p class="muted">As descrições já estão valendo pro robô. Comece uma conversa nova no WhatsApp pra sentir o efeito.</p>
<p><a href="/integracoes/whatsapp?source=google">Voltar ao painel</a></p>
{% endif %}
</body></html>'''


CATALOG_PANEL = '''<!DOCTYPE html><html lang="pt-BR"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Catálogo da planilha</title>
{% if bg.running %}<meta http-equiv="refresh" content="4">{% endif %}
<script src="https://cdn.tailwindcss.com?plugins=forms,container-queries"></script>
<script>globalThis.tailwind=globalThis.tailwind||{};globalThis.tailwind.config={darkMode:'class',theme:{extend:{colors:{
'light-primary':'#00482E','light-on-primary':'#FFFFFF','light-primary-container':'#156142','light-on-primary-container':'#92DAB2',
'light-secondary-container':'#CCEAD6','light-on-secondary-container':'#506A5B','light-error-container':'#FFDAD6',
'light-background':'#F7FAF5','light-on-background':'#191C1A','light-surface':'#F7FAF5','light-surface-container-lowest':'#FFFFFF',
'light-surface-container-low':'#F2F4EF','light-surface-container':'#ECEFEA','light-on-surface':'#191C1A',
'light-on-surface-variant':'#404943','light-outline':'#707972','light-outline-variant':'#BFC9C1',
'light-warning':'#9B4500','light-warning-container':'#FFDBCA','light-on-warning-container':'#331200',
'light-success':'#006D30','light-success-container':'#95F8A7','light-on-success-container':'#00210A'},
borderRadius:{'sm':'6px','DEFAULT':'8px','md':'12px','lg':'16px','full':'9999px'},
fontFamily:{'display':['"Red Hat Text"','sans-serif'],'headline':['"Red Hat Text"','sans-serif'],'body':['"Instrument Sans"','sans-serif'],'mono':['"Spline Sans Mono"','monospace']}}}};</script>
<link href="https://fonts.googleapis.com/css2?family=Instrument+Sans:wght@400;500;600;700&amp;family=Red+Hat+Text:wght@500;600;700&amp;family=Spline+Sans+Mono:wght@400;500&amp;display=swap" rel="stylesheet">
<link href="https://fonts.googleapis.com/css2?family=Material+Symbols+Outlined:wght,FILL@100..700,0..1&amp;display=block" rel="stylesheet">
<style>.material-symbols-outlined{display:inline-block;width:1em;height:1em;line-height:1!important;vertical-align:middle}details>summary::-webkit-details-marker{display:none}</style>
</head>
<body class="bg-light-surface text-light-on-surface font-body antialiased">
<main class="w-full max-w-4xl mx-auto px-4 sm:px-6 py-6 sm:py-8 flex flex-col gap-6">
<header class="flex flex-col gap-4">
<a href="/integracoes/whatsapp?source=google" class="inline-flex items-center gap-1 text-sm font-semibold text-light-primary hover:text-light-primary-container w-fit">
<span class="material-symbols-outlined text-[18px]" aria-hidden="true">arrow_back</span><span>Voltar às configurações</span></a>
<h1 class="font-display text-3xl sm:text-4xl font-semibold">Catálogo da planilha</h1>
</header>

<section class="flex flex-col gap-2">
<div class="flex items-center gap-4 px-4 py-3.5 rounded-md bg-light-secondary-container/45 border border-light-outline-variant">
<div class="w-9 h-9 rounded bg-light-primary/10 text-light-primary flex items-center justify-center shrink-0"><span class="material-symbols-outlined text-[20px]" aria-hidden="true">table_view</span></div>
<div class="flex-1 min-w-0 flex flex-wrap items-center justify-between gap-2">
<p class="text-sm">Conectado à planilha: <strong class="font-semibold text-light-primary">{{sheet_name or ('ID ' + book_id if book_id else 'não configurada')}}</strong></p>
<span class="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full bg-light-success-container/70 text-light-on-success-container text-xs font-semibold"><span class="w-1.5 h-1.5 rounded-full bg-light-success"></span>Ativa</span>
</div></div>
{% if message %}<div class="px-4 py-3 rounded-md bg-light-secondary-container/45 border border-light-outline-variant text-sm">{{message}}</div>{% endif %}
{% if bg.running %}<div class="flex flex-col gap-2 px-4 py-3.5 rounded-md bg-light-warning-container/40 border border-light-warning/25 text-light-on-warning-container">
<div class="flex items-start gap-4"><div class="w-9 h-9 rounded bg-light-warning/10 text-light-warning flex items-center justify-center shrink-0"><span class="material-symbols-outlined text-[20px]" aria-hidden="true">sync</span></div>
<div class="flex-1 min-w-0 flex flex-col gap-1"><h2 class="font-semibold text-base">Tarefa em andamento: {{bg.tarefa}} — {{bg.mensagem}}{% if bg.total %} ({{bg.feitas}} de {{bg.total}}){% endif %}</h2>
<p class="text-sm text-light-on-warning-container/90">Esta página se atualiza sozinha enquanto a tarefa roda em segundo plano, e o robô continua respondendo normalmente.</p></div></div>
<div class="pl-[52px]"><div class="w-full h-1.5 rounded-full bg-light-warning/15 overflow-hidden"><div class="h-full rounded-full bg-light-warning" style="width: {{ ((bg.feitas * 100) // bg.total) if bg.total else 10 }}%"></div></div></div></div>{% endif %}
</section>

<section>
<article class="bg-light-surface-container-lowest border border-light-outline-variant rounded-md p-6 shadow-sm flex flex-col gap-4">
<h2 class="font-headline text-lg font-semibold">Ações</h2>
<div class="grid grid-cols-1 md:grid-cols-2 gap-4 items-stretch">
<div class="h-full flex flex-col justify-between gap-4 p-4 rounded bg-light-surface-container-low border border-light-outline-variant/60">
<p class="text-sm text-light-on-surface-variant">Verifica a planilha na hora (sem esperar os 5 min) e só reimporta se algo mudou, sem reescrever as descrições que já existem.</p>
<form method="post" action="/integracoes/whatsapp/catalogo"><input type="hidden" name="csrf" value="{{csrf}}">
<button name="action" value="sync" {% if bg.running %}disabled{% endif %} class="w-full sm:w-auto inline-flex items-center justify-center gap-2 px-4 py-2.5 rounded bg-light-primary text-light-on-primary shadow-sm hover:bg-light-primary-container disabled:opacity-50 disabled:cursor-not-allowed transition-colors">
<span class="material-symbols-outlined text-[18px]" aria-hidden="true">refresh</span><span class="text-sm font-semibold">Atualizar agora</span></button></form>
</div>
<div class="h-full flex flex-col justify-between gap-4 p-4 rounded bg-light-surface-container-low border border-light-outline-variant/60">
<p class="text-sm text-light-on-surface-variant">Reanalisa todas as abas do zero e gera novos resumos e descrições de colunas com a IA, em segundo plano.</p>
<form method="post" action="/integracoes/whatsapp/catalogo"><input type="hidden" name="csrf" value="{{csrf}}">
<button name="action" value="recatalog-all" {% if bg.running %}disabled{% endif %} class="w-full sm:w-auto inline-flex items-center justify-center gap-2 px-4 py-2.5 rounded bg-light-surface-container-lowest text-light-primary border border-light-outline-variant hover:bg-light-secondary-container/35 hover:border-light-primary disabled:opacity-50 disabled:cursor-not-allowed transition-colors">
<span class="material-symbols-outlined text-[18px]" aria-hidden="true">auto_awesome</span><span class="text-sm font-semibold">Catalogar tudo novamente</span></button></form>
</div></div></article>
</section>

<section class="flex flex-col gap-4">
<h2 class="font-headline text-2xl font-semibold">Abas (<span class="tabular-nums">{{abas|length}}</span>)</h2>
{% if not abas %}<p class="text-sm text-light-on-warning-container">Nenhuma aba publicada ainda. Publique a planilha nas configurações.</p>{% endif %}
<div class="flex flex-col gap-4">
{% for a in abas %}<article class="bg-light-surface-container-lowest border border-light-outline-variant rounded-md p-6 shadow-sm flex flex-col gap-4">
<header class="flex flex-wrap items-center justify-between gap-2">
<div class="flex flex-wrap items-center gap-2"><h3 class="font-headline text-lg font-semibold">{{a.name}}</h3>
<span class="font-mono text-xs text-light-on-surface-variant tabular-nums px-2 py-0.5 rounded bg-light-surface-container-low">{{a.row_count}} linhas</span></div>
{% if a.catalogada %}<span class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-light-success-container/70 text-light-on-success-container text-xs font-semibold"><span class="w-1.5 h-1.5 rounded-full bg-light-success"></span>Catalogada</span>
{% else %}<span class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-light-warning-container/75 text-light-on-warning-container text-xs font-semibold"><span class="w-1.5 h-1.5 rounded-full bg-light-warning"></span>Sem descrição</span>{% endif %}
</header>
<div class="bg-light-surface-container-low rounded p-4"><p class="text-sm">
<span class="font-semibold text-light-primary mr-1">Resumo da IA:</span>{% if a.resumo %}{{a.resumo}}{% else %}<span class="text-light-on-surface-variant">Esta aba ainda não possui resumo gerado. Clique em “Catalogar só esta aba novamente”.</span>{% endif %}</p></div>
{% if a.colunas %}<details class="group rounded border border-light-outline-variant overflow-hidden">
<summary class="flex items-center justify-between gap-4 px-4 py-3 cursor-pointer select-none hover:bg-light-surface-container-low list-none">
<span class="text-sm font-semibold text-light-primary">Ver descrição das {{a.colunas|length}} colunas</span>
<span class="material-symbols-outlined text-[20px] text-light-primary group-open:rotate-180 transition-transform" aria-hidden="true">expand_more</span></summary>
<div class="border-t border-light-outline-variant bg-light-surface-container-low/60 divide-y divide-light-outline-variant/60">
{% for c in a.colunas %}<div class="px-4 py-3 flex flex-col sm:flex-row sm:items-baseline gap-1 sm:gap-4">
<span class="font-mono text-xs text-light-on-surface sm:w-48 shrink-0">{{c.name}}</span>
<p class="text-sm text-light-on-surface-variant">{{c.desc or '(sem descrição)'}}</p></div>{% endfor %}
</div></details>{% endif %}
<footer class="pt-2 border-t border-light-outline-variant/60 flex items-center justify-end">
<form method="post" action="/integracoes/whatsapp/catalogo"><input type="hidden" name="csrf" value="{{csrf}}"><input type="hidden" name="aba" value="{{a.name}}">
<button name="action" value="recatalog-one" {% if bg.running %}disabled{% endif %} class="inline-flex items-center justify-center gap-1 px-4 py-2 rounded bg-light-surface-container-lowest text-light-primary border border-light-outline-variant hover:bg-light-secondary-container/35 hover:border-light-primary disabled:opacity-50 disabled:cursor-not-allowed transition-colors">
<span class="material-symbols-outlined text-[18px]" aria-hidden="true">autorenew</span><span class="text-xs font-semibold">Catalogar só esta aba novamente</span></button></form>
</footer></article>{% endfor %}
</div></section>
</main></body></html>'''


CHATBOT_HOME = '''<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Chatbot WhatsApp</title><style>
body{font:16px system-ui;max-width:900px;margin:36px auto;padding:0 20px;color:#17324d;background:#f6f8fb}a{color:inherit;text-decoration:none}.card{display:block;background:white;padding:26px;border-radius:16px;border:1px solid #dce5ec;box-shadow:0 8px 24px #16334d12;margin-top:24px}.card:hover{border-color:#176943}.pill{display:inline-block;padding:5px 10px;border-radius:20px;background:#e8f5ed;color:#176943;font-weight:600}.muted{color:#53677d}</style>
<a href="/">Voltar ao Data Formulator</a><h1>Chatbot WhatsApp</h1><p class="muted">Conexões, planilha e configurações do chatbot.</p>
<a class="card" href="/integracoes/whatsapp"><span class="pill">{{'Conectado' if connected else 'Configurar conexão'}}</span><h2>Chatbot conectado</h2><p>Ver o status do WhatsApp/Meta, Google Sheets e NVIDIA, além de abrir ou trocar a planilha da conta de serviço.</p><strong>Abrir configurações →</strong></a></html>'''


def install(app):
    # No Windows, o sandbox usa multiprocessing/spawn, que reimporta a entrada
    # do servidor. Um processo de análise não deve criar rotas, cache ou worker.
    import multiprocessing
    if multiprocessing.current_process().name != 'MainProcess':
        return None
    if app.extensions.get('whatsapp_bridge'):
        return app.extensions['whatsapp_bridge']
    for canonical, alias in [('WHATSAPP_ACCESS_TOKEN', 'WHATSAPP_TOKEN'),
                             ('WHATSAPP_GRAPH_VERSION', 'GRAPH_API_VERSION')]:
        if not os.environ.get(canonical) and os.environ.get(alias):
            os.environ[canonical] = os.environ[alias]
    home = Path(os.environ.get('DATA_FORMULATOR_HOME', str(Path.home() / '.data_formulator'))).resolve()
    home.mkdir(parents=True, exist_ok=True)
    root = home / 'whatsapp'
    if env_true('WHATSAPP_CACHE_ONLY'):
        import tempfile
        import atexit
        import shutil
        root = Path(tempfile.mkdtemp(prefix='df-whatsapp-cache-'))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    store = Store(root / 'messages.sqlite3')
    online = os.environ.get('HOST', '127.0.0.1') not in ('127.0.0.1', 'localhost', '::1')
    user, password = os.environ.get('WEB_ADMIN_USER', ''), os.environ.get('WEB_ADMIN_PASSWORD', '')
    if online and (not user or len(password) < 12):
        raise ValueError('Defina WEB_ADMIN_USER e WEB_ADMIN_PASSWORD com ao menos 12 caracteres antes de abrir online.')
    enabled = env_true('WHATSAPP_ENABLED')
    if enabled:
        required = ('WHATSAPP_ACCESS_TOKEN', 'WHATSAPP_PHONE_NUMBER_ID', 'WHATSAPP_GRAPH_VERSION', 'WHATSAPP_VERIFY_TOKEN', 'META_APP_SECRET', 'FLASK_SECRET_KEY')
        if any(not os.environ.get(name, '').strip() for name in required):
            missing = [name for name in required if not os.environ.get(name, '').strip()]
            raise ValueError('Faltam configurações do WhatsApp: ' + ', '.join(missing))
        if not re.fullmatch(r'v\d+\.\d+', os.environ['WHATSAPP_GRAPH_VERSION']) or not re.fullmatch(r'\d+', os.environ['WHATSAPP_PHONE_NUMBER_ID']):
            raise ValueError('Confira WHATSAPP_GRAPH_VERSION (ex.: vXX.0) e WHATSAPP_PHONE_NUMBER_ID (ID numérico da Meta).')
    @app.before_request
    def protect_panel():
        if request.path in ('/healthz', '/webhooks/whatsapp', '/api/chat'):
            return None
        if user and password:
            auth = request.authorization
            if not auth or not same(auth.username or '', user) or not same(auth.password or '', password):
                return Response('Acesso administrativo protegido.', 401, {'WWW-Authenticate': 'Basic realm="Data Formulator"'})

    @app.after_request
    def integration_link(response):
        if request.path == '/' and response.status_code == 200 and response.mimetype == 'text/html':
            # O index original vem de send_from_directory (FileWrapper/passthrough).
            response.direct_passthrough = False
            html = response.get_data(as_text=True)
            link = '<a href="/chatbot-whatsapp" style="position:fixed;bottom:16px;left:48px;z-index:9999;background:#176943;color:white;padding:9px 14px;border-radius:7px;text-decoration:none;font:14px system-ui">Chatbot WhatsApp</a>'
            response.set_data(html.replace('</body>', link + '</body>'))
            response.headers.pop('ETag', None)
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.get('/healthz')
    def wa_health():
        return jsonify(status='ok')

    @app.get('/download-projeto')
    def download_projeto():
        """Baixa todos os arquivos do projeto em um ZIP (protegido por login)."""
        import io
        import zipfile
        from flask import send_file
        projeto = Path(__file__).resolve().parent
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            for arquivo in sorted(projeto.iterdir()):
                if arquivo.is_file() and not arquivo.name.startswith('.env'):
                    zf.write(arquivo, arquivo.name)
        buf.seek(0)
        return send_file(buf, as_attachment=True, download_name='projeto-backup.zip', mimetype='application/zip')

    @app.route('/webhooks/whatsapp', methods=['GET', 'POST'])
    def wa_webhook():
        if not enabled:
            return Response('WhatsApp desativado', 503)
        if request.method == 'GET':
            valid = request.args.get('hub.mode') == 'subscribe' and same(
                request.args.get('hub.verify_token', ''), os.environ['WHATSAPP_VERIFY_TOKEN'])
            return Response(request.args.get('hub.challenge', '') if valid else 'Não autorizado', 200 if valid else 403)
        if request.content_length and request.content_length > 1024 * 1024:
            return Response('Payload grande demais', 413)
        raw = request.get_data()
        if len(raw) > 1024 * 1024:
            return Response('Payload grande demais', 413)
        if not valid_signature(raw, request.headers.get('X-Hub-Signature-256', ''), os.environ['META_APP_SECRET']):
            return Response('Assinatura inválida', 403)
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError()
            items = incoming(payload, os.environ['WHATSAPP_PHONE_NUMBER_ID'])
            store.enqueue(items)
        except (ValueError, TypeError, AttributeError):
            return Response('Payload inválido', 400)
        except OverflowError:
            return Response('Fila cheia, tente novamente', 503)
        worker.wake.set()
        return jsonify(status='received')

    def available_workspaces():
        found = {}
        users = home / 'users'
        if users.exists():
            for manifest in users.glob('*/workspaces/*/workspace.yaml'):
                path = manifest.parent.resolve()
                if path.is_relative_to(users):
                    key = str(path.relative_to(home)).replace('\\', '/')
                    found[key] = path
        return found

    def provider_models(registry, provider):
        models = []
        for model in registry.list_public():
            config = registry.get_config(model['id'])
            if config and model_is_provider(config, provider):
                models.append(model)
        return models

    def google_account_status():
        configured = os.environ.get('GOOGLE_SERVICE_ACCOUNT_FILE', '').strip()
        if not configured:
            return 'não configurada'
        path = Path(configured).expanduser()
        if not path.is_absolute():
            path = Path(os.environ.get('DATA_FORMULATOR_ENV_DIR', '.')) / path
        return 'arquivo configurado' if path.is_file() else 'arquivo não encontrado'

    def connection_status(config, registry):
        model_config = registry.get_config(config.get('model_id', '')) if config.get('model_id') else None
        nvidia = 'modelo NVIDIA publicado' if model_config and model_is_provider(model_config, 'nvidia') else 'aguardando modelo NVIDIA'
        groq = 'modelo Groq disponível no Data Formulator' if provider_models(registry, 'groq') else 'Groq não localizado no registro de modelos'
        return google_account_status(), nvidia, groq

    @app.get('/chatbot-whatsapp')
    def wa_home():
        try:
            config = read_config(root)
        except ValueError:
            config = {}
        connected = bool(enabled and config.get('revision'))
        return render_template_string(CHATBOT_HOME, connected=connected)

    @app.route('/integracoes/whatsapp', methods=['GET', 'POST'])
    def wa_panel():
        from data_formulator.model_registry import model_registry
        workspaces = available_workspaces()
        # Este servidor não inicia a UI web do Data Formulator, então não há
        # "sessões do sistema" para importar. A conta de serviço Google é o
        # único caminho. Só mostra o seletor de sessões se ?source=sessions
        # for pedido explicitamente (instalação local que já tenha sessões).
        if request.values.get('source') == 'google' or (
                request.values.get('source') != 'sessions' and not workspaces):
            return wa_google()
        selected = request.values.get('workspace', '')
        message = ''
        config = {}
        try:
            config = read_config(root)
        except ValueError:
            pass
        csrf = session.setdefault('wa_csrf', secrets.token_urlsafe(32))
        tables = []
        if selected in workspaces:
            try:
                # O painel inicial e o teste da planilha publicada não precisam
                # importar o Workspace do editor de sessões locais.
                from data_formulator.datalake.workspace import Workspace
                workspace = Workspace(identity_id='whatsapp:editor', workspace_path=workspaces[selected])
                tables = [{'name': name, 'rows': workspace.get_table_metadata(name).row_count} for name in workspace.list_tables()]
            except Exception as exc:
                log_failure('Leitura da sessão no painel', exc)
                message = 'Não foi possível abrir essa sessão. Consulte os logs. A planilha já publicada continua configurada.'
                if request.method == 'POST':
                    return Response('Não foi possível abrir a sessão selecionada. Reabra o painel e consulte os logs.', 503)
        if request.method == 'POST':
            if not same(request.form.get('csrf', ''), csrf):
                return Response('Reabra a página e tente novamente.', 403)
            model_id = request.form.get('model_id', '')
            chosen = request.form.getlist('tables')
            model_config = model_registry.get_config(model_id)
            if selected not in workspaces or not model_config or not model_is_provider(model_config, 'nvidia') or len(request.form.get('rules', '')) > 10000:
                return Response('Confira a sessão, o modelo e as orientações.', 400)
            try:
                config = publish(root, workspaces[selected], chosen, model_id, request.form.get('rules', ''))
                message = 'Dados publicados. Somente essas tabelas serão copiadas para cada conversa do WhatsApp.'
            except Exception as exc:
                log.warning('Publicação WhatsApp falhou: %s', type(exc).__name__)
                message = 'Não foi possível publicar. Confira as tabelas e os logs do sistema.'
        from datetime import datetime
        jobs = store.latest()
        for job in jobs:
            job['when'] = datetime.fromtimestamp(job['received']).strftime('%d/%m %H:%M')
        google_status, nvidia_status, groq_status = connection_status(config, model_registry)
        _google_ok = google_status == 'arquivo configurado'
        _nvidia_ok = 'publicado' in nvidia_status
        conexoes = [
            {'nome': 'WhatsApp / Meta', 'ok': bool(enabled), 'rotulo': 'Conectado' if enabled else 'Pendente'},
            {'nome': 'Google Sheets', 'ok': _google_ok, 'rotulo': 'Conectado' if _google_ok else 'Pendente'},
            {'nome': 'IA (NVIDIA)', 'ok': _nvidia_ok, 'rotulo': 'Ativa' if _nvidia_ok else 'Pendente'},
        ]
        return render_template_string(PANEL, message=message, workspaces=[{'id': k, 'name': k} for k in sorted(workspaces)],
                                      selected=selected, tables=tables, models=provider_models(model_registry, 'nvidia'), config=config,
                                      csrf=csrf, enabled=enabled, webhook=request.url_root.rstrip('/') + '/webhooks/whatsapp',
                                      stats=store.stats(), jobs=jobs, google_status=google_status,
                                      nvidia_status=nvidia_status, groq_status=groq_status, conexoes=conexoes,
                                      sheet_name=sheet_title(), book_id=os.environ.get('GOOGLE_SPREADSHEET_ID', '').strip())

    @app.route('/integracoes/whatsapp/google', methods=['GET', 'POST'])
    def wa_google():
        from data_formulator.model_registry import model_registry
        csrf = session.setdefault('wa_csrf', secrets.token_urlsafe(32))
        books, tabs, message = [], [], ''
        book_id = request.form.get('book_id', '').strip()
        if request.method == 'POST' and not same(request.form.get('csrf', ''), csrf):
            return Response('Reabra a página e tente novamente.', 403)
        if request.method in ('GET', 'POST'):
            try:
                from google_sheets_data_loader import GoogleSheetsDataLoader
                action = request.form.get('action') if request.method == 'POST' else 'books'
                if action == 'books':
                    # Não prende a listagem ao GOOGLE_SPREADSHEET_ID do .env.
                    loader = GoogleSheetsDataLoader({'spreadsheet_id': ''})
                    for node in loader.ls():
                        match = re.search(r'\[([A-Za-z0-9_-]+)\]$', node.path[0])
                        if match:
                            books.append({'id': match.group(1), 'name': node.name})
                    if not books:
                        message = 'Nenhuma planilha encontrada. Compartilhe uma planilha com o client_email da conta de serviço.'
                elif action in ('open', 'publish', 'catalogar'):
                    if not re.fullmatch(r'[A-Za-z0-9_-]{5,200}', book_id):
                        raise ValueError('Informe somente o ID da planilha, não o link completo.')
                    loader = GoogleSheetsDataLoader({'spreadsheet_id': book_id})
                    parents = loader.ls()
                    if not parents:
                        raise ValueError('Planilha não encontrada para essa conta de serviço.')
                    nodes = loader.ls(parents[0].path)
                    tabs = [{'id': n.metadata['_source_name'], 'name': n.name} for n in nodes]
                    if action in ('publish', 'catalogar'):
                        model_id = request.form.get('model_id', '')
                        rules = request.form.get('rules', '')
                        selected = set(request.form.getlist('tabs'))
                        if not selected or selected - {t['id'] for t in tabs}:
                            raise ValueError('Selecione ao menos uma aba disponível.')
                        model_config = model_registry.get_config(model_id)
                        if not model_config or not model_is_provider(model_config, 'nvidia') or len(rules) > 10000:
                            raise ValueError('Selecione um modelo NVIDIA para o Chatbot e confira as orientações.')
                        from data_formulator.datalake.workspace import Workspace

                        def _importar(ws):
                            nomes = []
                            for node in nodes:
                                if node.metadata['_source_name'] not in selected:
                                    continue
                                table = loader.fetch_data_as_arrow(node.metadata['_source_name'])
                                if table.num_columns == 0 or table.num_rows == 0:
                                    continue
                                meta = ws.write_parquet_from_arrow(table, node.name)
                                meta.description = node.metadata.get('description', '')
                                ws.add_table_metadata(meta)
                                nomes.append(meta.name)
                            if not nomes:
                                raise ValueError('As abas selecionadas estão vazias.')
                            return nomes

                        if action == 'catalogar':
                            # Publica JÁ (o robô funciona na hora) e depois cataloga
                            # aba por aba na página — uma por requisição, sem estourar
                            # o tempo do servidor. Cada aba catalogada já vale pro robô.
                            import tempfile
                            with tempfile.TemporaryDirectory(prefix='df-google-import-') as staging:
                                workspace = Workspace(identity_id='whatsapp:google-editor', workspace_path=Path(staging))
                                imported = _importar(workspace)
                                cfg_pub = publish(root, Path(staging), imported, model_id, rules)
                            return render_template_string(CATALOG_STEP, csrf=csrf,
                                revision=cfg_pub['revision'], total=len(cfg_pub.get('tables') or imported),
                                done=0, idx=0, finished=False, current='')
                        # publish direto (sem catalogar): caminho antigo, staging temporário
                        import tempfile
                        with tempfile.TemporaryDirectory(prefix='df-google-import-') as staging:
                            workspace = Workspace(identity_id='whatsapp:google-editor', workspace_path=Path(staging))
                            imported = _importar(workspace)
                            publish(root, Path(staging), imported, model_id, rules)
                        return redirect('/integracoes/whatsapp')
                elif action == 'publicar-catalogo':
                    # Vem da página de revisão: aplica as descrições (editadas por
                    # você) no staging já catalogado e publica oficialmente.
                    from data_formulator.datalake.workspace import Workspace
                    staging_id = request.form.get('staging_id', '').strip()
                    if not re.fullmatch(r'[0-9a-f]{32}', staging_id):
                        raise ValueError('Catalogação inválida. Refaça a catalogação.')
                    staging = root / 'catalog-staging' / staging_id
                    if not staging.exists():
                        raise ValueError('Catalogação expirada ou já publicada. Refaça a catalogação.')
                    model_id = request.form.get('model_id', '')
                    rules = request.form.get('rules', '')
                    model_config = model_registry.get_config(model_id)
                    if not model_config or not model_is_provider(model_config, 'nvidia') or len(rules) > 10000:
                        raise ValueError('Selecione um modelo NVIDIA para o Chatbot e confira as orientações.')
                    workspace = Workspace(identity_id='whatsapp:catalog', workspace_path=staging)
                    nomes = workspace.list_tables()
                    if not nomes:
                        raise ValueError('Catalogação vazia. Refaça a catalogação.')
                    for i, nm in enumerate(nomes):
                        meta = workspace.get_table_metadata(nm)
                        tdesc = request.form.get('T_%d' % i)
                        if tdesc is not None:
                            meta.description = tdesc.strip()[:2000]
                        for j, col in enumerate(meta.columns):
                            cdesc = request.form.get('C_%d_%d' % (i, j))
                            if cdesc is not None:
                                col.description = cdesc.strip()[:500]
                        workspace.add_table_metadata(meta)
                    publish(root, staging, nomes, model_id, rules)
                    import shutil as _shutil
                    _shutil.rmtree(staging, ignore_errors=True)
                    return redirect('/integracoes/whatsapp')
                elif action == 'catalogar-passo':
                    # Cataloga UMA aba da planilha já publicada e salva na hora.
                    # A página chama de novo pra próxima, uma por vez.
                    from data_formulator.datalake.workspace import Workspace
                    config = read_config(root)
                    revision = config['revision']
                    nomes = config.get('tables') or []
                    snapshot = root / 'snapshots' / revision
                    if not nomes or not snapshot.exists():
                        raise ValueError('Catalogação: publique a planilha primeiro.')
                    try:
                        idx = int(request.form.get('idx', '0'))
                    except ValueError:
                        idx = 0
                    total = len(nomes)
                    current = ''
                    if 0 <= idx < total:
                        workspace = Workspace(identity_id='whatsapp:catalog', workspace_path=snapshot)
                        cat_cfg = catalog_model_config(model_registry, config.get('model_id', ''))
                        if cat_cfg:
                            catalog_tables(workspace, [nomes[idx]], cat_cfg)
                        current = nomes[idx]
                    done = min(idx + 1, total)
                    finished = done >= total
                    return render_template_string(CATALOG_STEP, csrf=csrf, revision=revision,
                        total=total, done=done, idx=done, finished=finished, current=current)
                else:
                    raise ValueError('Escolha buscar, abrir ou importar a planilha.')
            except Exception as exc:
                log_failure('Importação Google no painel', exc)
                # Mensagens do conector são próprias, sem chaves ou conteúdo de células.
                safe_errors = ('Informe somente', 'Selecione ao menos', 'Selecione um modelo', 'Confira o modelo',
                               'As abas selecionadas', 'Catalogação', 'Planilha não encontrada',
                               'Confira GOOGLE_SERVICE_ACCOUNT_FILE', 'O JSON não é',
                               'Google recusou', 'Falha de conexão')
                message = str(exc) if isinstance(exc, ValueError) and str(exc).startswith(safe_errors) else 'Não foi possível importar. Confira o JSON, compartilhamento e as APIs Google Sheets e Drive; veja o diagnóstico no terminal.'
        _wa_ok = enabled
        _google_ok = google_account_status() == 'arquivo configurado'
        _nvidia_ok = bool(provider_models(model_registry, 'nvidia'))
        conexoes = [
            {'nome': 'WhatsApp / Meta', 'ok': _wa_ok, 'rotulo': 'Conectado' if _wa_ok else 'Pendente'},
            {'nome': 'Google Sheets', 'ok': _google_ok, 'rotulo': 'Conectado' if _google_ok else 'Pendente'},
            {'nome': 'IA (NVIDIA)', 'ok': _nvidia_ok, 'rotulo': 'Ativa' if _nvidia_ok else 'Pendente'},
        ]
        return render_template_string(GOOGLE_PANEL, csrf=csrf, books=books, tabs=tabs,
                                      book_id=book_id, message=message, models=provider_models(model_registry, 'nvidia'),
                                      sheet_name=sheet_title(), conexoes=conexoes)

    @app.route('/integracoes/whatsapp/catalogo', methods=['GET', 'POST'])
    def wa_catalog():
        csrf = session.setdefault('wa_csrf', secrets.token_urlsafe(32))
        msgs = {'sync-ok': 'Verificação iniciada. Se a planilha mudou, ele reimporta e recataloga sozinho.',
                'cat-all': 'Recatalogação de todas as abas iniciada em segundo plano.',
                'cat-one': 'Recatalogação da aba iniciada em segundo plano.',
                'busy': 'Já existe uma tarefa em andamento. Aguarde terminar antes de iniciar outra.'}
        if request.method == 'POST':
            if not same(request.form.get('csrf', ''), csrf):
                return Response('Reabra a página e tente novamente.', 403)
            action = request.form.get('action', '')
            code = 'busy'
            if action == 'sync':
                code = 'sync-ok' if start_sync_now(root) else 'busy'
            elif action == 'recatalog-all':
                code = 'cat-all' if start_recatalog(root) else 'busy'
            elif action == 'recatalog-one':
                aba = request.form.get('aba', '').strip()
                code = 'cat-one' if (aba and start_recatalog(root, only=aba)) else 'busy'
            return redirect('/integracoes/whatsapp/catalogo?m=' + code)
        try:
            abas = catalog_overview(root)
        except Exception as exc:
            log_failure('Painel de catálogo falhou ao ler as abas', exc)
            abas = []
        book_id = os.environ.get('GOOGLE_SPREADSHEET_ID', '').strip()
        message = msgs.get(request.args.get('m', ''), '')
        return render_template_string(CATALOG_PANEL, csrf=csrf, abas=abas,
                                      sheet_name=sheet_title(), book_id=book_id,
                                      bg=background_status(), message=message)

    @app.post('/integracoes/whatsapp/testar')
    def wa_test_agent():
        if not same(request.form.get('csrf', ''), session.get('wa_csrf', '')) or not session.get('wa_csrf'):
            return Response('Reabra o painel de integração e tente novamente.', 403)
        question = request.form.get('question', '').strip()
        if not question or len(question) > 8000:
            return Response('Digite uma pergunta de até 8000 caracteres.', 400)
        # A conversa de teste também é serializada; duas abas do painel não misturam resultados.
        with test_lock:
            try:
                answer, history, key, revision = ask(app, root, store, 'painel-admin-teste', question)
                store.save_history(key, revision, history)
            except Exception as exc:
                log_failure('Teste do agente falhou', exc)
                answer = 'O agente não concluiu a análise. Confira os logs do Data Formulator. Nenhuma mensagem foi enviada.'
        return render_template_string('''<!doctype html><html lang="pt-BR"><meta charset="utf-8"><title>Teste do agente</title><body style="font:16px system-ui;max-width:900px;margin:30px auto;padding:20px"><a href="/integracoes/whatsapp">Voltar à integração</a><h1>Teste do agente</h1><h2>Sua pergunta</h2><p>{{question}}</p><h2>Resposta</h2><div style="white-space:pre-wrap">{{answer}}</div><p>Nenhuma mensagem foi enviada ao WhatsApp.</p></body></html>''', question=question, answer=answer)

    @app.route('/api/chat', methods=['GET', 'POST'])
    def api_chat():
        # Cliente de terminal (ex.: PowerShell): manda a pergunta com um token
        # Bearer e recebe a resposta em JSON. Usa o MESMO motor do painel/WhatsApp
        # (a função ask()), então responde igual ao Data Formulator.
        token = (os.environ.get('API_CHAT_TOKEN', '').strip()
                 or os.environ.get('ADMIN_TOKEN', '').strip()
                 or os.environ.get('WHATSAPP_VERIFY_TOKEN', '').strip())
        if not token:
            return jsonify(erro='Defina API_CHAT_TOKEN no servidor.'), 503
        header = request.headers.get('Authorization', '')
        enviado = header[7:].strip() if header[:7].lower() == 'bearer ' else (
            request.args.get('token', '') or request.form.get('token', ''))
        if not same(enviado, token):
            return jsonify(erro='Não autorizado. Cabeçalho Authorization: Bearer <token>.'), 401
        corpo = request.get_json(silent=True) or {}
        pergunta = (request.args.get('q') or corpo.get('q') or corpo.get('pergunta')
                    or request.form.get('q') or '').strip()
        if not pergunta:
            return jsonify(erro='Envie a pergunta no parâmetro q.'), 400
        if len(pergunta) > 8000:
            return jsonify(erro='Pergunta de até 8000 caracteres.'), 400
        # No plano gratuito o disco é efêmero: se ainda não há publicação,
        # reconstrói a planilha a partir do Google antes de responder.
        try:
            if not (root / 'config.json').exists() and env_true('WHATSAPP_RESTORE_FROM_GOOGLE'):
                restore_from_google(root)
        except Exception as exc:
            log_failure('api/chat: restauração da planilha falhou', exc)
            return jsonify(erro='Não foi possível carregar a planilha. Confira os logs.', resposta=''), 500
        with test_lock:
            try:
                answer, history, key, revision = ask(app, root, store, 'api-terminal', pergunta)
                store.save_history(key, revision, history)
            except Exception as exc:
                log_failure('api/chat: agente falhou', exc)
                return jsonify(erro=str(exc), resposta=''), 500
        return jsonify(pergunta=pergunta, resposta=answer)

    test_lock = threading.Lock()
    worker = Worker(app, root, store)
    worker._lock_path = home / '.whatsapp-worker.lock'
    app.extensions['whatsapp_bridge'] = worker
    # Pré-carrega, uma única vez e no processo principal, todos os módulos
    # pesados usados sob demanda pelo painel, pelo agente e pela restauração.
    # Sem isto, a thread de restauração do Google e a primeira requisição do
    # painel importam os mesmos módulos do Data Formulator ao mesmo tempo no
    # startup e uma delas recebe um módulo parcialmente inicializado
    # (ImportError 'cannot import name ... circular import'), virando erro 500.
    # Importar aqui, antes de abrir requisições e antes da thread de
    # restauração, garante que todos já estejam completos em sys.modules.
    try:
        import google_sheets_data_loader  # noqa: F401
        from data_formulator.model_registry import model_registry  # noqa: F401
        from data_formulator.datalake.workspace import Workspace  # noqa: F401
        from data_formulator.analyst.agent import AnalystAgent  # noqa: F401
        from data_formulator.agents.client_utils import Client  # noqa: F401
        log.info('Conector Google e módulos do Data Formulator carregados no startup.')
    except Exception:
        log.exception('Falha ao pré-carregar módulos no startup')
    # Auto-catalogação: se a planilha publicada perdeu as descrições (ex.: o disco
    # do host limpou e reimportou o cru), recataloga sozinho em segundo plano. Assim
    # a velocidade não se perde a cada reinício. Desligue com WHATSAPP_AUTO_CATALOG=false.
    def _auto_catalog():
        if os.environ.get('WHATSAPP_AUTO_CATALOG', 'true').strip().lower() == 'false':
            return
        try:
            auto_catalog_if_needed(root)
        except Exception as exc:
            log_failure('Auto-catalogação no startup', exc)

    # Sincronização automática com a planilha: o chatbot verifica (de forma barata)
    # se a planilha do Google mudou e, só quando mudou, reimporta e recataloga
    # sozinho. Dispara no boot e de tempos em tempos (WHATSAPP_SYNC_MINUTES, padrão
    # 5; 0 desliga o timer). Desligue tudo com WHATSAPP_AUTO_SYNC=false.
    def _sync_now():
        if os.environ.get('WHATSAPP_AUTO_SYNC', 'true').strip().lower() == 'false':
            return
        try:
            sync_if_changed(root)
        except Exception as exc:
            log_failure('Sincronizacao com a planilha', exc)

    tem_planilha = bool(os.environ.get('GOOGLE_SPREADSHEET_ID', '').strip())
    if tem_planilha:
        def _startup():
            _sync_now()      # primeira carga / pega mudancas (reimporta so se mudou)
            _auto_catalog()  # garante descricoes se faltarem (no-op se ja catalogado)

        threading.Thread(target=_startup, name='whatsapp-google-sync', daemon=True).start()

        try:
            _sync_minutos = int(os.environ.get('WHATSAPP_SYNC_MINUTES', '5'))
        except ValueError:
            _sync_minutos = 5
        if _sync_minutos > 0 and os.environ.get('WHATSAPP_AUTO_SYNC', 'true').strip().lower() != 'false':
            def _sync_loop():
                import time as _t
                while True:
                    _t.sleep(_sync_minutos * 60)
                    _sync_now()
            threading.Thread(target=_sync_loop, name='whatsapp-sheet-sync', daemon=True).start()
    else:
        # Sem planilha do Google configurada: ainda assim recataloga se já houver
        # publicação sem descrições (ex.: alguém publicou direto, sem catalogar).
        threading.Thread(target=_auto_catalog, name='whatsapp-autocatalog', daemon=True).start()
    if enabled and os.environ.get('WHATSAPP_START_WORKER', 'true').lower() == 'true':
        worker.start()
    return worker
