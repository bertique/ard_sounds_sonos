# ARD Sounds for Sonos

A personal **Sonos Music API (SMAPI)** service that makes ARD Sounds show up
in the Sonos app as a built-in music service. You can browse it, search it,
play it, and add items to Sonos Favorites and alarms. It runs on **Google
Cloud Run**. Proxmox and Home Assistant instructions are at the end.

```
Sonos app / speakers ──SOAP over HTTPS──▶ Sonos cloud ──▶ Cloud Run (this service) ──▶ ARD Sounds API
Sonos speaker ───────────── plays the MP3/AAC directly from ARD's CDN ─────────────────────────────┘
```

## How it relates to Music Assistant

This service reads the same catalogue as Music Assistant's **ARD Sounds**
provider. It uses the same ARD GraphQL API, the same queries, and the same
stream and image choices (taken from `music_assistant/providers/ard_audiothek`).
It does **not** route playback through Music Assistant, for two reasons:

* A Sonos music service hands the speaker a URL, and the speaker fetches the
  audio itself. Music Assistant only streams into its own player queues, so
  there is no MA URL a Sonos speaker could play on its own.
* Sonos sends SMAPI requests **from its cloud**. Exposing Music Assistant's API
  to the internet would expose your whole MA instance.

Music Assistant keeps working as before. This adds a second, native way in.

## What you get in the Sonos app

| Menu | Contents |
|---|---|
| **Live Radio** | All ~200 ARD live streams, A–Z (Bayern 1, NDR 2, WDR 5, SWR3, Deutschlandfunk, …) |
| **Kategorien** | ARD's editorial categories: Doku, Hörspiel, True Crime, Comedy, … → shows → episodes |
| **Sender** | By broadcaster: BR, HR, MDR, NDR, … → stations and their shows |
| Search | "Podcasts" (shows) and "Stations" |

Episodes are listed newest first, with the publish date in the title. Paging
uses ARD's own API, so a show with thousands of episodes loads page by page.

## 1. Deploy to Cloud Run from GitHub

Cloud Run gives you a public HTTPS address with a valid certificate, so you
don't need a tunnel or a domain. At Sonos's request volume it should stay
inside Cloud Run's free tier. The only likely cost is a few cents a month for
builds and image storage.

**Push the code.** Make this folder (`ard_sounds_sonos`) the root of a GitHub
repository, so the `Dockerfile` sits at the top level. The repository holds no
secrets, so it can be public or private. The path token lives only in Cloud
Run's settings.

**Connect it to Cloud Run.** In the Cloud Console, open the project that has
your other service:

1. **Cloud Run → Deploy container → Service**. Choose **Continuously deploy
   from a repository**, then **Set up with Cloud Build**.
2. Connect GitHub, then pick the repository and branch `^main$`. For the build
   type choose **Dockerfile**, with source location `/Dockerfile`.
3. Configure the service:
   * **Region:** e.g. `us-east1`
   * **Authentication:** **Allow public access** (unauthenticated)
   * **Container port:** `8080` (the default)
   * **Variables & secrets:** add `SMAPI_PATH_TOKEN` with a long random value.
     Generate one with
     `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
   * **Memory:** 256 MiB. **Maximum instances:** 2. Turn on **Startup CPU
     boost**.
4. Click **Create**. Every push to `main` now rebuilds and redeploys. The token
   and other settings carry over to each new revision.

**Check it.** Open `https://<service-url>/health`; it should return
`{"status": "ok"}`. Your SMAPI endpoint is
`https://<service-url>/<SMAPI_PATH_TOKEN>`
(`/smapi/<SMAPI_PATH_TOKEN>` works too). The Sonos portal allows at most **72
characters** for the endpoint. Use the short `…-ue.a.run.app` address that
Cloud Run also gives the service, and a 22-character token
(`secrets.token_urlsafe(16)`).

Notes:

* Public access is required, because Sonos can't send Google sign-in tokens.
  The random token in the path is what keeps strangers out; a request with a
  wrong token gets a 404. Treat the endpoint URL like a password, and change
  the variable if it ever leaks.
* The service scales to zero when idle. The first request after a quiet
  period takes a second or two longer, which Sonos tolerates. If browsing ever
  feels sluggish, set **Minimum instances** to 1. That keeps one instance
  warm, which costs a few dollars a month.
* **Logs:** Cloud Run → ard-sounds-sonos → Logs. To log every SOAP call, add
  the variable `LOG_LEVEL=debug`.
* Sonos's key-requirements page asks providers to allowlist Sonos's cloud IPs
  and not rate-limit them. Cloud Run doesn't rate-limit by default, so there's
  nothing to do.

<details>
<summary>Fallback: one-off deploy with gcloud (Cloud Shell or your PC)</summary>

Run these from a clone of the repo, in <https://shell.cloud.google.com> or
anywhere `gcloud` is signed in:

```bash
gcloud config set project <your-project-id>
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com
TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
gcloud run deploy ard-sounds-sonos --source . --region us-east1 \
  --allow-unauthenticated --set-env-vars SMAPI_PATH_TOKEN=$TOKEN \
  --memory 256Mi --cpu 1 --max-instances 2 --cpu-boost
echo "SMAPI endpoint: $(gcloud run services describe ard-sounds-sonos --region us-east1 --format='value(status.url)')/smapi/$TOKEN"
```

To update, run `gcloud run deploy ard-sounds-sonos --source . --region
us-east1` without `--set-env-vars`, so the token stays the same.
</details>

## 2. Register it in the Sonos Developer Portal (sandbox)

Follow <https://docs.sonos.com/docs/test-your-service>:

1. On the Dev Portal **Dashboard**, choose **+ New Content Integration**, then
   **Create Integration** under **Content Integration (Sandbox)**.
2. Fill in the fields:
   * **Service name:** e.g. `ARD Sounds`
   * **SMAPI endpoint:** `https://<service-url>/<SMAPI_PATH_TOKEN>` (72 characters max)
   * **Authentication method:** **Anonymous**
   * **Polling interval:** `3600`
   * **Presentation map:** upload `static/presentationmap.xml`, or point to
     `https://<your-run-url>/static/presentationmap.xml`. This file
     turns on the "Podcasts" and "Stations" search tabs.
   * **Logos / home page / description:** required for activation. Any image
     works, because only you will see it.
3. Under **Service Deployment Settings → Sonos IDs**, add the Sonos ID of
   each system you want to test on. Save.
4. Under **Service Configuration**, click **Refresh**, then **Send**. Changes
   take up to 10 minutes. Repeat Refresh and Send after every change.
5. In the Sonos app, open **Settings → Services & Voice → Add a Service** and
   pick your service.

If something fails, the portal's **Server Response** field shows the error.
Set `LOG_LEVEL=debug` to log every SOAP call.

## Tests

`tests/live_check.py` runs the service locally, walks every menu, does both
searches, plays an episode and a station, and checks the error cases. It
validates each SOAP response against the schema in Sonos's official WSDL:

```powershell
pip install -r requirements.txt lxml
python tests/live_check.py path\to\Sonos.wsdl
```

To check your deployed URL instead, add it as a second argument. The WSDL is
available from Sonos's developer docs. bonob ships a copy at
`src/Sonoswsdl-1.19.6-20231024.wsdl`.

## Known limits and risks

* **Sonos may remove sandbox integrations.** In August 2026 a user reported on
  the Sonos community forum that a self-hosted (Navidrome) sandbox
  integration worked for about a week and then disappeared. No Sonos staff
  member confirmed a policy, but it is worth knowing. The old
  `http://<speaker>:1400/customsd` route reportedly no longer works on S2.
* **No resume.** The service is anonymous, so there are no per-user resume
  points. Sonos still resumes within a session.
* **Live-radio metadata** shows the station and its programme service. It
  does not show the current song, unlike Music Assistant, which polls ARD's
  now-playing feed.
* ARD's GraphQL API is undocumented. If ARD changes it, the same change will
  break Music Assistant's provider, and the fix there will show what to change
  in `app/ard.py`.

## Other ways to run it

### Proxmox (LXC)

**Create a container.** Run this on the Proxmox host shell. It uses a
Debian 12 template and 256 MB of RAM, which is plenty. Use a free container ID
in place of `120`, and the template name that `pveam available` actually
lists.

```bash
pveam update
pveam available --section system | grep debian-12
pveam download local debian-12-standard_12.12-1_amd64.tar.zst
pct create 120 local:vztmpl/debian-12-standard_12.12-1_amd64.tar.zst \
  --hostname ard-sonos --cores 1 --memory 256 --swap 256 \
  --rootfs local-lvm:2 --net0 name=eth0,bridge=vmbr0,ip=dhcp \
  --unprivileged 1 --features nesting=1 --onboot 1
pct start 120
```

**Copy the project over.** On Windows, from the folder that contains
`ard_sounds_sonos`:

```powershell
tar -czf ard_sounds_sonos.tgz ard_sounds_sonos
```

```powershell
scp ard_sounds_sonos.tgz root@<proxmox-host>:/tmp/
```

**Install it inside the container.** Back on the Proxmox host:

```bash
pct push 120 /tmp/ard_sounds_sonos.tgz /root/ard_sounds_sonos.tgz
pct exec 120 -- bash -c "cd /root && tar xzf ard_sounds_sonos.tgz && bash ard_sounds_sonos/deploy/install.sh"
```

`deploy/install.sh` does the following:

* installs Python;
* copies the app to `/opt/ard_sounds_sonos`, in its own virtual environment;
* generates a secret path token in `/etc/ard-sounds-sonos.env`;
* starts the `ard-sounds-sonos` systemd service under an unprivileged user;
* prints your SMAPI path when done.

To update later, copy a new tarball and run the same two commands; the token
is kept. Useful commands inside the container (`pct enter 120`):

```bash
systemctl status ard-sounds-sonos
journalctl -u ard-sounds-sonos -f
cat /etc/ard-sounds-sonos.env      # token, port, log level (LOG_LEVEL=debug logs every SOAP call)
```

The path token in the URL is what keeps strangers out, because the endpoint is
public. A request with the wrong token gets a 404.

#### Public HTTPS for Proxmox

Sonos requires TLS, and its cloud makes the calls, so a LAN address won't
work. The simplest option is a **Cloudflare Tunnel** running in the same
container. You need a domain on Cloudflare.

1. In the Cloudflare dashboard, open **Zero Trust → Networks → Tunnels** and
   create a tunnel. Choose **Debian** and copy the token it shows.
2. Inside the container (`pct enter 120`):
   ```bash
   apt-get install -y curl
   mkdir -p --mode=0755 /usr/share/keyrings
   curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null
   echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' > /etc/apt/sources.list.d/cloudflared.list
   apt-get update && apt-get install -y cloudflared
   cloudflared service install <TUNNEL_TOKEN>
   ```
3. In the tunnel, add a **public hostname** such as `ard-sonos.yourdomain.com`
   with service `http://localhost:8099`.

Check it from anywhere: `https://ard-sonos.yourdomain.com/health` should
return `{"status": "ok"}`. Your SMAPI endpoint is
`https://ard-sonos.yourdomain.com/smapi/<path_token>`.

Any other reverse proxy with a valid certificate works too, such as Caddy or
Nginx Proxy Manager. Self-signed certificates do not. Sonos also says you
should allowlist its cloud IPv4 addresses and not rate-limit them; the list is
on <https://docs.sonos.com/docs/key-requirements>.

### Home Assistant add-on

Copy the `ard_sounds_sonos` folder to Home Assistant's `/addons` folder.
Install **ARD Sounds for Sonos** from **Settings → Add-ons → Add-on store →
⋮ → Check for updates → Local add-ons**. Set `path_token` on the
Configuration tab, then point your tunnel at `http://<HA-IP>:8099`.
