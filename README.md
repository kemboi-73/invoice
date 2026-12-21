# billing

A small, mobile-first invoicing app for one owner. Invoices are numbered INV-0001, receipts RCT-0001. Clients pay from a private link by M-Pesa (PayHero) or PayPal. The page updates to PAID by itself, and the client can download a receipt.

- Django 5.2, SQLite, Bootstrap 5, WeasyPrint (A4 PDFs), Gunicorn, Nginx
- Production URL: https://billing.kemboi.dev

## What it does

| Area | Behaviour |
|---|---|
| Owner login | Django auth. Every owner page requires login. |
| Dashboard | Paid, unpaid and overdue totals. Recent invoices. |
| Invoices | Search, status filter, create, edit, view, PDF. Auto numbering. Line items, tax %, fixed discount. Totals are calculated on the server. |
| Status | `draft` (not shared), `unpaid`, `paid`, `overdue` (automatic after the due date). |
| Locking | Paid invoices cannot be edited, enforced in the model and the views. |
| Sharing | Copy payment link, WhatsApp (`wa.me`), email (`mailto:`). |
| Clients, receipts | Lists with search. Receipt PDFs. |
| Settings | Business name, email, phone, KRA PIN, logo, signature, KES-per-USD rate. |
| Public page | `/i/<token>/`. 32-character random token. No login. Drafts return 404. |
| M-Pesa | PayHero STK Push. Confirmed only by `GET /api/v2/transaction-status` returning `SUCCESS`. Callback is a signal only. |
| PayPal | Orders API v2. Shows the USD amount and the rate before the click. Captured and verified on the server. Webhook signature is verified with PayPal. |
| Receipts | Created once, after a verified payment. Emailed if the client has an address. |

## Local development

Requires Python 3.12 or newer.

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                 # then set SECRET_KEY, or use DEBUG=True locally
python manage.py migrate
python manage.py createsuperuser     # this is the owner login
python manage.py runserver
```

For local work set `DEBUG=True` in `.env`. Leave it `False` on the server.

Run the tests:

```bash
DEBUG=True python manage.py test
```

On Windows, WeasyPrint needs Pango/GTK, which are not installed by pip. The PDF test is then skipped, and the other 47 tests still run. PDFs are verified on Ubuntu (see below).

## Configuration (.env)

Copy `.env.example` to `.env` and fill it in. Never commit `.env`.

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Required when `DEBUG=False`. |
| `DEBUG` | Keep `False` in production. |
| `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, `SITE_URL` | `https://billing.kemboi.dev` in production. `SITE_URL` builds the links you send to clients. |
| `SQLITE_PATH`, `MEDIA_ROOT`, `STATIC_ROOT` | Storage locations. |
| `EMAIL_*`, `DEFAULT_FROM_EMAIL` | SMTP for receipt emails. Without `EMAIL_HOST` emails are printed to the console. |
| `PAYHERO_BASIC_AUTH` | Basic auth token from PayHero, *API Keys*. The `Basic ` prefix is optional. |
| `PAYHERO_CHANNEL_ID` | From PayHero, *Payment Channels*. |
| `PAYHERO_CALLBACK_SECRET` | Random hex. Appended to `callback_url` and checked on every callback. Generate with `python -c "import secrets;print(secrets.token_hex(24))"`. |
| `PAYPAL_MODE` | `sandbox` or `live`. |
| `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET` | From the PayPal developer dashboard. Use the sandbox pair while testing. |
| `PAYPAL_WEBHOOK_ID` | Created when you add the webhook URL `SITE_URL/payments/paypal/webhook/` in the PayPal dashboard. Subscribe to `PAYMENT.CAPTURE.COMPLETED`. |

Set the USD rate in **Settings → KES per 1 USD**. PayPal is hidden until it is set.

## How payments are confirmed

**M-Pesa**
1. The client enters their number. The server computes the amount (the KES total, rounded up to whole shillings) and creates an attempt with a unique `external_reference`.
2. The server calls `POST /api/v2/payments` with `amount`, `phone_number`, `channel_id`, `provider="m-pesa"`, `external_reference` and `callback_url`.
3. The page polls its status endpoint. The PayHero callback, if it arrives, calls the same check.
4. Each check calls `GET /api/v2/transaction-status?reference=...`. Only `status == "SUCCESS"` counts, and only if the reported `amount` covers the amount due. Anything else is recorded as pending or failed.
5. Retry: a failed or timed-out attempt can be retried with a new reference. While an attempt is pending for 10 minutes, a second prompt is refused.

**PayPal**
1. The page shows the USD amount and the rate. The server recomputes the amount on click.
2. The server creates an order with `custom_id` set to the attempt reference, then redirects the client to PayPal.
3. On return, the server fetches the order, captures it if it is only approved, and requires `COMPLETED`. The captured amount and currency must equal the order. The webhook runs the same check.

**Receipts.** A receipt is created in the same database transaction that marks the invoice PAID, under row locks. Duplicate callbacks and webhooks do nothing after the first success.

**Items for owner review.** If a verified payment arrives after the invoice was already paid, or the invoice total changed during payment, the attempt is marked failed with a note, and nothing is credited. These show in the invoice's *Payment attempts* list.

## Testing payments safely

**PayPal (sandbox).** Set `PAYPAL_MODE=sandbox` and the sandbox client ID and secret. Create a sandbox buyer account in the PayPal developer dashboard and pay with it. Add the webhook URL on your deployed site, or test webhooks with the dashboard's webhook simulator.

**M-Pesa (PayHero).** PayHero's documentation I could reach does not describe a sandbox. So test with a real, small amount:
1. Create an invoice for KES 1 (or 10) to your own number. Check the Dashboard and Receipts afterwards.
2. Pay, then confirm the invoice turns to PAID within about 10 seconds, and that exactly one receipt is created.
3. Cancel one prompt and check that the invoice stays unpaid and you can retry.
4. Check the PayHero dashboard for the reference and compare it with the attempt.

PayHero blocks a number after many failed or cancelled prompts (its docs mention more than 10 in a row, lasting 24 hours). Don't repeat failed tests in a loop.

Before going live, confirm the field names in the real responses. The code expects `status` and `amount` from `transaction-status`, and `reference`, `status` and `external_reference` in the callback. If PayHero names them differently, the attempt stays pending rather than being wrongly confirmed. Adjust `payments/services.py` to match.

## Brand logos

The payment buttons show the official M-Pesa and PayPal logos when their files are in `static/img/`. Otherwise they show a labelled placeholder. The files used are:
- `static/img/mpesa-trimmed.png` (preferred), `static/img/mpesa.png` or `static/img/mpesa.svg`
- `static/img/paypal.png` or `static/img/paypal.svg`

`mpesa-trimmed.png` is the M-PESA file with its white margin cropped off, so the wordmark is readable at button size. To regenerate it from a new `mpesa.png`, crop the margin in an image editor, or delete `mpesa-trimmed.png` so the uncropped file is used.

Before going live, check each brand's rules yourself. I haven't confirmed the minimum size, clear space, or whether either logo may appear on invoices:
- PayPal: https://paypal.com/uk/webapps/mpp/logo-center (and PayPal's current merchant toolkit)
- M-Pesa: Safaricom's brand toolkit, https://www.safaricom.co.ke/about/brand-toolkit (the M-PESA mark belongs to Safaricom; confirm you may use it on invoices)

After adding files on the VPS, run `collectstatic` and restart the app.

---

## Deploying on Ubuntu (22.04 or 24.04)

Assumes a fresh VPS with DNS for `billing.kemboi.dev` pointing at it, and an account with sudo.

### 1. System packages

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip git nginx certbot python3-certbot-nginx \
    sqlite3 libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b libffi-dev fonts-dejavu-core
sudo timedatectl set-timezone Africa/Nairobi
```

`libpango` is what WeasyPrint needs for PDFs.

### 2. App user and code

```bash
sudo adduser --disabled-password --gecos "" billing
sudo -iu billing
mkdir -p ~/logs ~/backups
git clone <your-repo-url> ~/app          # or copy the project folder here
cd ~/app
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
mkdir -p data media staticfiles
```

### 3. Configuration

```bash
cp .env.example .env
nano .env                  # set SECRET_KEY, DEBUG=False, PayHero, PayPal and EMAIL values
chmod 600 .env
```

Generate `SECRET_KEY`:

```bash
.venv/bin/python -c "import secrets;print(secrets.token_urlsafe(64))"
```

### 4. Database, owner account and static files

```bash
.venv/bin/python manage.py migrate
.venv/bin/python manage.py createsuperuser     # the owner login; use a long password
.venv/bin/python manage.py collectstatic --noinput
.venv/bin/python manage.py check --deploy
exit                                           # back to your admin user
```

### 5. Gunicorn as a systemd service

```bash
sudo cp /home/billing/app/deploy/billing.service /etc/systemd/system/billing.service
sudo systemctl daemon-reload
sudo systemctl enable --now billing
sudo systemctl status billing --no-pager
```

The service runs migrations, then Gunicorn on `/run/billing/gunicorn.sock`. Logs: `journalctl -u billing -f`.

### 6. Nginx

```bash
sudo cp /home/billing/app/deploy/nginx-billing.conf /etc/nginx/sites-available/billing
sudo ln -s /etc/nginx/sites-available/billing /etc/nginx/sites-enabled/billing
sudo nginx -t
sudo systemctl reload nginx
```

Nginx needs to reach the socket. The unit creates it with group `www-data` and mode `0660`. If the socket is missing, check `ls -l /run/billing/`.

### 7. HTTPS

The Nginx file expects the certificate from certbot. Issue it first, then reload:

```bash
sudo certbot --nginx -d billing.kemboi.dev --redirect
```

If certbot rewrites the 443 block, re-check that `proxy_pass` and the `/static/`, `/media/` locations are still there. Certbot renews automatically through a systemd timer. Check with `sudo certbot renew --dry-run`.

Visit https://billing.kemboi.dev/login/. Django sends HSTS and secure cookies when `DEBUG=False`.

### 8. Scheduled jobs and backups

```bash
chmod +x /home/billing/app/deploy/backup.sh
sudo cp /home/billing/app/deploy/cron.billing /etc/cron.d/billing
sudo chmod 644 /etc/cron.d/billing
```

- `sync_overdue` runs at 00:10 and marks unpaid invoices past their due date as overdue.
- `backup.sh` runs at 02:30. It writes a consistent SQLite snapshot (`sqlite3 .backup`), a tarball of `media/` (logo and signature), and keeps 30 days. Backups are stored in `/home/billing/backups` with mode 600.

Test the backup once by hand:

```bash
sudo -iu billing /home/billing/app/deploy/backup.sh
ls -l /home/billing/backups
```

**Off-site copy (recommended).** Backups on the same VPS do not protect against losing the VPS. Install `rclone` for a cloud bucket (Backblaze B2, S3, Google Drive), run `rclone config`, then uncomment the `rclone copy` line in `deploy/backup.sh`.

**Restore** (test this once):

```bash
sudo systemctl stop billing
gunzip -c /home/billing/backups/db-<stamp>.sqlite3.gz > /home/billing/app/data/db.sqlite3
sudo systemctl start billing
```

### 9. PayPal and PayHero go-live

1. Set `PAYPAL_MODE=live` with the live client ID and secret. In the PayPal dashboard, create a live webhook at `https://billing.kemboi.dev/payments/paypal/webhook/` for `PAYMENT.CAPTURE.COMPLETED`, and put its ID in `PAYPAL_WEBHOOK_ID`. Then `sudo systemctl restart billing`.
2. Confirm `PAYHERO_CHANNEL_ID` belongs to the live channel.
3. Run the small KES 1 M-Pesa test above.
4. Set the USD rate in Settings.

### Operations notes

- **Updating:** `cd ~/app && git pull && .venv/bin/pip install -r requirements.txt && .venv/bin/python manage.py collectstatic --noinput && sudo systemctl restart billing`.
- **Callback logs:** the PayHero callback URL contains the secret. Nginx logs the query string by default. Either rotate `PAYHERO_CALLBACK_SECRET` if logs are shared, or add `access_log off;` to a `location /payments/payhero/callback/` block.
- **Login protection:** the login page has no rate limit. Keep the owner password long, and consider `fail2ban` for SSH and the Nginx login path.
- **Brand logos and receipts:** the PDF uses Google Fonts (Source Serif 4, Inter). The VPS needs outbound HTTPS for that. Without it, the PDF falls back to Georgia and Helvetica.

## Project layout

```
billing/        Django project: settings, urls, wsgi
invoicing/      Models (Invoice, LineItem, Client, Receipt, Counter, BusinessSettings),
                views, forms, PDF rendering, overdue command, tests
payments/       PaymentAttempt, PayHero and PayPal clients, payment rules (services.py),
                callback and webhook views, tests
templates/      Owner pages, public page, shared A4 document, PDF wrappers
static/         document.css (shared print and web style), app.css, app.js
deploy/         systemd unit, Nginx site, backup script, cron file
```

## Known limits

- One owner, one currency for invoices (KES). PayPal receipts record the USD amount charged alongside the KES value.
- A payment is for the full invoice amount. Partial payments are not supported.
- PayHero's public docs I could access do not describe the callback body or the `transaction-status` response in full. The code confirms payments only through `transaction-status`, and it refuses to confirm when the expected fields are missing. Verify the real field names with a KES 1 test before you rely on it.
