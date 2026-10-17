# Ecommerce

A Django storefront with the parts a real shop needs: guest and account carts, Stripe Checkout with
signed webhooks, automatic and manual refunds, stock that cannot be oversold, coupons, reviews, email
verification and password reset, uploads to local disk or S3, background jobs, and a
staff sales dashboard. It runs with no setup on SQLite, and switches to Postgres, Redis and
Celery through environment variables.

<p>
  <img src="docs/images/storefront.png" alt="Storefront" width="49%">
  <img src="docs/images/product-reviews.png" alt="Product page with reviews" width="49%">
</p>
<p>
  <img src="docs/images/dashboard-light.png" alt="Sales dashboard, light" width="49%">
  <img src="docs/images/dashboard-dark.png" alt="Sales dashboard, dark" width="49%">
</p>

*Screenshots are output from `python manage.py seed_demo` data.*

## Features

| Area | What it does |
|---|---|
| **Catalog** | Search, pagination, product pages, stock, average rating |
| **Cart** | Guest cart in a cookie, account cart in the database; the guest cart merges into the account on login |
| **Checkout** | Totals computed on the server, coupon preview, Stripe Checkout (or a local stand-in in debug mode) |
| **Payments** | Signed Stripe webhook; idempotent; the paid amount is checked against the order |
| **Inventory** | Stock checked at add-to-cart and checkout, deducted on payment under a row lock |
| **Coupons** | Percent or fixed, minimum order, validity window, total and per-customer usage limits |
| **Reviews** | One per customer per product, only from verified buyers |
| **Accounts** | Register, login, logout, order history, profile with picture upload |
| **Email safety** | Signed, expiring verification links; password reset by email; both rate limited. Unverified accounts can browse but not check out or review |
| **Refunds** | Staff issue full or partial refunds from the admin; money taken for an order that can't be fulfilled is refunded automatically |
| **Uploads** | Product images and avatars go to `./media`, or to S3 / MinIO / R2 when `AWS_STORAGE_BUCKET_NAME` is set |
| **Background jobs** | Celery: order confirmation email, low-stock alerts |
| **Staff** | Admin with order inlines, refunds, coupon and review management, a sales dashboard (net of refunds) at `/admin/dashboard/` |
| **Operations** | Async JSON logging to files, throttled critical-error email, `/health/`, optional Sentry |

## Architecture

```mermaid
flowchart LR
    Browser -->|HTML + JSON| Web["Django + gunicorn<br/>WhiteNoise static"]
    Web --> PG[("PostgreSQL")]
    Web -->|uploads| Files[("./media or S3")]
    Web --> Redis[("Redis<br/>cache, sessions, broker")]
    Web -->|create Checkout Session| Stripe
    Stripe -->|signed webhook| Web
    Redis --> Worker["Celery worker"]
    Worker --> PG
    Worker -->|SMTP| Mail["Email"]
    Web -.->|async queue| Logs[("app.log / error.log")]
    Logs -.->|CRITICAL only| Mail
```

### Apps

The project is split by what each part owns. Dependencies only point downwards.

```mermaid
flowchart BT
    core["core<br/>health, logging, errors,<br/>throttle, demo data"]
    accounts["accounts<br/>Customer, login, email<br/>verification, password reset,<br/>profile + avatar"]
    catalog["catalog<br/>Product, Review,<br/>search"]
    orders["orders<br/>cart, Order, Coupon,<br/>checkout, fulfilment"]
    payments["payments<br/>Stripe gateway, webhook,<br/>refunds"]
    dashboard["dashboard<br/>staff sales numbers + chart"]
    accounts --> core
    catalog --> accounts
    orders --> catalog
    orders --> accounts
    payments --> orders
    dashboard --> payments
    dashboard --> orders
```

Business rules live in each app's `services.py` (`orders/services.py`, `payments/refunds.py`, ...).
Views parse requests and render; they never touch money or stock. Stripe is only reachable through
`payments/gateways.py`, so a different provider is a one-file change. One import goes against the
arrows on purpose: `catalog.services.can_review` asks `orders` whether the user bought the product,
and does it inside the function so the modules still load in order.

### Checkout and payment

```mermaid
sequenceDiagram
    actor C as Customer
    participant W as Web
    participant DB as Database
    participant S as Stripe
    participant Q as Celery

    C->>W: POST /process_order (total, coupon, address)
    W->>DB: lock cart, recompute total, check stock and coupon
    W->>DB: cart becomes PENDING
    W->>S: create Checkout Session (one-use coupon for any discount)
    W-->>C: redirect URL
    C->>S: pays
    S->>W: webhook checkout.session.completed (signed)
    W->>DB: lock order and products, check amount, deduct stock, mark PAID
    W->>Q: queue confirmation email (after commit)
    Note over W,DB: Replays are no-ops. If the order can't be honoured after payment,<br/>it is cancelled and a refund job is queued (see below).
```

### Refunds

```mermaid
sequenceDiagram
    participant W as Webhook / Admin
    participant DB as Database
    participant S as Stripe
    participant Q as Celery

    W->>DB: lock order, check amount_paid minus earlier refunds
    W->>DB: save Refund (pending)
    W->>S: refund(idempotency key = refund-id)
    S-->>W: refund id
    W->>DB: mark succeeded, order REFUNDED if nothing is left, put stock back if asked
    W->>Q: email the customer (after commit)
    Note over W,S: A crash between the pending row and the answer leaves a pending refund.<br/>Celery beat (every 10 minutes) or manage.py retry_refunds re-sends it with the same key,<br/>so it cannot pay twice.
```

A refund is created in three situations: staff click **Refund** on an order in the admin (any amount up
to what is left), the payment amount did not match the order, or the item sold out between add-to-cart
and payment. The last two happen on their own through a queued job, so the customer is not left
waiting for someone to notice a log line.

### Data model

```mermaid
erDiagram
    USER ||--o| CUSTOMER : "has profile"
    CUSTOMER ||--o{ ORDER : places
    ORDER ||--|{ ORDER_ITEM : contains
    PRODUCT ||--o{ ORDER_ITEM : "sold as"
    ORDER }o--o| COUPON : "discounted by"
    ORDER ||--o| SHIPPING_ADDRESS : "ships to"
    ORDER ||--o{ REFUND : "refunded by"
    PRODUCT ||--o{ REVIEW : receives
    USER ||--o{ REVIEW : writes

    ORDER {
        string status "open, pending, paid, cancelled, refunded"
        decimal discount
        decimal amount_paid "what the provider took"
        datetime paid_at
        string payment_session_id
        string payment_intent_id
    }
    REFUND {
        decimal amount
        string status "pending, succeeded, failed"
        string reason
        bool restocked
    }
    PRODUCT {
        decimal price
        int stock
        bool digital
    }
    COUPON {
        string code UK
        string kind "percent or fixed"
        decimal value
        int max_uses
        int used_count
    }
    REVIEW {
        int rating "1 to 5"
    }
```

An order is a cart while `open`, `pending` once checkout starts, then `paid` or `cancelled`, and
`refunded` once everything paid has been returned (a partial refund leaves it `paid`).
Database constraints back the rules: one open cart per customer, one row per product per order,
one review per user per product, ratings 1 to 5, coupon values positive, percent at most 100.

## Run it

### Locally, with nothing installed but Python

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python manage.py migrate
python manage.py seed_demo          # products, coupons WELCOME10 and SAVE5, buyers, reviews
python manage.py createsuperuser
python manage.py runserver
```

With `DJANGO_DEBUG` on (the default) and no `STRIPE_SECRET_KEY`, checkout uses a local stand-in that
takes payment instantly (and refunds instantly), so you can try the whole flow without a Stripe
account. Open `/admin/` for the admin and `/admin/dashboard/` for the sales dashboard. Emails
(verification links, password resets, order confirmations) are printed to the terminal until you set
`EMAIL_HOST`.


Outside debug mode checkout needs `STRIPE_SECRET_KEY`. To receive webhooks locally:
`stripe listen --forward-to localhost:8000/webhooks/stripe/`.

### Configuration

Everything is an environment variable; see [`.env.example`](.env.example) for the full list. A `.env`
file in the project root is read automatically (real environment variables win over it).

| Variable | Effect |
|---|---|
| `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS` | Required outside debug mode |
| `DATABASE_URL` | Postgres instead of SQLite |
| `REDIS_URL` | Redis cache and sessions, and the Celery broker |
| `SITE_URL` | Base address for links in emails (background jobs have no request to ask) |
| `REQUIRE_VERIFIED_EMAIL` | Block checkout and reviews until the email is confirmed. Default: on outside debug |
| `AWS_STORAGE_BUCKET_NAME` | Store uploads in S3 (or MinIO, R2, Spaces) instead of `./media`; see below |
| `MEDIA_ROOT` | Where local uploads go (default `./media`) |
| `CELERY_TASK_ALWAYS_EAGER` | Run jobs inline even with a broker (the test suite needs this) |
| `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET` | Stripe Checkout and webhooks |
| `DJANGO_ADMIN_EMAIL`, `EMAIL_HOST` | Where critical-error and low-stock mail goes |
| `DJANGO_BEHIND_PROXY`, `TRUSTED_PROXY_COUNT`, `DJANGO_SSL_REDIRECT` | Run behind an HTTPS reverse proxy: correct `https` URLs and per-visitor rate limits; see below |
| `DJANGO_CSP` | `enforce` (default), `report` or `off` for the Content-Security-Policy header |
| `LOG_TO_STDOUT` | Log to the console instead of rotating files |
| `SENTRY_DSN` | Turns on Sentry error reporting |

### Behind a proxy, and deployment checks

If a reverse proxy or load balancer terminates HTTPS in front of the app, set
`DJANGO_BEHIND_PROXY=true` (so Stripe return URLs and links are `https://`) and
`TRUSTED_PROXY_COUNT=<number of proxies>` (so rate limits see each visitor, not the proxy). Only do
this if the proxy always overwrites `X-Forwarded-*`. Optional: `DJANGO_SSL_REDIRECT`,
`DJANGO_HSTS_SECONDS` (default 3600), `DJANGO_HSTS_INCLUDE_SUBDOMAINS`, `DJANGO_HSTS_PRELOAD`.

`python manage.py check --deploy` lists what is still missing (no HTTPS `SITE_URL`, no Redis for
shared rate limits, no proxy settings). Starting any command with `DJANGO_DEBUG=true` and a public
`SITE_URL` is an error.

### Uploads and S3

Product images (staff, in the admin) and customer avatars (`/accounts/profile/`) are written through
Django's storage API, so one setting decides where they live:

- **Nothing set:** files go to `./media` and Django serves them at `/media/`. Fine for one server.
- **`AWS_STORAGE_BUCKET_NAME` set:** files go to the bucket through `django-storages`. Add
  `AWS_S3_ENDPOINT_URL` (and `AWS_S3_ADDRESSING_STYLE=path`) for MinIO or another S3-compatible
  service, `AWS_S3_CUSTOM_DOMAIN` for a CDN, and `AWS_QUERYSTRING_AUTH=true` for a private bucket.
  Leave the keys out to use an IAM role. Hosts with an ephemeral disk (Render, Heroku) need this.

Uploads are checked before they are stored: image extensions only (no SVG, which can carry scripts),
a size limit, and Pillow must be able to open the file. Avatars are also re-encoded as JPEG at
512 px, which strips EXIF data such as GPS position, and get a random file name. Replacing or
removing a picture deletes the old file.

## Tests and quality

```bash
python manage.py test                         # 318 tests, 97% line coverage
ruff check . && ruff format --check .
```

CI (`.github/workflows/ci.yml`) runs lint, a migration-sync check, and the tests against real
Postgres and Redis, then again on the zero-config SQLite setup to end after the SQLite run.
Tests cover the money paths directly: tampered totals, replayed webhooks, wrong paid amounts,
stock that vanishes after payment, coupon limits, and query counts that must not grow with cart size.

## Design decisions

- **The server owns the price.** The browser sends the total it saw only so a stale page can be
  detected. The charged amount is always recomputed from the database; a mismatch returns 409 and
  writes nothing.
- **Cart becomes a pending order.** Checkout freezes the cart so nothing changes while the customer
  is on Stripe. A cancel link (signed token) or an expired session restores the cart.
- **Stock moves on payment, not on add-to-cart.** Reserving at checkout would let abandoned carts
  lock stock. The cost is a rare race where two people pay for the last item; the loser's order is
  cancelled, a `CRITICAL` log fires, and the email handler alerts an admin to refund it.
- **Money is `Decimal` everywhere**, with database check constraints behind it.
- **Webhooks are idempotent.** Stripe retries; a repeat must not take stock or count a coupon twice.
- **Async logging.** Requests only enqueue a log record. A background thread writes JSON lines and
  sends at most one alert email per distinct critical message every five minutes.
- **Refunds are rows, not edits.** Each attempt is a `Refund` record, and the amount left is
  `amount_paid` minus refunds that are pending or succeeded, computed under a lock on the order. The
  provider call carries an idempotency key, so a retry after a timeout can't pay twice.
- **Money back is automatic when we broke the promise.** If the customer paid but the order can't be
  fulfilled, a queued job refunds exactly what the provider took. A failed attempt logs `CRITICAL`,
  which the throttled mail handler turns into one email to an admin.
- **Verification links carry the address they were sent to.** Changing the email invalidates old links,
  and links are built from `SITE_URL`, never from the request's Host header.
- **Existing accounts count as verified.** The migration that introduced verification trusts users who
  signed up before it existed, so nobody is locked out by a rule they never saw.
- **Zero-config by default.** No Redis means an in-memory cache and inline jobs, so a clone runs and
  tests immediately; production features switch on through environment variables.
