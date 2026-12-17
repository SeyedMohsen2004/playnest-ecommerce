# Payment methods and financial rules

## Supported gateways

PlayNest supports Zarinpal for regular online payment and TorobPay for eligible
credit purchases. The browser requests payment with an order ID and gateway
identifier; Django checks ownership, payable order state, inventory, and the
stored order snapshots before creating an attempt. The browser cannot submit a
discount amount or a payable total.

Every attempt stores the gateway, final amount, coupon discount, online
discount percentage and amount, and shipping amount. These values remain fixed
for that attempt. A later administrator setting change affects new attempts
only. A second attempt cannot be created while an attempt is OPEN or UNCERTAIN.
A gateway switch requires provider evidence that the earlier attempt is
terminal; browser closure, timeout, or Zarinpal NOK is not such evidence.

Each payment separately records local accounting status, attempt lifecycle
(OPEN, UNCERTAIN, TERMINAL), and request stage (NOT_STARTED,
ELIGIBILITY_CHECK, CREATE_REQUEST_SENT, AUTHORITY_OR_TOKEN_RECEIVED). The
database enforces at most one OPEN or UNCERTAIN attempt per order. A create
request is marked before its external POST. If its result is ambiguous or a
process dies, the same attempt stays blocked and is not automatically retried.

## Discount configuration and calculation

In Django Admin, open **تنظیمات پرداخت** and edit **درصد تخفیف پرداخت آنلاین**.
The value is an integer from 0 through 100 and defaults to 0. Only staff with
the normal model change permission can edit it. Public payment options expose
the percentage and calculated amounts, never gateway credentials.

The existing coupon discount is calculated first and only against product
prices. The online payment discount is then calculated on the remaining product
subtotal for Zarinpal only. Shipping is added after both discounts and is never
discounted. TorobPay receives no online payment discount. The backend performs
all calculations with integer arithmetic and rounds the online percentage
discount half up in the internal monetary unit.

```text
products_after_coupon = product_subtotal - coupon_discount
zarinpal_total = products_after_coupon - online_discount + shipping
torobpay_total = products_after_coupon + shipping
```

Coupon behavior, reservations, and redemption remain owned by the order
checkout/finalization services. The discount percentage and amount are copied
to the payment snapshot, so old attempts are not repriced.

## Currency units

Order and payment amounts use integer Toman (the existing storefront unit).
Zarinpal receives the existing IRT amount in Toman. TorobPay requires Rials;
`toman_to_rial()` centrally converts the stored payment amount by multiplying
by ten. TorobPay eligibility, token creation, cart values, callback amount
checks, and status checks all use Rials. The API preview and browser continue to
show Toman.

## TorobPay configuration

Set these backend-only environment variables in the deployment secret store:

```text
TOROBPAY_CLIENT_ID
TOROBPAY_CLIENT_SECRET
TOROBPAY_USERNAME
TOROBPAY_PASSWORD
TOROBPAY_BASE_URL=https://cpg.torobpay.com
TOROBPAY_RETURN_URL=https://api.example.invalid/api/v1/payments/torobpay/callback/
```

The example environment templates contain placeholders only. The base URL must
use HTTPS. OAuth uses the documented Basic `client_id:client_secret` header and
username/password JSON body. The returned JWT is cached for 50 minutes, leaving
a safety margin before its documented one-hour expiry. Provider requests have
explicit connect/read timeouts. Neither credentials nor bearer/payment tokens
are exposed through API responses or Django Admin.

The authenticated eligibility request uses the final TorobPay amount in Rials.
The documented supported range is 200,000 through 1,000,000,000 Rials. An
unavailable, malformed, ineligible, or out-of-range response hides the TorobPay
option. Eligibility is checked again before token creation.

Token creation uses `ONLINE_CREDIT`, the server's saved order lines, category
names, recipient details, and the explicit checkout city and province. Existing
PlayNest has no tax calculation, so the cart sends tax amount zero and
`isTaxIncluded=false`. The cart contains one list entry. The current payload
maps `cartItems[].amount` to the saved **unit** price, with `count` carrying the
quantity; `cartList.totalAmount` to gross saved product subtotal plus shipping;
`shippingAmount` to shipping separately; `isShipmentIncluded=true`; and
`discountAmount` to the coupon discount. The top-level `amount` is the net
payable amount from the immutable payment snapshot. This mapping must remain
aligned with the field definitions in TorobPay API v1.3.31, especially the
meaning of `totalAmount`, `shippingAmount`, and `isShipmentIncluded`; if a
provider schema or account-specific contract does not state their relationship
unambiguously, do not enable token creation until TorobPay confirms it. The
payment page URL is accepted only over HTTPS on a `torobpay.com` domain.

## TorobPay lifecycle and recovery

The return URL accepts the provider's form-encoded POST with `transactionId`,
`state`, and `amount`. Callback transaction, provider gateway, and exact Rial
amount are checked before a provider operation. Status maps PENDING to NEW, IPG,
or W_FOR_VERIFY; VERIFY to W_FOR_SETTLE; SETTLE to ONGOING, PAID, or UPDATED;
and REVERT to FAILED or CANCELED.

An OK browser state is not itself payment evidence. PlayNest reads authenticated
Status and calls Verify after an OK callback when Status is PENDING. A successful
Verify is persisted as payment evidence (`verified_at` and provider transaction
reference) before the separate Settlement request. Delivery and order
finalization wait for Status SETTLE, which confirms the provider's settled
lifecycle. A successful Settlement response is followed by Status validation of
amount, transaction reference, and SETTLE state. A FAILED callback first reads
Status. Because PENDING combines NEW, IPG, and W_FOR_VERIFY, PlayNest does not
call Revert from that result: it cannot establish Revert's documented
W_FOR_VERIFY precondition. A failed callback remains unresolved until Status
provides authoritative REVERT or payment evidence. Status VERIFY or SETTLE
after a failed callback follows the settlement path.

An authenticated Status state REVERT with the expected amount and transaction
reference is required before a TorobPay attempt becomes terminally failed.
PENDING alone never proves success or failure. Run
`python manage.py reconcile_torobpay_payments --batch-size 100 --dry-run` to
inspect a bounded candidate batch; omit `--dry-run` to reconcile it.

`Verify` advances W_FOR_VERIFY to W_FOR_SETTLE. `Settlement` follows Verify and
advances W_FOR_SETTLE to ONGOING. The callback calls Settlement synchronously;
the provider documentation says it is due by the end of the same day and may
automatically advance an unpaid-to-settle order after its shorter settlement
window. Schedule reconciliation from the operations scheduler (for example,
every five minutes) and alert on unresolved counts; PlayNest does not add a
background-job framework. Zarinpal ambiguous create requests cannot be reliably
looked up by merchant order through the documented API. Keep those attempts
blocked for provider-portal/manual reconciliation; do not create another
authority based only on timeout or Inquiry FAILED.

Each mutating operation is recorded under a short row-locked ownership
transaction before its network request. Network requests run without database
locks. A five-minute lease supports recovery after a crashed worker. If a
Verify or Settlement request has an ambiguous result, the next worker checks
Status and will not replay that same operation merely because the response was
lost. PlayNest currently does not issue Revert because the Status response
collapses W_FOR_VERIFY with NEW and IPG. Status may lag an operation that is
still in flight; such an attempt stays unresolved pending later provider
evidence. The database fencing token prevents stale local writes but cannot
cancel a request already sent to TorobPay. Manual resolution is blocked while a
lease is active and after a Verify, Settlement, or legacy Revert stage was
marked sent, because a crash may leave its external result ambiguous. Continue
provider Status reconciliation or escalate to TorobPay support. Staff must
provide independent provider evidence; text entered in the evidence field is
not proof of payment.

Staff with Payment change permission can open an uncertain attempt in Django
Admin and use **Resolve uncertain attempt** only after checking provider-side
evidence. The action requires a reason and evidence reference, records the
actor and timestamp, and can close only an unverified uncertain attempt; it
cannot mark an attempt paid or close an attempt with successful Verify evidence.
Payment records expose lifecycle, request stage, provider operation stage, last
reconciliation outcome/time, and the manual review flag. Gateway tokens and
payment-page URLs remain hidden.

Revert and Cancel have different provider effects. Revert is intended for the
early W_FOR_VERIFY stage and is time-dependent. Cancel is a merchant-initiated
operation applicable to W_FOR_VERIFY, W_FOR_SETTLE, and ONGOING subject to
provider rules and refund timing. PlayNest does not call Cancel automatically
on browser abandonment or local order cancellation. Do not retry Cancel
blindly; check provider status and the merchant's approved refund procedure
first.

## Local validation and launch requirements

Automated tests mock every gateway request. They must never use live merchant
credentials. Before enabling the method in production, the merchant must supply
active TorobPay credentials, approve the return URL and store eligibility, and
validate a controlled sandbox or low-value payment including callback,
Verify, Settlement, and reconciliation. The local code checks cannot confirm
merchant activation or provider-side account configuration.

Run the reviewed migrations before rollout, set the TorobPay variables in the
secret store, configure the provider return URL to the public API origin, and
schedule reconciliation. Monitor unresolved attempts and payment/order
manual-review flags. Do not use database edits to mark a payment paid.
