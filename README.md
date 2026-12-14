# TDS Project 2: 24/7 Autonomous Telegram AI Agent

A beginner-friendly, **bring-your-own-LLM** autonomous Telegram userbot built for **IIT Madras BS in Data Science — Tools in Data Science (TDS) Project 2**.

Once deployed to a free **Microsoft Azure for Students** Ubuntu VM, it runs 24/7 while your laptop is shut down. Whenever `@tdsiitmbot` drops a timed task at 3 AM (or posts in your P2 group), the agent downloads attachments, runs Python, Git, or shell code to solve and verify the answer, replies from your Telegram account in the exact required format, checks bot feedback to retry if needed, and can even push files to GitHub.

---

## How It Works

Standard Telegram bots created with BotFather **cannot** message `@tdsiitmbot` or reply from your student account. Instead, this project uses **Telethon (MTProto)** as a personal userbot connected persistently to Telegram's servers (event-driven, zero polling).

```mermaid
flowchart LR
    TG["Telegram Account<br/>@tdsiitmbot · P2 Group · Saved Messages"] <-->|MTProto Push 24/7| VM["Azure Ubuntu VM ($0 Student Credit)<br/>Telethon Listener + Solver<br/>Isolated Workspaces · Python · Git · Shell · Vision"]
    VM -->|Any OpenAI-Compatible API| LLM["Your Choice of LLM<br/>Google AI Studio ($0) · OpenRouter<br/>AI Pipe · OpenAI · Custom Endpoint"]
    VM -.->|Optional gh CLI| GH["Your GitHub Account<br/>Repos · Gists · GitHub Pages"]
```

### Key Features
- **Bring Your Own LLM (Any OpenAI-Compatible Provider):** Works with **Google AI Studio** (free tier or paid), **OpenRouter**, **IITM AI Pipe**, **OpenAI**, or any OpenAI-compatible endpoint—just set `LLM_BASE_URL`, `LLM_API_KEY`, and `LLM_MODEL` in `.env`, plus an optional `FALLBACK_LLM_*` backup from the same or a different provider.
- **Resilient multi-tier failover & circuit breaker:** Automatically fails over on `503` / `429` / timeout errors with a 3-minute cooldown so a temporary provider hiccup never stalls an overnight task.
- **Real-time event listener:** Zero LLM calls while idle; wakes immediately when `@tdsiitmbot` or your P2 group sends a message (with a 3-second debounce to bundle multi-part bursts).
- **Full tool suite:** Sandboxed `run_python`, `run_shell`, `fetch_url`, file I/O, `inspect_image` (vision/OCR), `telegram_read_history`, `telegram_send_message` (text & file uploads), and `telegram_click_button`.
- **Self-checking & retry loop:** Verifies answers with Python before sending, checks `@tdsiitmbot` replies, and retries automatically on errors.
- **P2 Group coordination:** Immediately handles `@tdsiitmbot` posts in your group and uses lightweight LLM triage for teammate mentions/replies so it helps without spamming casual chat.
- **Phone remote controls:** Control and monitor your agent from Telegram **Saved Messages** (`/status`, `/test`, `/history`, `/pause`, `/resume`, `/group on|off`, `/notify_on`).

---

## Privacy, Security & Responsible Use

Read this section carefully before setting up or sharing your instance:

- **Your account and server are 100% isolated:** This repository is a **clean code template only**. It contains **no** API keys, Telegram sessions, server IPs, or personal data. Every student creates their own Telegram session, their own LLM API key, and their own Azure VM—nobody else can access your VM, read your Telegram chats, or use your API quota.
- **NEVER commit or share your secrets:** Never upload, screenshot, or share your `.env` file, `TG_STRING_SESSION`, `TG_API_HASH`, Telegram login codes, LLM API keys, or Azure VM password with anyone—even classmates helping you debug. Anyone holding your `TG_STRING_SESSION` has full access to your Telegram account.
- **Built-in secret protection:** `.gitignore` automatically blocks `.env`, `.env.*`, `*.session*`, `data/`, and `workspaces/` from Git. At runtime, every task runs inside its own isolated subfolder (`workspaces/bot_<id>/`), shell/file tools block reading `.env` or `*.session`, subprocesses strip all Telegram and LLM keys from `os.environ`, and outgoing messages are automatically scrubbed for secrets.
- **Never run two copies simultaneously:** Stop the local copy on your laptop (`Ctrl + C`) before starting the cloud VM copy. Running two Telethon sessions at once causes duplicate replies and session conflicts.
- **Clean up after Project 2 ends:** Once grading is over, stop/delete your Azure VM, run `gh auth logout` (if you enabled GitHub CLI), revoke unused API keys, and terminate the Telethon session under **Telegram → Settings → Devices**.
- **Academic responsibility:** Use this starter template strictly within IIT Madras TDS Project 2 guidelines. Each student should run and maintain their own personal instance and remain responsible for everything their agent submits.

---

## Prerequisites Checklist

| Account / Tool | Where to Get It | Why You Need It |
|---|---|---|
| **Python 3.10+** | [python.org/downloads](https://www.python.org/downloads/) | Needed on your laptop for the 10-minute initial session setup and local test. |
| **Telegram API Keys** | [my.telegram.org/apps](https://my.telegram.org/apps) | Provides your personal `TG_API_ID` and `TG_API_HASH`. |
| **LLM API Key (Your Choice)** | [aistudio.google.com](https://aistudio.google.com), [openrouter.ai](https://openrouter.ai), [aipipe.org](https://aipipe.org), or [platform.openai.com](https://platform.openai.com) | Powers the agent's reasoning and tool calls. Pick any provider/model you prefer. |
| **Azure for Students** | [azure.microsoft.com/en-in/free/students](https://azure.microsoft.com/en-in/free/students) | $100 free cloud credit for 12 months using your IITM student email (no credit card required). |

---

## Step 1: Clone / Download & Install Locally

Start on your laptop for the one-time Telegram login and quick local test.

1. Click **Code → Download ZIP** (or run `git clone <this-repo-url>`), then open a terminal inside the project folder:
   - **Windows:** Open the folder in File Explorer, click the address bar, type `powershell`, and press **Enter**.
   - **macOS / Linux:** Right-click the folder and choose **New Terminal at Folder**.
2. Create a virtual environment, install dependencies, and create your private `.env` file:

**Windows (PowerShell):**
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```
> If PowerShell blocks `Activate.ps1` with an execution policy error, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, then run `.venv\Scripts\Activate.ps1` again.

**macOS / Linux:**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

---

## Step 2: Configure Your `.env` File (Choose Your Own LLM)

Open `.env` in Notepad or VS Code. Keep `TG_STRING_SESSION=` and `P2_GROUP_ID=` blank for now—Step 3 fills them in.

1. Visit [my.telegram.org/apps](https://my.telegram.org/apps), log in with your phone number, create an app (any title and short name, platform **Other**), and paste **App api_id** and **App api_hash** into `TG_API_ID` and `TG_API_HASH`.
2. **Pick whichever LLM provider and model you want** and paste **one** of the presets below into `.env` (you can also mix a primary provider with a `FALLBACK_LLM_*` backup from another provider):

### Option A: Google AI Studio Free Tier ($0)
```env
LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
LLM_API_KEY=paste_your_google_ai_studio_api_key_here
LLM_MODEL=gemini-4-hydrogen
VISION_MODEL=gemini-4-hydrogen
TRIAGE_MODEL=gemini-3.5-flash-lite
LLM_REASONING_EFFORT=medium

FALLBACK_LLM_BASE_URL=
FALLBACK_LLM_API_KEY=
FALLBACK_LLM_MODEL=gemini-3.6-flash
```
> Note: `gemini-4-neon` requires a billing-linked project on Google AI Studio (`429` on free keys). `gemini-4-hydrogen`, `gemini-3.6-flash`, `gemini-3-flash-preview`, and `gemini-3.5-flash-lite` all work on the free tier.

### Option B: OpenRouter (Any Model — Claude, GPT, Gemini, DeepSeek, etc.)
```env
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_API_KEY=paste_your_openrouter_api_key_here
LLM_MODEL=google/gemini-4-hydrogen
VISION_MODEL=google/gemini-4-hydrogen
TRIAGE_MODEL=google/gemini-3.5-flash-lite
```

### Option C: IITM AI Pipe (Requires Active AI Pipe / OpenRouter Credits)
```env
LLM_BASE_URL=https://aipipe.org/openrouter/v1
LLM_API_KEY=paste_your_aipipe_token_here
LLM_MODEL=google/gemini-4-hydrogen
VISION_MODEL=google/gemini-4-hydrogen
TRIAGE_MODEL=google/gemini-3.5-flash-lite
```

### Option D: OpenAI or Any Custom OpenAI-Compatible Endpoint
```env
LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=paste_your_openai_api_key_here
LLM_MODEL=gpt-4.1
VISION_MODEL=gpt-4.1
TRIAGE_MODEL=gpt-4.1-mini
```

> **Important:** Make sure there are **no duplicate keys** (like an extra blank `FALLBACK_LLM_BASE_URL=` at the bottom of `.env`), as later lines overwrite earlier ones.

---

## Step 3: Link Telegram, Find Your P2 Group ID & Test Locally

1. **Generate your Telegram session string (once):**
   ```bash
   python scripts/generate_session.py
   ```
   Enter your phone number with country code (e.g. `+919876543210`), the login code Telegram sends you, and your 2FA password if enabled. Paste the printed `TG_STRING_SESSION=...` line into `.env` and save.

2. **Activate the course bot:** Open `@tdsiitmbot` in Telegram, tap **Start**, and send `/notifications on`.

3. **Find your P2 group ID:**
   ```bash
   python scripts/list_chats.py
   ```
   Copy the negative number next to your TDS P2 group (e.g. `-1001234567890`) into `P2_GROUP_ID=` in `.env`. Leave it blank if you are not in a group yet.

4. **Run the offline dry test & unit tests (does not message Telegram):**
   ```bash
   python scripts/dry_run_test.py
   python -m unittest discover -s tests
   ```
   Confirm `dry_run_test.py` prints `>>> [OUTGOING -> bot] 700` and `Correct! Answer accepted.`

5. **Run a quick live test locally:**
   ```bash
   python -m src.main
   ```
   Wait until you see `Connected to Telegram...` and receive **"TDS P2 Agent online."** in your Telegram **Saved Messages**. Send `/test` in **Saved Messages** (or `/test_agent` directly to `@tdsiitmbot`) to verify it solves and replies.

6. **Stop the laptop copy:** Press **`Ctrl + C`** in your terminal before moving to Azure.

---

## Step 4: Deploy 24/7 for Free on Microsoft Azure for Students

### 4A. Activate Azure for Students ($100 Free Credit, No Card)
1. Go to [azure.microsoft.com/en-in/free/students](https://azure.microsoft.com/en-in/free/students), click **Start free**, and sign in with a personal Microsoft account.
2. Verify student status using your IITM email (`@ds.study.iitm.ac.in`) and open the verification email.

> **Fix for `"The client does not have access rights to the content."`**
> If clicking the verification link gives a 403 error, open a fresh **Incognito / InPrivate** window, sign in with **only** your personal Microsoft account, request a new verification email, right-click the new link in Gmail → **Copy link address**, and paste it into a tab inside that same Incognito window.

### 4B. Create the Ubuntu VM
In [portal.azure.com](https://portal.azure.com), search **Virtual machines → Create → Azure virtual machine** and pick these exact settings:

| Azure Field | What to Select | Why It Matters |
|---|---|---|
| **Subscription** | Azure for Students | Uses your $100 free credit (no card). |
| **Resource group / VM name** | `tds-p2-rg` / `tds-p2-vm` | Easy to identify later. |
| **Region** | Central India (or Southeast Asia) | Switch region if B-series sizes are out of stock. |
| **Availability options** | No infrastructure redundancy required | Avoids zone capacity shortages. |
| **Security type** | **Standard** | Unlocks low-cost B-series sizes hidden by Trusted Launch. |
| **Image & Architecture** | Ubuntu Server 24.04 LTS · **x64** | Matches x64 VM sizes and Python wheels. |
| **Azure Spot discount** | **Leave UNCHECKED** | Spot VMs can be shut down unexpectedly overnight. |
| **Size** | `Standard_B2ats_v2` (~$4.49/mo) | Lasts over a year on $100 credit (or pick `B1ms`/`B1s`). |
| **Authentication** | **Password** (`azureuser`) | Easiest on Windows PowerShell; keep SSH port `22` open. |

Click **Review + create → Create**. Once deployment finishes (~1 minute), click **Go to resource** and copy your VM's **Public IP address** (`YOUR_VM_IP`).

### 4C. Upload Your Files from Your Laptop
From PowerShell (or Mac/Linux terminal) inside your project folder, run these two commands one at a time (replacing `YOUR_VM_IP`):

```bash
ssh azureuser@YOUR_VM_IP "mkdir -p ~/tds_p2_agent"
scp -r ./src ./scripts ./deploy ./Dockerfile ./docker-compose.yml ./requirements.txt ./.env azureuser@YOUR_VM_IP:~/tds_p2_agent/
```

> On the first connection, type `yes` when asked about host authenticity, then type your `azureuser` password (nothing appears on screen while typing passwords in SSH). `mkdir -p` prints nothing when it succeeds—wait for your local prompt to return before running `scp`.

### 4D. Install Tools & Start the 24/7 Background Service
Log in to your VM with `ssh azureuser@YOUR_VM_IP`, then paste Part 1:

```bash
# 1. Add 2 GB swap memory so 1 GiB RAM VMs never run out of memory
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

# 2. Install Python, Git, FFmpeg, PDF/ZIP tools, and set Git identity
sudo apt-get update && sudo apt-get install -y python3-venv python3-pip git ffmpeg jq sqlite3 unzip zip poppler-utils
git config --global user.name "TDS Student"
git config --global user.email "student@ds.study.iitm.ac.in"
git config --global init.defaultBranch main
```

Then paste Part 2:

```bash
# 3. Create Linux virtualenv & install Python packages
cd ~/tds_p2_agent
chmod -R u+rwX ~/tds_p2_agent/src
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

# 4. Register 24/7 auto-restarting systemd service and watch logs
sed "s|ubuntu|$USER|g" deploy/tds-p2-agent.service | sudo tee /etc/systemd/system/tds-p2-agent.service > /dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now tds-p2-agent
sudo journalctl -u tds-p2-agent -f
```

Once logs show `Connected to Telegram...` and **"TDS P2 Agent online."** arrives in your Telegram **Saved Messages**, press **`Ctrl + C`** (this only closes the log view—the agent keeps running 24/7!) and type `exit`. You can now close PowerShell, sign out of Azure portal, and shut down your laptop.

---

## Step 5 (Optional): Enable Automatic GitHub Deployment

If a TDS task asks your agent to create a GitHub repo, push files, create a Gist, or enable GitHub Pages overnight, authenticate the **GitHub CLI (`gh`)** once on your VM:

```bash
ssh azureuser@YOUR_VM_IP
sudo apt-get update && sudo apt-get install -y gh
gh auth login
```

Choose **GitHub.com → HTTPS → Yes (authenticate Git) → Login with a web browser**, enter the 8-character code at `github.com/login/device`, then link Git:

```bash
git config --global user.name "Your GitHub Name"
git config --global user.email "your_github_email@example.com"
gh auth setup-git
gh auth status
exit
```

---

## Phone Controls (Telegram Saved Messages)

Send any of these commands in your own Telegram **Saved Messages**:

| Command | What It Does |
|---|---|
| `/status` | Shows uptime, active/paused state, primary model, and P2 group config (uses 0 LLM calls). |
| `/test` | Sends `/test_agent` to `@tdsiitmbot` to verify live operation. |
| `/notify_on` | Sends `/notifications on` to `@tdsiitmbot`. |
| `/history` | Lists the last 5 handled tasks, statuses, and retry counts. |
| `/pause` / `/resume` | Temporarily pauses or resumes autonomous solving. |
| `/group on` / `/group off` | Enables or disables automatic P2 group participation. |

---

## Quick Troubleshooting

| Issue | Fix |
|---|---|
| `429` or `503` on your LLM | If using Google AI Studio free tier, the agent automatically cools down the affected model for 3 minutes and fails over (`gemini-3.6-flash` → `gemini-3-flash-preview` → `gemini-3.5-flash-lite`). Or switch `LLM_BASE_URL` / `LLM_MODEL` to another provider. |
| `402 Insufficient credits` | Your OpenRouter or AI Pipe credit balance is empty—top up or switch `LLM_BASE_URL` to Google AI Studio free tier. |
| `404 NotFoundError` | Check `.env` for typos or duplicate blank `FALLBACK_LLM_*` lines overwriting earlier values. |
| `Permission denied` on `src/__pycache__` | Run `chmod -R u+rwX ~/tds_p2_agent/src && rm -rf ~/tds_p2_agent/src/__pycache__` on the VM. |
| `Standard_B1ms` not visible in Azure | Set **Security type** to **Standard**, Availability to **No infrastructure redundancy required**, and select `Standard_B2ats_v2` (or change Region). |
| Check VM logs or restart later | Run `ssh azureuser@YOUR_VM_IP "sudo journalctl -u tds-p2-agent -n 50 --no-pager"` or `sudo systemctl restart tds-p2-agent`. |
