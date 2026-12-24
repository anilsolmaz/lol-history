# LoL History — Ecosystem Rules

- **Mandatory GitHub Push:** Every code, UI, or security change must be committed and pushed to GitHub (`https://github.com/anilsolmaz/lol-history`) — never leave unpushed live edits on `aws-anil`.
- **Demo & Showcase Sync Check:** After any meaningful UI, live lobby, multi-account tab, or stats update, check `C:\projects\anilsolmaz.com\demos\lolhistory\index.html` and `C:\projects\anilsolmaz.com\project-detail.js` (`lolhistory` entry). Update and deploy to `aws-anil:/var/www/anilsolmaz.com/` if worth reflecting.
- **Read-Only & Privacy Rule:** Keep the static demo 100% synthetic (no real Riot IDs, PUUIDs, or Riot API keys), zero live API calls, and strictly read-only (`data-demo-disabled` on add/check/refresh buttons).
