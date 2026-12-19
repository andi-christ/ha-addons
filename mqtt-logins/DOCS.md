# MQTT Logins

Makes a customer login on the Mosquitto add-on and emails it, once a person approves.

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

The mail script only sends messages signed by this add-on. The private key stays in the add-on's data.
The public key is in the log at start, and goes in `MODULUS` in `Code.gs`. If the
add-on is removed and installed again it makes a new key, so update `MODULUS` and redeploy the script.
