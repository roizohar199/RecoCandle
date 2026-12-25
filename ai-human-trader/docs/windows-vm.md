# Windows VM deployment

## Native paper workstation

Install Python 3.12, Node.js 22.12+ or Node 24, PowerShell 7 and, for the market data bridge, NinjaTrader 8. Keep this checkout distinct from other NinjaTrader integrations or bot projects. Run `scripts/install.ps1` as the Windows account that will operate the workstation. Keep the working directory and `var` on a local persistent disk.

Use `scripts/start.ps1 -Recover` to run the lightweight workstation. For the database-backed paper workstation described below, install with `scripts/install.ps1 -Full` and start with `scripts/start.ps1 -Full -Recover`. Set any Task Scheduler task to prevent concurrent instances and use the operator account that owns the credential files. Check `/api/health` on port 8765 after startup.

Keep the workstation on loopback. On a remote VM, access it through the VM’s desktop session. The native bridge also stays on loopback. Back up `var` while the local workstation is stopped or use a SQLite-aware online backup. Protect `.env`, `var/bridge-secret.txt`, SQLite/PostgreSQL backups, and recorded images with the Windows account’s filesystem permissions.

## Docker Compose infrastructure

Compose deploys the full profile. With Docker Desktop or another supported Docker Engine and Compose available, run `scripts/install.ps1 -Full` so `.env` has credentials and then run `docker compose up --build -d` from the repository. Stop the native workstation first because the same loopback port is used. Docker handles restarts and starts the API after PostgreSQL and Redis have passed healthchecks. NinjaTrader remains native on Windows and can reach the published loopback API.

The PostgreSQL password supplied by the installer uses hexadecimal characters. Back up the database and evidence volume together. Redis caches the current view with a five-second expiry. PostgreSQL or SQLite holds durable execution and audit records. This project runs one trading runtime replica and one Uvicorn worker per configured account/storage pair.

Use `docker compose ps` and `docker compose logs trader` for deployment diagnostics. Database migrations run at startup. Serve through the same origin as the browser’s session configuration. OpenAI API and data entitlements are configured independently of Docker.

## Upgrade and recovery

Take a verified database and evidence backup, stop the running instance, install the updated build, run its checks and restart. New entries always start disabled on restart. The paper account recovers saved fills and cancels the unfilled remainder. The missing in-memory market series must rebuild from incoming data. After an interrupted replay with an open simulated position, the last committed replay quote is available for an explicit paper flatten. Start a fresh replay for a repeatable run.
