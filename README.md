# Binance-Perps-Volume-Indicator
 A real-time spike detection dashboard that connects to Binance perps 
# Confluence Scanner Bot — VPS Setup Guide

## What you need
- A VPS (Ubuntu 20.04+). Cheapest option: $4-6/month on Hetzner, DigitalOcean, or Contabo
- A Telegram account
- 15 minutes

---

## Step 1 — Create your Telegram bot

1. Open Telegram and search for **@BotFather**
2. Send: `/newbot`
3. Give it a name e.g. `My Confluence Scanner`
4. Give it a username e.g. `myconfluence_bot`
5. BotFather gives you a token like: `7123456789:AAFxxxxxxxxxxxxxxxxxxxxxx`
6. **Save that token**

7. Now get your Chat ID:
   - Search for **@userinfobot** on Telegram
   - Send it any message
   - It replies with your ID like: `Id: 123456789`
   - **Save that ID**

---

## Step 2 — Set up your VPS

SSH into your VPS:
```bash
ssh ubuntu@your-vps-ip
```

Update and install Python:
```bash
sudo apt update && sudo apt upgrade -y
sudo apt install python3 python3-pip python3-venv git -y
```

---

## Step 3 — Upload and configure the bot

Create the directory and upload files:
```bash
mkdir ~/scanner
cd ~/scanner
```

Upload `bot.py`, `requirements.txt`, `.env.example` to this folder.
(Use FileZilla, SCP, or just nano to paste the contents)

Copy and edit the config:
```bash
cp .env.example .env
nano .env
```

Fill in your TELEGRAM_TOKEN and TELEGRAM_CHAT_ID, then save (Ctrl+X, Y, Enter).

---

## Step 4 — Install dependencies

```bash
cd ~/scanner
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

---

## Step 5 — Test run

```bash
source .env
python bot.py
```

You should see:
- Logs showing pairs being fetched
- A Telegram message: "🤖 Confluence Scanner Bot started"
- Alerts firing for any coins scoring 70%+

Press Ctrl+C to stop the test.

---

## Step 6 — Run 24/7 with systemd

Copy the service file:
```bash
sudo cp scanner.service /etc/systemd/system/scanner.service
```

Edit the service file to match your username if not `ubuntu`:
```bash
sudo nano /etc/systemd/system/scanner.service
# Change "ubuntu" to your actual username in User= and WorkingDirectory= and EnvironmentFile=
```

Enable and start:
```bash
sudo systemctl daemon-reload
sudo systemctl enable scanner
sudo systemctl start scanner
```

Check it's running:
```bash
sudo systemctl status scanner
```

View live logs:
```bash
sudo journalctl -u scanner -f
```

---

## Step 7 — Customize thresholds (optional)

Edit your `.env` file to tune the bot:

| Variable | Default | What it does |
|---|---|---|
| MIN_SCORE | 70 | Only alert if confluence >= this % |
| SCAN_INTERVAL | 900 | Scan every N seconds (900 = 15 min) |
| TOP_N_PAIRS | 60 | How many top pairs per exchange |
| COOLDOWN_HOURS | 4 | Don't re-alert same coin for N hours |

After editing `.env`, restart the bot:
```bash
sudo systemctl restart scanner
```

---

## What an alert looks like on Telegram

```
🟢 SOLUSDT — BINANCE Perp
━━━━━━━━━━━━━━━━━━━━
🎯 Setup: LONG
📊 Confidence: 85%  ████████░░

📈 Indicators aligned:
  ✦ Vol spike 3.2σ
  ✦ EMA bullish cross
  ✦ RSI 38 (oversold zone)
  ✦ BB squeeze 74%
  ✦ CVD bullish divergence
  ✦ OI +11.3% rising

💰 Trade levels:
  Entry:  182.4500
  Stop:   178.2100
  TP1:    190.9500
  TP2:    207.9500
  R/R:    2.0:1

📉 Data snapshot:
  RSI(14):     38.0
  Vol Z-score: 3.20σ
  BB Squeeze:  74%
  OI Change:   +11.3%
```

---

## Troubleshooting

**Bot starts but no alerts:**
- Lower MIN_SCORE to 50 temporarily to test
- Check logs: `sudo journalctl -u scanner -f`

**Telegram message not arriving:**
- Verify your TELEGRAM_TOKEN and TELEGRAM_CHAT_ID in .env
- Make sure you started a conversation with your bot first

**Rate limit errors from Binance/MEXC:**
- Increase SCAN_INTERVAL to 1800 (30 min)
- Reduce TOP_N_PAIRS to 30

**MEXC pairs returning no data:**
- Some MEXC pairs may not have futures klines
- The bot skips them silently — this is expected

---

## Recommended VPS providers (cheapest)

| Provider | Price | Notes |
|---|---|---|
| Hetzner | ~$4/mo | Best value, EU servers |
| DigitalOcean | ~$6/mo | Easy setup |
| Contabo | ~$5/mo | High RAM for price |
| Vultr | ~$6/mo | Good global locations |

The bot uses very little CPU/RAM — the cheapest tier (1 vCPU, 1GB RAM) is enough.
