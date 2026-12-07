"""finder-v3: the paced browser on contentrewards.com (join campaigns, read full briefs, submit post URLs, read
rejection reasons). COMPLIANCE invariants 14 (contentrewards.com only; never a password; stop on CAPTCHA, login prompt
or an unexpected page, never retry) and 15 (no join count limit; joins a random few minutes apart, actions spaced
out, one session at a time). Whop-hosted campaigns never touch the browser (Whop's terms, section 5, ban
automated access)."""
