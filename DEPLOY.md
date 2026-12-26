# Running CircuitProof where other people can use it

Out of the box CircuitProof runs in **local mode**: it listens on `127.0.0.1:8000`, so only your own computer
can open it, and every tool (folder scanner, mistake log) is enabled. To let other people use it, switch to
**public mode**. Public mode is what makes sharing safe:

| Risk when exposed | What public mode does |
|---|---|
| Strangers burn your NVIDIA API credits | Generation needs the access code (`CP_ACCESS_TOKEN`, sent as `X-CP-Token`) |
| One user floods the server | Per-IP limits: 12 generations/h, 30 PCB layouts/h, 120 API calls/min; max 6 queued jobs, 1 per person |
| Huge uploads / request bodies | 8 MB upload cap, 512 KB JSON cap, uploads must really be `.kicad_sch` |
| Reading the server's disk | `/api/scan-directory` is off (admin token only) |
| Script injection into every visitor's page (stored XSS through the mistake log) | Shared mistake writes are off, everything the page shows is escaped, strict Content-Security-Policy |
| Users downloading or overwriting each other's files | Every run gets its own random file name; files are deleted after 24 h |
| Leaking keys, provider URLs, paths in errors | Error messages are scrubbed; `/docs` and provider URL hidden |

## Option 1: share from your laptop in 2 minutes (best for a demo)

Your laptop already has KiCad, so this is the quickest way to get a public link.

1. Create `.env` from `.env.example`, set your `CP_LLM_*` values and:
   ```
   CP_PUBLIC=1
   CP_ACCESS_TOKEN=<python -c "import secrets; print(secrets.token_urlsafe(24))">
   ```
2. `python run.py`
3. In a second terminal, open a tunnel (no router setup, HTTPS included):
   ```
   winget install --id Cloudflare.cloudflared
   cloudflared tunnel --url http://localhost:8000
   ```
4. Share the `https://….trycloudflare.com` link and the access code with your judges / team.
   The link dies when you close the terminal.

## Option 2: same Wi-Fi / college LAN

Set `CP_HOST=0.0.0.0` (or `CP_PUBLIC=1`), run `python run.py`, allow Python through Windows Firewall when asked,
and share `http://<your-ip>:8000` (find the IP with `ipconfig`).

## Option 3: a server that stays up (Docker)

The `Dockerfile` builds on the official `kicad/kicad:9.0` image, so the server has KiCad's symbols, footprints
and `kicad-cli` (ERC, DRC, Gerber export).

```
cp .env.example .env        # fill in CP_LLM_* and CP_ACCESS_TOKEN
docker compose up -d --build
```

Put it behind HTTPS (Caddy is the easiest: `caddy reverse-proxy --from your.domain --to localhost:8000`).
The image also runs on Render (free, see Option 5), Railway or Fly.io; they set `PORT`, which CircuitProof
uses automatically. (Hugging Face Docker Spaces now need a paid plan.) 2 GB RAM is comfortable; a PCB layout
itself peaks at about 50 MB.

## Option 4: Azure for Students (recommended for a public site)

A real `https://…azurecontainerapps.io` address that is always reachable, paid from the Azure for Students
credit ($100 a year, no credit card). The site runs on **Azure Container Apps**: it gets 1 vCPU and 2 GB RAM
while someone is using it and **scales to zero** (costs nothing) a few minutes after the last visitor. Azure gives
every subscription a free monthly allowance that covers about 50 busy hours of this size, so a student project
usually costs **$0–5 a month**.

The catch is the **cold start**: the first visitor after a quiet spell waits while Azure pulls the large KiCad
image and starts the server (roughly 1–3 minutes; later visits are instant). For a demo day, switch on warm
mode (step 9) and switch it off afterwards.

### What it costs (list prices in USD, East US; India regions are similar)

| Way to host it | Size | Per month | 12 months vs. the $100 credit |
|---|---|---|---|
| **Container Apps, scale to zero (this guide)** | 1 vCPU / 2 GiB | $0 for the first ~50 busy hours, then about $0.11 per busy hour (100 h ≈ $5.40) | **fits** |
| Container Apps, 1 copy always running ("warm") | 1 vCPU / 2 GiB | ≈ $22 idle, up to ≈ $73 if busy all month | only for a few days |
| App Service Linux B1 | 1 core / 1.75 GB | $13.14 | $158: over budget, and less than 2 GB RAM |
| App Service Linux B2 | 2 cores / 3.5 GB | $25.55 | over budget |
| Virtual machine B2s + Docker | 2 vCPU / 4 GiB | $30.37 + disk + IP | over budget |
| Free-tier VMs (B1s, B2ats v2, B2pts v2: 750 h/month) | 1 GiB | $0 (disk/IP may be billed) | too little RAM for KiCad + PCB routing |
| Image registry: GitHub Container Registry, public image | – | $0 | used by this guide |
| Image registry: Azure Container Registry Basic | 10 GB | ≈ $5 | not needed |

How the Container Apps numbers are worked out: a busy second costs $0.000024 per vCPU plus $0.000003 per GiB, so
1 vCPU + 2 GiB = $0.000030/s = $0.108/hour. The free monthly allowance is 180,000 vCPU-seconds and 360,000
GiB-seconds (= 50 hours at this size) and 2 million requests. An idle-but-running copy is billed at a lower
"idle" rate ($0.000003 per vCPU-second), which is where the ≈ $22/month for warm mode comes from.
Prices checked December 2026 and can change: [Container Apps billing](https://learn.microsoft.com/azure/container-apps/billing),
[Container Apps pricing](https://azure.microsoft.com/pricing/details/container-apps/),
[App Service Linux pricing](https://azure.microsoft.com/pricing/details/app-service/linux/),
[VM pricing](https://azure.microsoft.com/pricing/details/virtual-machines/),
[Azure for Students](https://azure.microsoft.com/free/students),
[GitHub Packages billing](https://docs.github.com/en/billing/concepts/product-billing/github-packages).

### Steps

You need: the code on GitHub, a Windows PC with PowerShell, and an Azure for Students subscription
(<https://azure.microsoft.com/free/students>).

1. **Install the Azure CLI** (once). In PowerShell:
   ```
   winget install -e --id Microsoft.AzureCLI
   ```
   Close and reopen PowerShell, then sign in with the account that has Azure for Students:
   ```
   az login
   ```

2. **Find the regions you are allowed to use.** Azure for Students only allows about five regions, and the list
   differs per student. Portal → search **Policy** → **Assignments** → open **Allowed resource deployment
   regions** → look at *Allowed locations*. Pick the one closest to your users (`centralindia` or `southindia`
   if listed). `setup.ps1` also prints this list.

3. **Build the image on GitHub.** Push the code to the `main` branch (or open the repository's **Actions** tab →
   **Deploy to Azure** → **Run workflow**). The first run builds and pushes
   `ghcr.io/<your-github-name>/circuitproof:latest`; its deploy job is skipped because Azure is not set up yet.
   The build takes 10–20 minutes the first time.

4. **Make the image public** so Azure can pull it without a password: GitHub → your profile → **Packages** →
   `circuitproof` → **Package settings** → **Change visibility** → Public. (It contains no secrets: keys are
   given to the app at run time.) If you want it private instead, pass `-RegistryUser <your-github-name>` to
   the script in the next step; it asks for a GitHub token with only the `read:packages` scope.

5. **Create the site.** In PowerShell, in the repository folder:
   ```
   Set-ExecutionPolicy -Scope Process Bypass
   .\deploy\azure\setup.ps1 -Image ghcr.io/<your-github-name>/circuitproof:latest -Location centralindia -GitHubRepo <your-github-name>/<repo>
   ```
   It asks for your NVIDIA API key (typed input is hidden), creates the resource group `rg-circuitproof`, the
   Container Apps environment and the app, and sets `CP_PUBLIC=1`, `CP_TRUST_PROXY=1`, `CP_LLM_*` and an access
   code (`CP_ACCESS_TOKEN`). Keys are stored as Container Apps **secrets**, never in a file. At the end it prints
   the site address and the access code **once**; save the code in a password manager.
   - **For a site everyone can use, add `-AccessMode Open`.** Then any visitor gets 3 free designs a day on your
     NVIDIA key (50 a day for everyone together), and after that adds their own free NVIDIA or Gemini key under
     **AI key** in the studio. Their key stays in their browser and is never stored on the server. Without
     `-AccessMode Open`, only people with the access code can generate (good for a private demo).
   - Other settings: add for example `-ExtraEnv @{ CP_FREE_GENERATIONS_PER_DAY = '30' }`. The full list of
     settings is in [`.env.example`](.env.example). Change one later with
     `az containerapp update -n circuitproof -g rg-circuitproof --set-env-vars NAME=value`.

6. **Let GitHub deploy new versions automatically.** The script printed five values. In GitHub: repository →
   **Settings** → **Secrets and variables** → **Actions**:
   - *Secrets* tab: `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`
   - *Variables* tab: `AZURE_RESOURCE_GROUP` = `rg-circuitproof`, `AZURE_CONTAINERAPP_NAME` = `circuitproof`
   - **Settings** → **Environments** → **New environment** → name it `production` (optionally limit it to the
     `main` branch).

   GitHub logs in to Azure with OIDC (a short-lived token for that one workflow run); no Azure password is stored
   in GitHub. The identity may only change the `rg-circuitproof` resource group. From now on every push to
   `main` builds a new image, rolls it out and checks `/api/health`. Pull requests and other branches never deploy.

7. **Set a budget alert** (do not skip this). Portal → **Cost Management** → **Budgets** → **Add**: scope = your
   subscription, *Reset period* Monthly, *Amount* **$8**, alerts at 50 %, 90 % and 100 % of *Actual*, plus 100 %
   of *Forecasted*, to your e-mail. $8 a month × 12 stays under the $100 credit. Your remaining credit is shown at
   <https://www.microsoftazuresponsorships.com/Balance> and in the portal under **Education**.

8. **Check it.** Open `https://<address>/api/health`: `access.public` must be `true`, `features.scan` `false`,
   `kicad_cli` `true` and `symbol_index.ready` `true`. Then open the studio and generate one design.

9. **Everyday commands** (in the repository folder, after `Set-ExecutionPolicy -Scope Process Bypass`):

   | What | Command |
   |---|---|
   | Status and address | `.\deploy\azure\manage.ps1 -Action status` |
   | Live app logs | `.\deploy\azure\manage.ps1 -Action logs` |
   | Why it does not start (image pull, probes) | `.\deploy\azure\manage.ps1 -Action syslogs` |
   | Restart | `.\deploy\azure\manage.ps1 -Action restart` |
   | Demo day: no cold starts (≈ $0.80/day) | `.\deploy\azure\manage.ps1 -Action warm` |
   | Back to scale-to-zero (cheapest) | `.\deploy\azure\manage.ps1 -Action cold` |
   | New access code (old one stops working) | `.\deploy\azure\manage.ps1 -Action rotate-code` |

### Your own domain (optional)

The free `…azurecontainerapps.io` address already has HTTPS. To use e.g. `circuitproof.example.com`, with a free
certificate that Azure renews for you:

1. Get the values for DNS:
   `az containerapp show -n circuitproof -g rg-circuitproof --query "{fqdn:properties.configuration.ingress.fqdn, verificationId:properties.customDomainVerificationId}"`
2. At your domain registrar add a **CNAME** record `circuitproof` → the `fqdn`, and a **TXT** record
   `asuid.circuitproof` → the `verificationId`.
3. ```
   az containerapp hostname add  -n circuitproof -g rg-circuitproof --hostname circuitproof.example.com
   az containerapp hostname bind -n circuitproof -g rg-circuitproof --hostname circuitproof.example.com --environment cae-circuitproof --validation-method CNAME
   ```
   Or in the portal: Container App → **Custom domains** → **Add custom domain** → *Managed certificate*.

The studio is served by the same server as the API, so no `CP_CORS_ORIGINS` change is needed.

### Good to know

- **One copy only.** `max-replicas` is 1 on purpose: generation jobs, rate limits and free-try counters live in
  the server's memory. Do not raise it.
- **Restarts forget in-memory state.** Every cold start is a fresh server: free-try counters start again for the
  day, and files offered for download (deleted after 24 h anyway) are gone once the app has scaled to zero. Keep
  `CP_FREE_GENERATIONS_PER_DAY` at a level you can afford to see used more than once a day.
- **No disk to manage.** The KiCad symbol index is built into the image, so it is not rebuilt at start, and the
  knowledge store is re-seeded at start. No Azure Files share is needed. (If you add one later, mount it for
  `CP_OUTPUT_DIR` only; do not put the SQLite database `CP_DB` on a network share.)
- **Health checks.** Azure checks that port 8000 answers (it allows up to 4 minutes for the first start).
  For a deeper check: portal → Container App → **Containers** → **Edit and deploy** → container → **Health
  probes** → *Liveness*: HTTP GET `/api/health`, port 8000, period 30 s, failure threshold 3.
- **Long requests.** Azure closes a single HTTP request after about 4 minutes. Generation runs as a background
  job that the studio polls, so this only matters for very large synchronous PCB layouts.
- **Logs are not stored** (`--logs-destination none`, which avoids Log Analytics charges). `-Action logs` shows
  them live. If you need history, connect a Log Analytics workspace (billed per GB ingested).

### Shut it down

| Goal | Do this | Cost afterwards |
|---|---|---|
| Nobody using it, keep it online | nothing: it scales to zero by itself | $0 compute |
| Take the site offline for a while | `.\deploy\azure\manage.ps1 -Action pause` (back with `-Action resume`) | $0 |
| Forgot warm mode on | `.\deploy\azure\manage.ps1 -Action cold` | back to $0 when idle |
| Remove everything for good | `.\deploy\azure\manage.ps1 -Action delete` (or portal → Resource groups → `rg-circuitproof` → Delete) | $0 |
| Stop GitHub from deploying | delete the `AZURE_CONTAINERAPP_NAME` variable, or disable the workflow in the Actions tab | – |

When the credit runs out, Azure for Students disables the subscription (it does not charge you) unless you choose
to upgrade to pay-as-you-go.

## Option 5: Render (free, no credit card)

Use this when Azure for Students is not available to you. `render.yaml` in the repo describes the whole service.

**What you get:** a link like `https://circuitproof.onrender.com`, HTTPS included, redeployed on every push to
GitHub. **Limits of the free plan:** 512 MB RAM and 0.1 CPU; the site sleeps after 15 minutes without visitors
and takes about a minute to wake on the next visit; files are wiped on every restart (fine: exports are temporary
anyway). PCB routing is several times slower than on your laptop, so big boards may finish with a few links left to
route by hand.

1. Push the project to GitHub (the repo can be private). `.env` is git-ignored: keys never go to GitHub.
2. Sign up at **render.com** with your GitHub account (no card).
3. Dashboard -> **New** -> **Blueprint** -> pick the repo. Render reads `render.yaml`.
4. When it asks for `CP_LLM_API_KEY`, paste your NVIDIA key **there** (it is stored as a secret in Render).
5. Click **Apply**. The first build takes 10-20 minutes (the KiCad image is large). Watch the **Logs** tab.
6. Open the link and check `https://<your-service>.onrender.com/api/health`.

To change a setting later: the service -> **Environment** -> edit -> **Save, rebuild and deploy**.
If the logs show "Out of memory" / the service restarts by itself, the free 512 MB is too small: tell the
maintainer, or use Option 1 (laptop + Cloudflare tunnel) for demos.

## Checklist before sharing a link

- [ ] `CP_PUBLIC=1` and a long `CP_ACCESS_TOKEN` (the startup banner warns when it is missing)
- [ ] `.env` is not committed (it is in `.gitignore`); rotate the NVIDIA key if it ever was
- [ ] Open `/api/health`: `access.public` is `true`, `features.scan` is `false`
- [ ] HTTPS in front (tunnel or reverse proxy), `CP_TRUST_PROXY=1` behind a proxy so limits apply per real user
