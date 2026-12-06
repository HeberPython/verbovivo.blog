"""Independent GitHub watchdog. One issue per outage; no content processing."""
import json
import os
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

REPO = 'HeberPython/verbovivo.blog'
TITLE = '[Editorial monitor] intervenção necessária no agendador'
MARKER = '<!-- verbovivo-scheduler-watchdog-v1 -->'


def api(path, token, method='GET', body=None):
    request = Request('https://api.github.com/repos/' + REPO + '/' + path,
                      data=json.dumps(body).encode() if body is not None else None,
                      method=method, headers={'Authorization': 'Bearer ' + token,
                          'Accept': 'application/vnd.github+json', 'User-Agent': 'VerboVivo-Watchdog',
                          'X-GitHub-Api-Version': '2022-11-28'})
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def detect(runs, token_status, now):
    problems = []
    if token_status != 200:
        problems.append('dedicated_token_http_' + str(token_status))
    active = [r for r in runs if r['status'] in ('queued','in_progress','waiting','pending','requested')]
    for run in active:
        started = datetime.fromisoformat(run['created_at'].replace('Z','+00:00'))
        if (now-started).total_seconds() > 3600:
            problems.append('workflow_stalled_over_60_minutes')
    local = now.astimezone(ZoneInfo('America/Sao_Paulo'))
    # The historical private dispatcher operates 07:00 through 22:59.
    if 7 <= local.hour < 23 and not active:
        processing = [r for r in runs if r.get('display_title') == 'Editorial / all']
        if not processing or (now-datetime.fromisoformat(processing[0]['created_at'].replace('Z','+00:00'))).total_seconds() > 1200:
            problems.append('processing_heartbeat_missing_over_20_minutes')
        completed = [r for r in processing if r['status']=='completed'][:3]
        if len(completed)==3 and all(r.get('conclusion')=='failure' for r in completed):
            problems.append('three_consecutive_processing_failures')
    return sorted(set(problems))


def main():
    token=os.environ['GITHUB_TOKEN']
    dedicated=os.environ.get('EDITORIAL_DISPATCH_TOKEN','')
    status=0
    if dedicated:
        try:
            api('actions/workflows/editorial-agent.yml',dedicated)
            status=200
        except HTTPError as error:
            status=error.code
    runs=api('actions/workflows/editorial-agent.yml/runs?branch=main&per_page=100',token)['workflow_runs']
    problems=detect(runs,status,datetime.now(timezone.utc))
    issues=api('issues?state=open&per_page=100',token)
    existing=next((i for i in issues if i.get('title')==TITLE and MARKER in (i.get('body') or '')),None)
    if problems and not existing:
        body=MARKER+'\nO monitor independente detectou:\n\n'+''.join('- `'+p+'`\n' for p in problems)
        body+='\nVerificar o token fine-grained dedicado (somente este repositório, Actions read/write) e o dispatcher privado. Não substituir por credencial ampla. Nenhum token ou conteúdo de e-mail foi registrado.'
        api('issues',token,'POST',{'title':TITLE,'body':body})
        print('Incident opened; no repeated notification while it remains open.')
    elif not problems and existing:
        api('issues/'+str(existing['number']),token,'PATCH',{'state':'closed','state_reason':'completed'})
        print('Recovery recorded; incident closed.')
    else:
        print('Existing incident unchanged.' if problems else 'Scheduler checks healthy.')
    print(json.dumps({'problems':problems,'token_read_status':status}))


if __name__=='__main__':
    main()
