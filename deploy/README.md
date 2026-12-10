# Running the drawing app on a company server

The app runs on our server; the public page on GitHub Pages (`docs/index.html`) shows it inside the page.
GitHub Pages can only serve fixed files, so it can't run the app itself.

```
visitor ──> GitHub Pages page ──(embedded)──> https://drawings.<our domain>  ──> this server: Caddy ──> app container
```

## What the server needs

- Linux (Ubuntu 22.04+ or similar) with [Docker Engine and the compose plugin](https://docs.docker.com/engine/install/).
- 2 or more CPU cores, 4 GB RAM or more (8 GB for large assemblies), 10 GB disk.
- Ports 80 and 443 open to the internet (80 is needed for the HTTPS certificate).
- A domain name for the app, such as `drawings.ourcompany.com`, with a DNS **A record** pointing at the server's
  public IP address.

## Install

```sh
git clone https://github.com/NectroGT/step2drawing.git
cd step2drawing/deploy
cp .env.example .env
nano .env                     # set DOMAIN=drawings.ourcompany.com
docker compose up -d --build  # first build takes about 5 minutes
```

Open `https://drawings.ourcompany.com`. Caddy gets the HTTPS certificate from Let's Encrypt on first visit and
renews it by itself.

Then point the GitHub Pages page at it: in `docs/index.html` change the line

```html
<meta name="s2d-app-url" content="https://drawings.example.com">
```

to the app's address, commit and push. In the repository's **Settings → Pages**, set *Source* to
*Deploy from a branch*, branch `main`, folder `/docs`. The page appears at `https://nectrogt.github.io/step2drawing/`.

## Update to a new version

```sh
cd step2drawing && git pull && cd deploy && docker compose up -d --build
```

## Day to day

| Task | Command (in `deploy/`) |
|---|---|
| See if it's running | `docker compose ps` |
| Read the log | `docker compose logs -f app` |
| Restart | `docker compose restart app` |
| Stop | `docker compose down` (saved corrections are kept) |

**Corrections people send** from the site are kept in the `s2d-data` Docker volume, at `/data/feedback` inside the
container. They contain the uploaded part geometry, so treat them as confidential. To copy them out for
retraining:

```sh
docker compose cp app:/data/feedback ./feedback-backup
```

**Uploaded files** are deleted after about 6 hours. Files over 50 MB are refused.

## Without a domain (inside the office network only)

Skip Caddy and run the app container alone; colleagues open `http://<server address>:7860`:

```sh
docker build -t step2drawing ..
docker run -d --restart unless-stopped -p 7860:7860 -v s2d-data:/data --name step2drawing step2drawing
```
