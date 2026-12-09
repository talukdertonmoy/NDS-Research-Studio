"""Railway startup: require a volume, initialize exactly once, drop privileges."""
import os
import pathlib
import pwd
import sys

mount = os.environ.get('RAILWAY_VOLUME_MOUNT_PATH')
if mount != '/app/instance':
    raise SystemExit('Attach a Railway persistent volume at /app/instance before starting.')
root = pathlib.Path(mount)
if not root.is_dir() or not os.path.ismount(root):
    raise SystemExit('Persistent mount is not available; refusing to create an ephemeral database.')
os.environ['NDS_DB'] = str(root / 'nds_validation96.sqlite3')
os.environ['NDS_SECURE_COOKIE'] = '1'
os.umask(0o077)
if os.getuid() == 0:
    user = pwd.getpwnam('nds')
    os.chown(root, user.pw_uid, user.pw_gid)
    os.chmod(root, 0o700)
    os.setgroups([])
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
import app
if not app.DB.exists():
    app.init()
with app.db() as conn:
    if conn.execute('SELECT count(*) FROM users').fetchone()[0] != 5:
        raise SystemExit('Unexpected account count; check the existing study database.')
import uvicorn
uvicorn.run(app.app, host='0.0.0.0', port=int(os.environ.get('PORT', '8000')), workers=1)
