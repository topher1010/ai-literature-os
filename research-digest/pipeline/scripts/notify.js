'use strict';
/**
 * notify.js: one place where unattended jobs raise an alert.
 *
 * topic-apply.js --from-supabase and interest-drift.js call notify(name,
 * description) when something needs a human (an accepted topic went stale, a
 * monthly run failed). Names start with "Research digest - " and are stable,
 * so a receiver can de-duplicate on them.
 *
 * DIGEST_ALERT_CMD: path to an executable that receives the name and the
 * description as two arguments (no shell). Point it at whatever you use: a
 * script that files a ticket, posts to a chat webhook, or sends mail. Unset,
 * the alert is printed to stderr, which lands in the cron log.
 *
 * Throws if the command fails, so callers can record that the alert itself
 * could not be delivered.
 */
const { spawnSync } = require('child_process');

function notify(name, description = '') {
  const text = String(description).slice(0, 2000);
  const cmd = process.env.DIGEST_ALERT_CMD;
  if (!cmd) {
    console.error(`ALERT: ${name}\n${text}`);
    return 'stderr';
  }
  const r = spawnSync(cmd, [name, text], { encoding: 'utf8', timeout: 60000 });
  if (r.error) throw new Error(`alert command failed: ${r.error.message}`);
  if (r.status !== 0) throw new Error(`alert command exit ${r.status}: ${(r.stderr || r.stdout || '').slice(0, 300)}`);
  return (r.stdout || '').trim();
}

module.exports = { notify };
