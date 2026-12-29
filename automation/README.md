# Maia automation

Posting and stats for Maia run here, through official APIs, without a browser.

- `queue.json`: the jobs. Claude's scheduled task writes it from the Social queue in the Ops tracker.
- `run.py`: runs the jobs (Pinterest pins, Gumroad checks and discount codes, Search Console sitemap, stats).
- `results.json`: what happened to each job. Final statuses (posted, skipped, ended, submitted) never run again.
- Stats never go into this public repository: each run appends a row to the private "Maia stats" Google Sheet in the owner's Drive (folder "Maia automation").
- `.github/workflows/maia-social.yml`: runs `run.py` when the queue changes, and on Mondays and Thursdays.
- `.github/workflows/pinterest-connect.yml`: the one-time Pinterest sign-in.

Secrets (Settings → Secrets and variables → Actions): `PINTEREST_APP_ID`, `PINTEREST_APP_SECRET`, `PINTEREST_REFRESH_TOKEN` (set by the Connect Pinterest workflow), `GUMROAD_TOKEN`, `GOOGLE_SA_JSON`, `GH_SECRETS_TOKEN`. Variable: `PINTEREST_ACCESS` = `standard` once Pinterest approves Standard access.

Not automatable through official APIs, so they stay manual: creating Gumroad products and replacing their files, Medium imports, Quora answers, and "Request indexing" in Search Console (a sitemap submission is used instead).
