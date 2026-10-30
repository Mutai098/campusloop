# CampusLoop — standalone student marketplace demo

CampusLoop is a standalone Flask project. It does not depend on MarketNest.

## Run locally

```bash
python -m venv .venv
# Windows PowerShell:
.venv\\Scripts\\Activate.ps1
# macOS/Linux:
# source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env   # Windows; on macOS/Linux use: cp .env.example .env
python app.py
```

Open `http://127.0.0.1:5000`. The development admin login is `/admin/login`; set `ADMIN_USERNAME`, `ADMIN_PASSWORD`, and `SECRET_KEY` in `.env` before use.

## Registration and contact verification

1. `/register`: enter full name, username, and password. Student ID upload/scanning is not part of registration.
2. Student accounts do **not** require administrator approval. After registration, CampusLoop sends a welcome/verification email. The student must click the secure email link before signing in.
3. Email is verified once and then the profile hides the re-verification form.
4. Phone verification is only required when the student is ready to post an item. Browsing does not require phone verification.

### Email verification

Email verification is real: the app sends a signed, expiring verification link through the Brevo HTTP API. Configure `BREVO_API_KEY`, `BREVO_SENDER_EMAIL`, and `BREVO_SENDER_NAME` in `.env`. Phone confirmation remains local for this testing build. Posting is checked server-side and requires verified email plus verified phone.

### Forgot password

The sign-in page includes **Forgot password?**. Password reset links are sent to a verified email address through Brevo. Links expire after 30 minutes. Reset links expire after 30 minutes.

## Email notifications

Brevo is used for verification, password resets, account security notices, and listing/payment updates. If Brevo is not configured, the application logs a warning and does not pretend an email was sent.

## Important before public launch

- Set a strong random `SECRET_KEY` and strong admin credentials.
- Use real email/SMS verification codes, HTTPS, CSRF protection, login throttling, and secure session settings.
- Configure Tesseract and ZBar on the server and test with real ID images; treat scan results as untrusted input.
- Add an approved, privacy-respecting process to verify student enrolment; do not rely on OCR/barcodes alone.
- Review consent, secure storage, access controls, and retention policy for student ID images.
## M-PESA 2% listing fee

A listing is created with `payment_pending`, then CampusLoop initiates a Safaricom Daraja Lipa na M-PESA Online (STK Push) request for the 2% fee. The listing changes to `pending` only after the M-PESA callback reports `ResultCode=0` and the callback amount/phone match the stored payment. Admin approval is blocked for unpaid listings.

Configure the Daraja consumer key, consumer secret, shortcode, passkey, `MPESA_TRANSACTION_TYPE`, optional `MPESA_PARTY_B` (for Till/Buy Goods), and a public HTTPS `MPESA_CALLBACK_URL` in `.env`. Use `MPESA_ENV=sandbox` for Daraja testing, then switch to `production` with live credentials. Safaricom requires the callback URL to be publicly reachable over the internet.

The STK amount is an integer KSh value, so the exact 2% is rounded to the nearest KSh (minimum KSh 1).


## Brevo email setup
This version uses the Brevo transactional email API instead of SMTP. Generate an API key in Brevo and configure a verified sender. Put the key in `BREVO_API_KEY` and the verified sender address in `BREVO_SENDER_EMAIL`. Brevo sends the welcome email, email verification links, password reset links, listing approval/rejection notices, and M-PESA payment notifications.

## Favourites, listings and messaging
Signed-in students can favourite approved listings using the heart on product cards and view them under **My favourites**. **My listings** provides seller controls to edit pending listings, remove listings, mark live listings as sold, and review listing/payment status. Each approved product has a detail page with seller contact, a **Message seller** inbox flow, and a **Call** button when a phone number is available. The database keeps the existing student and listing history; new conversation/message tables are created automatically.

## Listing rejection emails
Administrators must enter a rejection reason. The seller receives an email whose subject includes the listing title and whose body includes the reason.


## Recent marketplace/account updates
- Student accounts are activated after email verification; there is no student admin approval queue.
- Profile includes change password, forgot-password access, profile picture upload, notifications, support/report-problem, and permanent account deletion.
- Account deletion removes the student and associated listings, payments, favourites, conversations/messages, notifications and uploaded files from the database/storage.
- Marketplace search supports keyword, category, minimum price and maximum price filters.
- Inbox and favourites include search.
- Inbox shows unread message count live in the navigation, polls for new messages without a page refresh, and shows a live typing indicator.
- Profile pictures appear in inbox conversations.
- The main navigation no longer contains a Sell an item link; posting starts from My listings → Post item.
- Footer includes Report a problem and Forgot password links.
