/**
 * Sends the email for the MQTT Logins add-on, from andrew@faikin.au, and checks a request against its
 * Shopify order for automatic approval (script properties SHOPIFY_SHOP, SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET).
 * Only messages signed by the add-on's private key are accepted. MODULUS is its PUBLIC key, so
 * nothing in this file is secret. Run authorise() once in the editor after creating the project.
 */
const MODULUS = '__MODULUS__';
const FROM = 'andrew@faikin.au';

function authorise() {
  Logger.log(GmailApp.getAliases().indexOf(FROM) >= 0 ? 'Email ready' : FROM + ' is not a send-as address');
  Logger.log('Shopify ready: ' + shopify_('{ shop { name } }', {}).shop.name);
}

function doGet() { return ContentService.createTextOutput('MQTT login mailer'); }

function doPost(e) {
  let out;
  try { out = handle_(JSON.parse(e.postData.contents)); }
  catch (err) { out = { ok: false, error: String(err && err.message || err) }; }
  return ContentService.createTextOutput(JSON.stringify(out)).setMimeType(ContentService.MimeType.JSON);
}

function handle_(b) {
  const digest = Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, String(b.payload), Utilities.Charset.US_ASCII)
    .map(x => ('0' + (x & 255).toString(16)).slice(-2)).join('');
  if (!verify_(digest, String(b.sig), MODULUS)) throw new Error('bad signature');
  const m = JSON.parse(Utilities.newBlob(Utilities.base64Decode(b.payload)).getDataAsString('UTF-8'));
  if (Math.abs(Date.now() / 1000 - m.at) > 300) throw new Error('request too old');
  const cache = CacheService.getScriptCache();
  if (cache.get(m.id)) throw new Error('already sent');
  cache.put(m.id, '1', 1200);
  if (m.check) return checkOrder_(m.check);

  const opts = { from: FROM, name: 'Andrew', htmlBody: html_(m.body) };
  const target = m.thread_id ? replyTarget_(m.thread_id, m.to) : null;
  if (m.thread_id && !target) throw new Error('no message from that address in the thread');
  if (target) target.reply(m.body, opts);
  else GmailApp.sendEmail(m.to, m.subject, m.body, opts);
  return { ok: true };
}

/** The customer's own latest message, so the reply can only go back to them. */
function replyTarget_(id, to) {
  const thread = GmailApp.getThreadById(id);
  if (!thread) return null;
  const addr = s => (String(s).match(/<([^>]+)>/) || [, s])[1].trim().toLowerCase();
  return thread.getMessages().filter(x => !x.isDraft() && addr(x.getReplyTo() || x.getFrom()) === to.toLowerCase()).pop() || null;
}

/** Does this order number, email address and MAC (last four) belong to one live order? Never returns order data. */
function checkOrder_(c) {
  const no = why => ({ ok: true, match: false, why: why });
  if (!/^\d{1,10}$/.test(c.order) || !/^[0-9a-f]{4}$/.test(c.mac) || !c.to) return no('the request is incomplete');
  const name = 'FKN-' + c.order;
  const found = shopify_('query($q: String!) { orders(first: 10, query: $q) { nodes { name email cancelledAt metafield(namespace: "custom", key: "module_macs") { value } } } }',
    { q: 'name:' + name }).orders.nodes.filter(o => o.name === name);
  if (found.length !== 1) return no('the order was not found');
  const o = found[0];
  if (o.cancelledAt) return no('the order is cancelled');
  if (!o.email || o.email.trim().toLowerCase() !== String(c.to).trim().toLowerCase()) return no('the email address is not the one on the order');
  const macs = JSON.parse(o.metafield && o.metafield.value || '[]').map(x => String(x).toLowerCase().replace(/[^0-9a-f]/g, ''));
  if (!macs.length) return no('the order has no module MACs recorded');
  if (!macs.some(x => x.length === 12 && x.slice(-4) === c.mac)) return no('the MAC is not one packed for the order');
  return { ok: true, match: true };
}

function shopify_(query, variables) {
  const p = PropertiesService.getScriptProperties(), cache = CacheService.getScriptCache();
  const shop = p.getProperty('SHOPIFY_SHOP'), id = p.getProperty('SHOPIFY_CLIENT_ID'), secret = p.getProperty('SHOPIFY_CLIENT_SECRET');
  if (!shop || !id || !secret) throw new Error('Shopify is not set up');
  const base = 'https://' + shop + '.myshopify.com/admin/';
  let tok = cache.get('shopifyToken');
  if (!tok) {
    const r = UrlFetchApp.fetch(base + 'oauth/access_token', { method: 'post', muteHttpExceptions: true,
      payload: { grant_type: 'client_credentials', client_id: id, client_secret: secret } });
    if (r.getResponseCode() !== 200) throw new Error('Shopify sign-in failed');
    const j = JSON.parse(r.getContentText());
    tok = j.access_token;
    cache.put('shopifyToken', tok, Math.max(60, Math.min(21600, (Number(j.expires_in) || 3600) - 300)));
  }
  const r = UrlFetchApp.fetch(base + 'api/2026-04/graphql.json', { method: 'post', contentType: 'application/json', muteHttpExceptions: true,
    headers: { 'X-Shopify-Access-Token': tok }, payload: JSON.stringify({ query: query, variables: variables }) });
  const j = r.getResponseCode() === 200 ? JSON.parse(r.getContentText()) : {};
  if (!j.data || j.errors) throw new Error('Shopify did not answer');
  return j.data;
}

function html_(t) {
  const esc = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  return '<div style="font-family:Verdana,sans-serif;font-size:13px">' + esc(t).replace(/\r?\n/g, '<br>') + '</div>';
}

/** RSA PKCS#1 v1.5 check with SHA-256 and e = 65537. */
function verify_(digestHex, sigHex, modHex) {
  if (!/^[0-9a-f]{512}$/.test(modHex) || !/^[0-9a-f]{512}$/.test(sigHex)) return false;
  const n = BigInt('0x' + modHex), s = BigInt('0x' + sigHex);
  if (s >= n) return false;
  let r = s;
  for (let i = 0; i < 16; i++) r = (r * r) % n;
  r = (r * s) % n;
  const tail = '003031300d060960864801650304020105000420' + digestHex;
  const want = '0001' + 'f'.repeat(512 - 4 - tail.length) + tail;
  return ('0'.repeat(512) + r.toString(16)).slice(-512) === want;
}
