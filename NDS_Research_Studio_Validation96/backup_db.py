"""SQLite online backup. Destination must be new and private."""
import os,sqlite3,sys,pathlib
from app import DB
if len(sys.argv)!=2:raise SystemExit('Usage: python backup_db.py /private/path/new_backup.sqlite3')
p=pathlib.Path(sys.argv[1]);p.parent.mkdir(parents=True,exist_ok=True)
if not DB.exists() or p.exists():raise SystemExit('Source missing or destination exists.')
s=sqlite3.connect(str(DB));d=sqlite3.connect(str(p));s.backup(d);status=d.execute('PRAGMA integrity_check').fetchone()[0];d.close();s.close()
try:os.chmod(p,0o600)
except OSError:pass
if status!='ok':raise SystemExit('Backup integrity check failed.')
print('Backup verified:',p)
