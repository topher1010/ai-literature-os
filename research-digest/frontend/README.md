# Research Digest: Frontend

Static HTML/CSS/JS site with Vercel serverless API routes. Reads from Supabase live; the [pipeline](../pipeline/) (cron job) writes to Supabase. No build step, no framework, no npm dependencies.

Three pages:

- **`index.html`** (`/`): **Curated picks.** The papers you saved from the digest, public, newest first, grouped by month saved, last 90 days by default with "Show older" paging. Read through the `public_papers` view. Admin extras: a vault badge per card and a "Pending vault" filter.
- **`digest.html`** (`/digest`): **Weekly digest.** Every scored paper, grouped by weekly batch. Within a week, rows at relevance 4.5 and above are expanded and the rest sit behind "Show N more". Admin: one-click **Save**, "Done reviewing" per week (top and bottom of each batch), and the topic suggestion card at the top.
- **`grants.html`** (`/grants`): NIH grants relevant to your research, filterable by search label and mechanism. Admin: a star to flag a grant for follow-up.

`vercel.json` rewrites `/digest` and `/grants` and permanently redirects the legacy paths (`/library`, `/library.html`, `/index.html`, `/digest.html`, `/grants.html`). Vercel checks the filesystem before rewrites, so the home page must literally be `index.html`.

## Setup

1. **Apply the schema.** Run [`../pipeline/schema.sql`](../pipeline/schema.sql) in the Supabase SQL editor (tables, the `public_papers` view, unique indexes, RLS, and every permission).
2. **Substitute Supabase credentials** in `app.js`, `library.js`, and `grants.js`:
   ```js
   const SUPABASE_URL = 'YOUR_SUPABASE_URL';
   const SUPABASE_ANON_KEY = 'YOUR_SUPABASE_ANON_KEY';
   ```
   Use your project URL and the publishable (anon) key. It is safe in browser code because the permissions in `schema.sql` limit it to reading the public tables and the view (the database's default permissions do not: apply the whole file). Whatever it can read is public; [`docs/responsible-use.md`](../../docs/responsible-use.md) lists it. The server-side secret key is NOT and lives only in Vercel env vars.
3. **Branding.** Edit the `<title>`, `<meta name="description">`, `header-brand`, hero text and `<footer>` in the three HTML files, and add a `<link rel="canonical">` for your domain if you want one.
4. **Deploy to Vercel.** Connect the repo with this folder as the root, set the environment variables below, deploy. `.vercelignore` keeps tests and repo docs out of the deployment.

## Vercel environment variables

| Variable | Used by | Purpose |
|---|---|---|
| `SUPABASE_URL` | `api/_lib/supabase.js` | Same URL as the in-browser constant. |
| `SUPABASE_SERVICE_KEY` | API routes | Server-side key (`sb_secret_...` or the legacy service_role JWT) for admin writes and admin-only reads. Mark it sensitive. |
| `DIGEST_ADMIN_PASSWORD` | `api/login.js` | Password from which the HMAC auth token is derived. Long and random; mark it sensitive. Changing it revokes every session. |
| `TOPIC_SUGGESTIONS_ENV` | `api/topic-suggestions.js`, `api/topic-decision.js` | Optional. Default `production`. Set `test` on the Preview environment so preview deployments only see and decide test rows. |

The Node runtime for `api/` is pinned with `engines.node` in `package.json`.

## Architecture

```
Browser (anon read) ─→ Supabase REST: digest_papers, digest_grants, public_papers,
        │                             dismissed_batches, flagged_grants
        ↓
  /api/* routes ───→ Supabase REST with the service key (admin only)

  /api/login              POST: checks DIGEST_ADMIN_PASSWORD (constant-time), sets cookies
  /api/logout             POST only: clears cookies
  /api/save               POST: one-click save of a digest paper into the library (below)
  /api/library-state      GET: identifiers + vault state of every library row (no-store)
  /api/dismiss-batch      POST: "Done reviewing" for a week (dismissed_batches)
  /api/flag-grant         POST: flag / unflag a grant (flagged_grants)
  /api/topic-suggestions  GET: at most 2 pending topic suggestions (no-store)
  /api/topic-decision     POST: Add / Not now / Never, or Fade / Keep / Never ask
  /api/remove             POST: delete library rows (not linked from the UI)
  /api/update-paper       410: legacy actions, suspended behind ENABLE_LEGACY_ACTIONS
  /api/feedback           410: the retired multi-select save
```

Shared helpers: `api/_lib/auth.js` (`makeToken`, `parseCookies`, `requireAdmin`, `tokensMatch`; constant-time HMAC compare), `api/_lib/supabase.js` (`supabaseRequest`, `quoteId`, `inFilter`, `eqFilter`, `orFilter`, `ilikeFilter`, `likeLiteral`), `api/_lib/library.js` (`normalizeDoi`, `digestSlug`, `libraryIdFor`, `libraryState`, `getISOWeek`). The `_lib/` prefix keeps them out of Vercel's function build. Browser-side: `lib/admin.js` (cookie check, login modal, library-state loader, vault labels, shared by all pages), `lib/topic-card.js` (suggestion card markup), `lib/sanitize.js`.

### Saving a paper

The digest page's **Save** button calls `/api/save` with a client-generated `op_id`:

- It resolves an existing library row by digest slug, then PMID, then case-insensitive DOI (two PostgREST queries merged in JS, because PostgREST cannot filter on `lower(doi)`). PMID and DOI pointing at different rows is a 409 with zero writes.
- Absent: a plain insert (no merge-upsert) with `synced_to_vault = true`. Present: a PATCH of exactly `{ synced_to_vault: true }`. It never touches `status`, `selected_date`, `full_summary` or `vault_imported`. A merge-upsert on re-save once reset those fields, which is why the old `/api/feedback` route is gone.
- The unique indexes on `paper_id`, `pmid` and `lower(doi)` serialize a double click: the loser gets 23505/409 and re-resolves instead of retrying.
- One `save_events` row per click, de-duplicated by `op_id`. An event failure never changes the response.

`synced_to_vault` is a queue flag for a vault importer of your own: a nightly script that reads rows with `synced_to_vault = true` and `vault_imported` not true, adds each paper to your vault (for example with `vault-pipeline/scripts/add-paper.py`), and sets `vault_imported = true` once the file exists. This repo does not ship that importer. The site never writes `vault_imported`.

### Topic suggestion card

The pipeline's monthly `interest-drift.js` writes `topic_suggestions` rows ("You've added N papers on X that no search covers. Add a weekly search?" or "No saves on X across E reviewed papers. Move it to lower priority?"). For an admin, `app.js` fetches `/api/topic-suggestions` (401 for everyone else, so the public never sees the card) and renders it through `lib/topic-card.js` with every string escaped. Decisions go to `/api/topic-decision` as one conditional PATCH on `status=pending` and the draft hash:

| Button | Status |
|---|---|
| Add / Fade | `accepted`, applied by the pipeline's next weekly run (Step 0) |
| Not now | `snoozed` for 90 days |
| Keep | `snoozed` for 180 days |
| Never / Never ask | `never` |

A repeat click returns 200 with the row; a stale tab (the row moved on) gets 409 with the authoritative row. No merge-upsert, so a stale tab can never move `applied` back or revive `never`.

### PostgREST's 1,000-row cap

PostgREST returns at most 1,000 rows per request, silently. `app.js` excludes dismissed weeks in the query itself (`or=(batch.is.null,batch.not.in.(...))`; the `is.null` branch matters because `NULL NOT IN (...)` is NULL) and pages with `Range` headers, sorted with `paper_id` as a tiebreaker so rows cannot repeat or vanish across pages. `/api/library-state` pages the same way. Before this, a table past 1,000 rows lost the low-scoring tail of every week without an error.

### Sanitization and escaping

Every pipeline-written string is escaped before rendering; enum-like fields (the keyword `relevance`) are allowlisted before use as a class name. `lib/sanitize.js` is a strict allowlist sanitizer for `full_text_summary` HTML (UMD: CommonJS for tests, browser global for `library.js`): a single tokenizing pass where every `<` that is not part of an allowed tag (`<h4>`, `<p>`, `<ul>`, `<li>`; attributes stripped) becomes `&lt;`, so unfinished tags and nested reassembly (`<<img>img ...>`) are both inert.

## Admin auth

`/api/login` sets two cookies: `digest-auth` (HttpOnly, checked by the API) and `digest-admin` (readable by JS, for UI state only). Every page reloads after login or logout so admin-only data is refetched. The token is an HMAC of the password with no expiry: logout clears cookies but does not revoke a copied token, and changing `DIGEST_ADMIN_PASSWORD` revokes everything. Put a rate limit on `/api/login` at your CDN or proxy if the site is public.

## Tests

```bash
npm test   # node --test api/_lib/*.test.js api/*.test.js lib/*.test.js
```

No network, no dependencies. Route tests stub `https.request` (`api/_lib/test-helpers.js`) and cover: new save, repeat save on queued and imported rows, DOI-only papers, PMID-keyed vs DOI-slug rows, PMID/DOI ambiguity (409, zero writes), concurrent double click, event failure, 401 without the cookie, library-state paging, dismiss-batch, the 410 routes, the topic-suggestions GET and the topic-decision state machine (idempotent repeat, 409 on conflict, env scoping). Plus `auth.js`, `supabase.js` filter encoding, the sanitizer (including XSS evasion and a property check), and the topic card markup.

## Design notes

The implementation lives in `style.css` (no Tailwind). Newsreader serif for the hero title and paper titles, Inter for everything else; slate/zinc neutrals with warm oatmeal accents; flat layout with ghost-border dividers, max width 960px; blue Relevance and purple Surprise pills. Admin-only elements carry `.admin-only` and appear under `body.admin-mode`.

If a CDN in front of Vercel caches `.js`/`.css` longer than the `max-age=0, must-revalidate` header in `vercel.json`, bump the `?v=` query on the script and style URLs in the HTML files when a change must reach browsers immediately.

## Customization

- **Display cutoff:** `DISPLAY_CUTOFF = 4.5` in `app.js` (LLM relevance). The pipeline stores everything at 3.0 and above.
- **Home page window:** 90 days, in `library.js`.
- **Grant filters:** built from the search labels in `pipeline/config/grants-config.json`.
- **Color tokens:** top of `style.css`.
