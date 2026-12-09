# Railway deployment - NDS Validation96

This is a deployment-ready copy of v1.3, not a live deployment. No changes to the 96-pair selection, scoring, training, qualification or calibration policy. Local Windows and Docker Compose launchers remain unchanged. Do not commit or upload your previous study database, account credentials, or exports to a repository.

1. Create a Railway project and a single service from a **private** repository or CLI upload of this extracted directory. Review hosting charges, access controls and research-data permissions. Do not make the source repository public: it contains news texts, machine scores and teaching answer keys.
2. Attach a persistent volume at **/app/instance** before starting the service. The provided railway.toml selects Dockerfile.railway and the /health endpoint. Do not configure a conflicting start command. Run one replica only. The startup script refuses to start without the mounted volume, uses Railway's PORT and initializes the database only if absent. It starts as root only to assign permissions to the mounted directory, then drops to the nds user. If necessary set RAILWAY_RUN_UID=0.
3. Deploy. Check the startup and healthcheck results. Generate the Railway HTTPS domain under Public Networking. Do not use plain HTTP or open raw TCP access. Secure session cookies are required in cloud mode.
4. Retrieve the initial credentials **privately** through the authenticated Railway SSH/volume access, never from public routes or logs. The file is /app/instance/initial_credentials.json (volume-relative /initial_credentials.json). Change all initial passwords on first login; distribute only the assigned password to each user. Delete this credential file after distribution. Do not send secrets in public chat or publish them.
5. Sign in as admin, review the academy and protocol, then verify A1/A2/B1/B2 cannot access coordinator exports or one another's annotations. Verify all study gates. Check that a restart preserves the database and that the health endpoint reports readiness. Perform this test before real annotation.
6. Enable daily volume backups and use the app's consistent SQLite backup script periodically through authenticated server access. Download research exports privately. Never wipe the volume, run a destructive reinitialization or scale replicas against the same SQLite database. If a volume is missing, fix the mount rather than removing the startup guard. Preserve older study databases separately.

This copy has not been hosted or subjected to a professional security audit. The public login page will be internet reachable after domain creation, while research routes require authorization. A persistent volume and secure cookies are not a substitute for a full security review. If research policy requires restricted network access, arrange it before publishing a domain.

Official references: https://docs.railway.com/volumes, https://docs.railway.com/deployments/healthchecks, https://docs.railway.com/networking/public-networking, https://docs.railway.com/volumes/backups.

## Windows CLI quick start (new cloud study)

Install Node.js if necessary, then open PowerShell inside this extracted folder. Review the Railway workspace and hosting costs before creating any resources. Run each command separately; stop on any error. The project and service commands create new resources; do not rerun them for an existing project. Use `railway status` to confirm the selected workspace/project/service before deploying.

```powershell
npm install -g @railway/cli
railway login
railway init --name nds-research-studio
railway add --service nds-validation96
railway status
railway volume add --mount-path /app/instance
railway up
railway domain
```

Confirm in the dashboard that the volume is mounted on the correct service, the deployment is healthy, and the generated domain uses HTTPS. If the CLI asks you to choose a service, choose `nds-validation96`. Obtain the credentials in a private folder on your own computer (not the source folder):

```powershell
railway volume files download /initial_credentials.json "$env:USERPROFILE\nds_initial_credentials.json"
```

If your CLI version does not support that command, use the authenticated Railway volume browser or SSH instead. Never post the file or its contents in a shared channel. Verify login, change passwords, remove the initial-credentials file after secure distribution, and enable backups.
