"""Bootstrap only the private Umbrel app volume, then drop privileges."""
import os
import secrets
from pathlib import Path

os.umask(0o077)
os.chown('/data', 1000, 1000)
os.setgroups([])
os.setgid(1000)
os.setuid(1000)
secret = Path('/data/ledger-password.txt')
if not secret.exists():
    with secret.open('x', encoding='utf-8') as f:
        f.write(secrets.token_urlsafe(24) + '\n')
os.environ['LEDGER_PASSWORD'] = secret.read_text(encoding='utf-8').strip()
os.execvp('python', ['python', '-u', '/app/server.py'])
