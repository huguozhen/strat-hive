#!/opt/strathive-data/runtime/bin/python3.14 -IB
"""Compatibility CLI for the native OpenClaw data agent. No separate model runtime."""
import json
from pathlib import Path
import subprocess
import sys

import httpx


def main():
    if len(sys.argv) != 2:
        raise SystemExit('strathive-data-agent "<request>" | --health | --check | --retry-financial')
    task = sys.argv[1]
    home = Path.home()
    root = home / '.config/strathive-bridge'
    cfg = json.loads((root/'config.json').read_text())
    chat = (root/'data.group').read_text().strip()
    if not chat.startswith('oc_'):
        raise SystemExit('data group not ready')
    key = 'agent:data:feishu:group:' + chat
    cli = [cfg.get('openclaw') or 'openclaw']
    if cfg.get('openclaw_profile'):
        cli += ['--profile', cfg['openclaw_profile']]
    if task == '--check':
        sessions = json.loads(subprocess.check_output([*cli,'sessions','--agent','data','--json']))
        if not any(row['key']==key for row in sessions['sessions']):
            raise SystemExit('missing group session')
        print('OpenClaw data session OK')
    if task in ('--check','--health','--retry-financial'):
        conf = json.loads((home/'.config/strathive/data-dev.json').read_text())
        op = 'refresh' if task == '--retry-financial' else 'health'
        r = httpx.post(f"http://127.0.0.1:{conf['port']}/ops/{op}", json={}, trust_env=False,
                       headers={'Authorization':'Bearer '+conf['token']},timeout=90)
        r.raise_for_status()
        print(json.dumps(r.json()['result'],ensure_ascii=False))
        return
    # stdin keeps the user's actual request out of the child command line.
    raise SystemExit(subprocess.run([*cli,'agent','--agent','data','--session-key',key,
                                     '--message-file','-'], input=task,text=True).returncode)


if __name__ == '__main__':
    main()
