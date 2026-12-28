# MQTT Logins

Makes a customer login on the Mosquitto add-on and emails it, once a person approves, or once the order matches (see Automatic approval).

1. A request is filed as JSON on the add-on's standard input (the `hassio.app_stdin` action, or
   `ha_manage_app` with `action: stdin`), or with `POST /api/requests` through Ingress and the header
   `X-Requested-With: mqtt-logins`. The log says whether it was accepted. `{"cancel": "<id>"}` on
   standard input cancels a waiting request. Nothing on standard input can approve. Fields: `name`, `order`, `mac` (last four), `to`, `subject`,
   `body` (with `{{USERNAME}}` and `{{PASSWORD}}` once each), and optionally `thread_id`,
   `reason`, `replace` and `test`. The login is named `name-order-mac`, all lower case.
2. An approver opens **MQTT Logins** in the Home Assistant sidebar and presses **Approve and send**.
3. The add-on makes a random password, gives Mosquitto a hash of it, restarts the broker, checks the
   login works and sends the email. If the login does not work, the old logins are put back.

The password is never stored, logged or shown. If a customer loses it, file the request again with
`replace: true`. A `test` request removes its login at the end.

| Option | Meaning |
|---|---|
| `approvers` | Home Assistant user IDs allowed to approve. Empty means nobody can |
| `mail_url` | Web app URL of the mail script in `apps-script/` |
| `auto_approve` | Off by default. See below |

The mail script only sends messages signed by this add-on. The private key stays in the add-on's data.
The public key is in the log at start, and goes in `MODULUS` in `Code.gs`. If the
add-on is removed and installed again it makes a new key, so update `MODULUS` and redeploy the script.

## Automatic approval

With `auto_approve` on, each new request is checked against Shopify by the mail script. It goes through
without a person only when all of these are true:

- the order number is one Shopify order, and that order is not cancelled
- `to` is the email address on that order
- `mac` matches a module in the order's `custom.module_macs`, which the packing scanner fills in

Everything else waits on the page, with the reason shown: no match, no MACs on the order (orders packed
before the scanner), a `replace` or `test` request, Shopify not answering, or more than five automatic
approvals in 24 hours. Each login restarts the broker, which drops connected modules for a moment.

To set it up:

1. Put the new `Code.gs` (keep your `MODULUS`) and `appsscript.json` in the mail script.
2. In the script's Project settings, add the script properties `SHOPIFY_SHOP` (the part before
   `.myshopify.com`), `SHOPIFY_CLIENT_ID` and `SHOPIFY_CLIENT_SECRET`, for an app with `read_orders`.
   Keep them there, not in the add-on's options, which can be read through Home Assistant.
3. Run `authorise()` in the editor. It asks for the new permission and tests Shopify.
4. Deploy a new version to the same deployment, update the add-on, then turn `auto_approve` on.
