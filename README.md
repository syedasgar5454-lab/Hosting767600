# Domain + Hosting Telegram Bot (v5)
Flow: extension chuno -> naam -> availability -> UPI/wallet payment -> domain register (ResellerClub) ->
user HTML/ZIP bhejta hai -> bot Netlify par deploy + domain jodta + DNS set karta -> site live.

Hosting backend (priority): WHM/cPanel (WHM_HOST+WHM_TOKEN, FTP upload) > Netlify (NETLIFY_TOKEN, static sites) > RC hosting (manual /deployed).

Netlify setup:
- NETLIFY_TOKEN env me daalo.
- DEFAULT_NS = ResellerClub ke default DNS nameservers (RC panel -> DNS), taaki bot DNS records (A @ -> 75.2.60.5, CNAME www) laga sake.
- /addplan me koi bhi plan banao (sirf naam/price ke liye), /bundleplan key.
- Sirf static sites (HTML/CSS/JS). PHP ke liye WHM chahiye.
