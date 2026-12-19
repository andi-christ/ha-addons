/**
 * Sends the email for the MQTT Logins add-on, from andrew@faikin.au.
 * Only messages signed by the add-on's private key are sent. MODULUS is its PUBLIC key, so
 * nothing in this file is secret. Run authorise() once in the editor after creating the project.
 */
const MODULUS = '__MODULUS__';
const FROM = 'andrew@faikin.au';

function authorise() { Logger.log(GmailApp.getAliases().indexOf(FROM) >= 0 ? 'Ready' : FROM + ' is not a send-as address'); }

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
