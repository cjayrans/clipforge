"""finder-v3: the paced browser on contentrewards.com (join campaigns, read full briefs, submit post URLs, read
rejection reasons). COMPLIANCE invariants 14 (contentrewards.com only; never a password; stop on CAPTCHA, login prompt
or an unexpected page, never retry) and 15 (at most 1 join a night and 3 a week, actions spaced out, one session at a
time). Whop-hosted campaigns never touch the browser (Whop's terms, section 5, ban automated access)."""
