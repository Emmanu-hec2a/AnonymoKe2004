# AnonymoKe early photo reveal rollout

Early photo reveal costs KES 200 once for one approved photo in an existing match. Confirmed payment unlocks that photo for the purchaser without verification or a separate request to its owner. The owner must previously have enabled Optional instant photo visibility. Existing accounts stay opted out.

Normal mutual reveal retains its verification and consent rules. Paid photo access does not reveal private names or social handles, change the match to unmasked, enable photo messaging, or create a subscription. A new photo or a new consent grant requires a new purchase.

## Enable the backend

Deploy the API and worker together and apply the store and compliance migrations. Keep one Celery beat instance running and consume the `default` queue. The beat schedule recovers committed orders and callbacks every minute.

Set `EARLY_REVEAL_MPESA_ENABLED=True` on both the API and worker when the direct APK, privacy notice, customer support and merchant refund procedure are ready. It defaults to `False`. Existing Daraja Buy Goods credentials, callback token, Redis and R2 settings are reused. Use `PAYMENT_PROVIDER=daraja` with matching live or sandbox credentials. No SMS or WhatsApp service is needed.

The canonical product is `unmask-fast-track`, priced at KES 200 by migration. Its generic-catalogue `is_active` flag stays false to protect older APKs during rollout; scoped checkout uses `EARLY_REVEAL_MPESA_ENABLED` instead. Do not activate that legacy catalogue flag. The generic shop excludes this product and rejects purchases without a selected profile. Old fast-track entitlements cannot unlock photos.

Review the privacy-policy addendum dated November 29, 2026 before enabling the feature. The app and public backend policy carry the same addendum. Users enable the separate, versioned permission under Profile > Privacy and consents and can withdraw it there. Do not enable it for existing accounts through a data migration or bulk update.

## Build the direct APK

Replace `NEXT_NUMBER` with a version code higher than the latest distributed build. Run from the mobile repository in CMD after freeing enough disk space:

```cmd
flutter pub get
flutter test --dart-define=DISTRIBUTION_CHANNEL=direct test/early_reveal_test.dart test/legal_documents_test.dart
flutter build apk --release --build-number=NEXT_NUMBER --dart-define=DEMO_MODE=false --dart-define=DISTRIBUTION_CHANNEL=direct --dart-define=API_BASE_URL=https://api.anonymoke.co.ke/api/v1 --obfuscate --split-debug-info=artifacts/symbols/early-reveal-NEXT_NUMBER
```

Keep the symbol files and release keystore. Do not upload this direct APK to Google Play. Play builds omit `DISTRIBUTION_CHANNEL=direct`, so the early-reveal M-Pesa checkout is hidden. Google generally requires Play Billing for paid digital functionality in Play-distributed apps unless an exception applies. See [Google Play payments policy](https://support.google.com/googleplay/android-developer/answer/9858738?hl=en). Existing premium and boost M-Pesa flows need a separate Play Billing review; this change restricts early reveal.

The bundled consent revision is `2026-11-29`. Remove an older `CONSENT_VERSION` build override or update it to that revision so bundled legal links remain usable.

## Test payment and access

Use two consenting adult test accounts with an existing match. Enable optional photo visibility on the photo owner's account. The buyer opens Instant photo reveal in that chat and enters their M-Pesa number. The backend fixes the amount at KES 200; client-supplied prices are ignored. The photo appears after the callback is independently confirmed with Daraja. WebSockets update the viewer, with polling as a fallback.

Check duplicate taps, closing and reopening checkout, cancelling the STK prompt, a delayed callback, and a network failure after checkout. A pending purchase is reused rather than charged twice. Each phone has a 60-second initiation cooldown and a five-request hourly limit, in addition to account throttling. Cache outages prevent new payment requests.

Revoke the owner's permission, replace the photo, block the buyer, close the match, pause the owner's profile and delete an account. Further access must be denied. Re-enabling consent must not revive old purchases. Private photo links expire within 60 seconds; an already viewed image cannot be recalled.

Android requests screenshot protection before rendering the paid photo. The viewer clears on backgrounding and account changes. Test the secure-view behavior on an actual device before release.

## Reconcile payments and refunds

Callbacks are stored durably before acknowledgement. Their short-lived proof is encrypted, and completed reconciliation clears it. Remaining encrypted proof expires after 30 days. Minimal financial and refund references remain separate from profile data.

The admin's Early reveal orders list exposes `payment_unknown` and `refund_review`. A worker crash or timeout after initiating STK can leave the result unknown. Pending requests are also queried with Daraja. A confirmed payment with a missing receipt callback stays blocked for reconciliation until receipt metadata or merchant resolution is available. Do not retry STK automatically: that could collect twice. Check the merchant portal using the purchase and checkout references. Callback logs show retry errors and reconciliation references without exposing phone metadata.

If payment is confirmed after the photo becomes unavailable, access is denied and the order enters `refund_review`. **Refunds are merchant-operated. Recording a reference in admin does not transfer money.** Complete the actual reversal or refund through your approved M-Pesa merchant process, then mark the order Refunded and enter the confirmed refund reference. If the merchant confirms an unknown request never debited the customer, mark that unknown order Failed and record the merchant case reference in the same field. The backend requires that reference before releasing the pending request. Do not label an uncharged request Refunded. Admin changes are audited. Operators cannot grant photo access through this screen.

Investigate unresolved callbacks and unknown orders daily. Do not mark a purchase refunded without confirming that money was returned. Use the purchaser's receipt and purchase reference for support. No automatic outbound SMS or WhatsApp alerts are configured.

## Disable or roll back

Set `EARLY_REVEAL_MPESA_ENABLED=False` on both services to stop new purchases and paid-photo access. Pending confirmed payments whose access cannot be granted enter refund review. Already issued links can remain valid for up to 60 seconds.

Before rolling back to backend code from before this feature, also deactivate the `unmask-fast-track` catalogue product in the database. Older code does not understand scoped unlocks. Preserve orders, callbacks and financial records for reconciliation; do not reverse the new schema migrations while a newer worker is running.
