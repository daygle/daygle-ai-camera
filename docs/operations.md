# Operations Guide

This guide summarizes the admin pages and operational checks that help keep Daygle AI Camera healthy after installation.

## Liveness monitoring (/healthz)

Daygle exposes an unauthenticated liveness endpoint at `GET /healthz` for
systemd timers, uptime monitors, and the Docker HEALTHCHECK. It answers with
`200 {"status": "ok", ...}` while the HTTP server is accepting requests and
deliberately exposes no camera names, stream configuration, or detector
state - that belongs to the authenticated `/api/status` and the dashboard.

Example checks:

```bash
curl -fsS http://127.0.0.1:8080/healthz
```

systemd watchdog-style probe (via a timer or an external monitor):

```yaml
# Example Uptime-Kuma / generic HTTP monitor settings
# URL: http://<server>:8080/healthz
# Accepted status: 200
```

The Docker image ships a `HEALTHCHECK` that probes this endpoint every 30
seconds, so `docker ps` reports `healthy` / `unhealthy` based on it.

## Camera health

Use **Cameras** (`/cameras`) to review each configured camera and the camera health summary. The health endpoint tracks online and offline state so administrators can quickly identify streams that need attention.

Use the camera connection test before saving a new stream URL or ONVIF configuration. The test reports the detected video codec and checks whether the installed FFmpeg advertises the matching decoder. If a camera supports PTZ, enable PTZ in the camera editor and verify the protocol, port, address, and speed before sending movement commands. See `docs/ptz.md` for auto-tracking.

### H.264, H.265, and H.265+ streams

Daygle accepts H.264/AVC and H.265/HEVC RTSP streams. Camera-vendor H.265+ streams are handled as HEVC when FFmpeg can decode the resulting bitstream; H.265+ is not a separate codec standard. The shared recording workers stream-copy the camera codec into prebuffer and continuous-recording segments, while browser playback creates an H.264 sidecar for HEVC recordings because HEVC support in browsers is inconsistent.

What happens to an H.265/H.265+ recording:

- **Files stay H.265** (stream-copied, no quality loss), tagged `hvc1` so they also play on iPhone, iPad and Mac (QuickTime). ffmpeg's default `hev1` tag is refused by Apple players. Recordings made before this change keep the `hev1` tag.
- **Browser playback** uses an H.264 copy (`<name>.h264-audio.mp4`). An **event clip** gets it in the background right after it is saved (one clip at a time, at low priority), so opening it is instant; a **continuous chunk** is converted the first time it is played. Only one conversion runs per clip, however many requests arrive for it.
- **GPU conversion:** when **Video Decoding** uses the GPU and this ffmpeg has the NVIDIA encoder (`h264_nvenc`), the H.264 copy is made on the GPU; otherwise, or if that fails, with libx264 on the CPU.
- A failed conversion is retried after 30 minutes rather than on every play.

For reliable AI detection, use the H.264 detection/ingest stream and reserve H.265 or H.265+ for the main/recording stream. If the connection test reports that FFmpeg lacks the HEVC decoder, update the FFmpeg package or choose standard H.265/H.264 output on the camera. A proprietary H.265+ bitstream that FFmpeg cannot decode cannot be made compatible by the application.

### One connection per camera

Each camera has one ffmpeg ingest process holding a single RTSP connection. It fans out to every consumer:

| Output | Used by |
|---|---|
| Rolling 4-second video segments (stream copy) | Event clips (pre-roll) |
| Decoded frames (`latest.jpg`, *Detection Frame Rate* per second) | Motion, object and face detection; live snapshots; AI descriptions |
| 1-second 16 kHz audio segments | Sound detection |
| Continuous-recording chunks (stream copy), only while continuous recording is on | Continuous recordings |

An event clip is assembled once its post-event time is over **and** the segment holding its last seconds is finished, so it appears a few seconds later than it ends (up to 20 seconds on a camera that rarely sends keyframes). A clip that spans a change of camera stream, such as SUB to MAIN, keeps only the footage from the stream the event was seen on, because one file cannot hold both.

Continuous recording used to open a second connection per camera; it now rides the same ingest. Switching it on or off, or changing the chunk length, reconnects the ingest once. A camera without a running ingest still falls back to a dedicated recorder.

### Video decoding on the GPU

Decoding the camera stream for detection is usually the largest CPU cost: H.264/H.265 cannot skip frames, so the whole stream is decoded even though only a few frames a second are kept. **Settings → Detection & Live → Video Decoding** chooses where:

- **Auto** (default): the NVIDIA GPU's video decoder (NVDEC) when an NVIDIA card is present and `ffmpeg -hwaccels` lists `cuda`; otherwise the CPU.
- **GPU**: NVDEC whenever ffmpeg supports it.
- **CPU**: always the CPU.

NVDEC is separate from the CUDA cores that run detection and the AI model, so it does not slow them down; each decoding camera uses some GPU memory. Only the detection frames are decoded: recordings, pre-roll and audio are stream-copied either way. If GPU decoding fails for a camera (driver, codec or an ffmpeg build without working CUDA), that camera switches to the CPU on its own and the Camera Log records an `ingest_gpu_decode_fallback` entry. **Admin → System → Health** shows which decoder each camera is using. Changing the setting reconnects each camera once.

## Camera log

Use **Camera Log** (`/camera-log`) to investigate operational issues. The event-type filter is grouped the same way as the list below:

- **Connectivity** - `camera_offline` and `camera_online` transitions, plus `ingest_restart` (the stream ended or went silent and the ingest is reconnecting; at most one entry a minute while a camera stays away), `ingest_audio_disabled` (the stream has no audio track, so ingest switched to video-only until the camera offers one) and `ingest_gpu_decode_fallback` (GPU decoding failed, so the camera now decodes on the CPU). A camera switched off on the Cameras page is not checked: its stream, recording and sound detection stop, and it sends no offline or online notices.
- **Detection** - `detection_backoff` and `detection_recovered` events.
- **Recording** - `capture_failed`, `capture_finalize_failed` (the clip was saved, but a follow-up step such as storing its timing failed), `audio_mux_disk_full`, and the `prebuffer_fallback`, `prebuffer_partial`, `prebuffer_short_preroll` and `prebuffer_restart` pre-event buffer events, and `recording_gap` (the stream dropped out during an event clip, see [Camera dropouts](#camera-dropouts)). A `prebuffer_short_preroll` warning means an event clip captured less pre-event footage than configured because the rolling buffer had not filled yet (common right after saving recording settings, a camera reconnect, or the camera first coming online); it recovers on its own once the buffer refills. A `prebuffer_partial` warning means the buffer rendered less playable video than its window (sparse keyframes or a corrupt stream) and the partial footage was saved.
  - An `audio_mux_disk_full` warning means an event clip was saved **without audio** because the audio mux hit `No space left on device`. The video is always kept. The usual cause is a genuinely full (or inode-exhausted) recordings filesystem - free up space and future clips get sound again. Check the diagnostic's `free_bytes`/`free_inodes` and `write_probe` details: if they show ample space and a live write that *succeeded*, the `-28` came from inside ffmpeg rather than the disk, and the `stderr_origin` field names the originating error. The audio is now assembled into a single track before muxing (rather than one delayed ffmpeg input per second), which removes the large filtergraph that previously provoked spurious end-of-stream `-28` errors on healthy disks. While the disk stays full the diagnostic is emitted at most once per camera per 30 minutes.
- **PTZ** - `ptz_track_acquired`, `ptz_track_switched`, `ptz_track_lost`, `ptz_move_failed` and `ptz_no_home_preset` auto-tracking events.

AI activity (verification, descriptions, tag alerts, relabels, AI search, face capture, and AI model startup/install diagnostics) is recorded separately on **AI Log** (`/ai-log`), grouped as Verification, Descriptions, Tag Alerts, Relabel & Search, Faces, and Models & Startup. Everything else the service prints goes to **Application Log** (`/application-log`, the systemd journal), and user actions to **Audit Log**.

Filter by camera ID, event type, or severity when investigating a specific stream. The newest diagnostic events are listed first.

## Settings layout

**Settings** (`/settings`) is organised into five tabs:

- **Detection & Live** - live refresh rates, detection interval, background detection, and (under *Advanced Motion Engine*) the motion engine settings documented in [motion-detection.md](motion-detection.md).
- **Recording** - event clip timing (pre/post-event, keep-recording-after-motion, max clip length), retention/auto-purge, and storage directories. Retention purges expired recording media and removes events whose associated media is no longer retained. The storage limit only removes recordings whose files it can read, so an unmounted recordings drive does not cost you its recordings; the log warns that their files cannot be read. The age limit still applies to them.
- **Zones** - draw zones directly in the zone editor with **Draw polygon** or **Full Frame**, use the per-zone **Shape** control to convert areas between full frame and polygon, manage zone rules, and use the per-zone visibility controls to show or hide overlays while configuring the scene.
- **Notifications** - push (ntfy), camera offline alerts, and email (SMTP) delivery, each with a test action.
  Detection alert pushes carry a `daygle-event-<id>` ntfy tag naming the triggering event; the Android app uses it to open that event when the notification is tapped.
  Email and push recipients are picked from users, on the **Alerts** page per alert and here for camera offline alerts. Email goes to each chosen user's current email address. Push goes to each chosen user's own ntfy topic, set as **Push Topic** on their **Profile** (or by an admin on **Users**). An alert with no push recipients ticked goes to the shared topic set here. One whose chosen users are all deactivated, deleted or without a topic sends no push. The Android app subscribes to both the shared topic and the signed-in user's own topic.
  An alert or camera offline notice that cannot be sent, because the internet, the mail server or ntfy is down or asks Daygle to try later, is kept and retried for up to a day, for just the people who did not get it. **Undelivered Alerts** lists what is waiting. Alerts still being checked or sent when Daygle stops are finished after it starts again; one that was half sent at that moment can arrive twice. A failure that waiting does not fix, such as a rejected password or an address that does not exist, is only written to the log. A rule's notify window goes by when the alert was raised, so one from the last minute is still sent if the AI check finishes after it.
- **System** - software updates, Cloudflare Tunnel, database backup/restore, login security, and the Danger Zone. Software Updates appears above Cloudflare Tunnel; the tunnel card shows whether the service is running, stopped, unconfigured, or needs attention.

## Cloudflare Tunnel

Open **Settings → Network & Access → Cloudflare Tunnel** to manage the optional built-in `cloudflared` connector. Paste a token from Cloudflare Zero Trust and save it; the token field is cleared after saving and the **Saved securely** indicator confirms that a token is present without exposing it. The card also shows the connector state and provides **Start Tunnel**, **Stop Tunnel**, and **Restart Tunnel** actions. LAN serving is on by default: the app keeps the configured bind host (typically `0.0.0.0`) even while the tunnel runs, so LAN clients and the tunnel coexist. Disable **Serve LAN While Tunnel Is Active** on the **LAN & Proxy Access** card (or set `server.tunnel_loopback_only: true` in `config.yaml`) to bind to `127.0.0.1` so the tunnel is the only ingress; the change applies on restart. The same card holds **Trusted Proxy IPs**, where you add any reverse proxy in front of Daygle (e.g. an OPNsense HAProxy) whose `X-Forwarded-For` / `X-Forwarded-Proto` headers should be honored. That list is also applied to the web server's forwarded-header handling at startup, so restart Daygle after changing it.

**A reverse proxy that rewrites `Host` must send `X-Forwarded-Host`, and its address must be in Trusted Proxy IPs.** Daygle rebuilds the externally visible origin from the forwarded headers to enforce same-origin on state-changing requests, so a proxy that replaces `Host` with its backend address (nginx's default `proxy_set_header Host $proxy_host` does this, as do many TLS-terminating load balancers) leaves the app comparing the browser's origin against the internal one. The result is `403 Origin check failed: ... does not match request ...` on every dashboard POST, PUT and DELETE - including the connector update check. Set `X-Forwarded-Host` to the external hostname (first entry when it is a comma-separated chain) alongside `X-Forwarded-For` and `X-Forwarded-Proto`, and add the proxy's address to **Trusted Proxy IPs** so the app trusts those headers; untrusted peers cannot influence the comparison.

**Scripts added by a proxy do not run.** Every page is sent with a Content-Security-Policy that allows only the dashboard's own scripts, so anything a proxy or Cloudflare injects into the pages (Web Analytics, Rocket Loader and similar) is blocked by the browser. The dashboard itself does not need them; switch the feature off for this hostname to keep the browser console quiet.

A token saved through the UI is stored in a protected file next to the SQLite database, while SQLite and the status API contain only non-secret metadata. A token supplied through `DAYGLE_CLOUDFLARED_TOKEN` or bootstrap configuration is labelled as externally configured and is not necessarily stored in that file.

**The connector is supervised.** Daygle starts `cloudflared` with `--no-autoupdate` and runs a supervisor thread that restarts it if it exits, so a connector that dies no longer leaves Cloudflare reporting error 1033 until someone notices. The supervisor never overrides an explicit **Stop Tunnel**, and repeated restart failures back off (5s doubling up to 5 minutes) rather than spinning, so an expired token or a missing binary surfaces in the status card instead of looping. `cloudflared`'s own output is written to `data/logs/app.log` with the tunnel token redacted, along with a `cloudflared exited with status N` line giving the exit code; a small non-zero status is a deliberate self-update exit, while a negative value is a signal death such as an OOM kill.

**Updating the connector.** Daygle pins the `cloudflared` release instead of letting Cloudflare update it: `scripts/install_cloudflared.sh` carries one version plus the SHA-256 digest for each supported architecture (amd64, arm64), verifies the download against that digest, and leaves an install that already reports the pinned version untouched. That script runs as part of a normal application update - **Settings → Maintenance → Software Updates → Apply Update**, or `./scripts/update.sh` from a shell - so the connector moves to the newly pinned release when Daygle itself is updated. The updater installs it system-wide at `/usr/local/bin/cloudflared` when it has root or passwordless sudo, and otherwise into the application virtual environment (`.venv/bin/cloudflared`). A host whose `cloudflared` comes from anywhere else (a distribution package, a container image, `DAYGLE_CLOUDFLARED_BINARY`, or `cloudflare_tunnel.binary` in `config.yaml`) is not modified by the updater and has to be updated by whoever supplies it.

**Updating only the connector.** Admins can move `cloudflared` without updating Daygle, from the **Connector Version** section of the same card. Opening the **Network & Access** tab checks for a newer release by itself when the last check is more than six hours old (ten minutes after a check that failed), as long as `cloudflared` is installed; **Check Connector Updates** checks straight away. A check asks GitHub for the newest stable release and reads the SHA-256 digest GitHub publishes for this host's asset; **Update Connector** runs the same installer with `DAYGLE_CLOUDFLARED_VERSION` and `DAYGLE_CLOUDFLARED_SHA256`, so the download is verified exactly as it is during an application update. The version and digest come from the server's own release lookup - never from the browser - and the card shows the installed version, the newest release, and the installer's output. A check that fails clears the release found by the previous one, so the card never advertises an update it can no longer verify. The action is refused on a host that is not Linux (the installer ships only `cloudflared-linux-*` builds), in a container, on an architecture with no published cloudflared build, when the release publishes no digest, or when `/usr/local/bin/cloudflared` cannot be written (run Daygle as root or grant it passwordless sudo for that path); without root or sudo it installs into `.venv/bin/cloudflared` only when no system-wide `cloudflared` is on `PATH`, because a `PATH` copy is what the connector would start. A connector-only update can install a release newer than the one the repository pins; the installer then leaves that binary alone, so a later application update does not downgrade it. Reinstalling the pinned release takes an explicit `DAYGLE_CLOUDFLARED_FORCE_UPDATE=1`, and bumping the pin is how the repository moves onto the newer release.

**A new binary takes effect only after the connector restarts.** A running connector keeps the executable it was started with, so **Update Connector** restarts the tunnel itself when it was running, and an application update restarts the whole service. If a connector restart fails, the card says so - use **Restart Tunnel** on the same card (or **Stop Tunnel** followed by **Start Tunnel**). Because the app resolves the binary from `config.yaml` / `DAYGLE_CLOUDFLARED_BINARY` first, then `cloudflared` on `PATH`, and only then the virtual environment, a stale system-wide copy shadows a virtual-environment install. To re-run the installer against a version that already matches, set `DAYGLE_CLOUDFLARED_FORCE_UPDATE=1`; to move to a release other than the pinned one, set `DAYGLE_CLOUDFLARED_VERSION` together with `DAYGLE_CLOUDFLARED_SHA256` - the script refuses a version override without an explicit digest, so a custom release is never installed unverified.

For headless deployments, prefer a protected systemd environment/drop-in for `DAYGLE_CLOUDFLARED_TOKEN`. The environment token takes precedence over a token saved in the UI. See the [README Cloudflare Tunnel section](../README.md#remote-access-with-cloudflare-tunnel) for Cloudflare Zero Trust and Access setup.

## Offline camera alerts

Open **Settings → Notifications → Camera Offline Notifications** to configure offline alert behavior. Offline alerts are useful when cameras are deployed remotely or when recordings are expected to be continuous. They can be delivered over both email and push channels, and the offline delay avoids alerts from brief connection blips.

A camera counts as offline about 30 to 90 seconds after its last picture, also while Daygle keeps reconnecting to it, and as back online when a picture arrives. The offline delay starts from there. One camera that does not answer does not hold up detection or the dashboard for the others.

## Camera dropouts

When a camera's stream ends, Daygle reconnects after 1 to 10 seconds, for as long as the camera is away (up to 30 seconds between tries while the camera refuses the login). A stream that stays connected but sends nothing for 10 seconds counts as ended. Object detection carries on as soon as the first new picture arrives, and never uses a picture twice.

An event clip that spans a dropout keeps its real length: the picture stands still while the stream was away, and the sound, detection boxes and times after it stay right. A continuous recording is closed at the dropout and a new one starts when the stream is back.

## Clock changes

If the system clock is set back while Daygle is running, it logs a warning and reconnects the cameras, and detection carries on within a few seconds. An event clip that is being recorded at that moment ends early.

## Application log

Open **Application Log** (`/application-log`) to follow the service journal in the browser. The viewer filters benign noise such as successful access requests and repeated sound detection notifications so the displayed entries stay focused on warnings, errors, and administrative events.

## Audit log

Open **Audit Log** (`/audit`) to review admin actions, including user creation, settings changes, login events, and system updates. The audit log is append-only and preserves a tamper-evident record of administrative activity. Sign-in attempts that are blocked for coming too fast are listed once per minute for each address.

**Sign-in lockout.** Too many wrong passwords (**Settings → Network & Access → Login Security**) lock the account for the set number of minutes. Trying again while it is locked does not make the lock last longer. An address the account signed in from in the last 90 days is not affected by wrong passwords typed elsewhere, so a stranger cannot lock you out at home; that address still has its own limit on wrong passwords. Behind a reverse proxy this needs the proxy's address in **Trusted Proxy IPs**, otherwise every visitor appears to come from the proxy.

## Events and recordings

**When the drive fills up.** With Auto Purge on, retention also keeps a little of the recordings drive free: 5% of it, at most 2 GB. When less is left, it deletes the oldest recordings on that drive, even below **Max Storage** and **Retention Days**, and logs a warning. Saved recordings and those of the last ten minutes are kept. Set **Max Storage** below the size of the drive to stay in control of what is deleted. Saved recordings count towards **Max Storage**: if they alone are over it, every other recording is deleted after ten minutes, and the log warns about it.

**Moving recordings to another folder or drive.** Changing **Recordings Directory** does not move existing files. Copy the whole recordings folder to the new place, then change the setting. Recordings are matched by file name, so ones you copy later are found too, within about 15 minutes. Until then they stay listed but do not play, and **Retention Days** still applies to them. Files left in the old folder are not deleted for you. The setting only takes folders inside or next to the data directory. To use another drive, mount it there, or make the recordings folder a symbolic link to it. Snapshots are not matched this way: ones taken before **Snapshots Directory** was changed no longer show.

Use **Events** (`/events`) as the single activity feed for object, motion, and sound detections. Filter by event type and time range. Alerted events show a notification badge; when available, **Snapshot** opens an annotated still image and **Recording** opens the linked clip. The recording retention/auto-purge policy removes expired recording media and events that are no longer backed by retained media; a frameless sound event is removed when it ages out as well.

A single scene can produce multiple event rows in one recording. Use **Recordings** (`/recordings`) for clip search, playback, download, and deletion, or **Recordings Timeline** (`/recordings/timeline`) to view clips across a day. The inline player can show object overlays and detection details.

### Detection Log

Under a recording's details, **Detection Log** lists every detection check the live monitor ran during the clip (about two per second while something is happening):

- **Kept**: a detection that counted, with how it was classified, for example *moving (mask)*, *still (displacement 0.004)* or *camera moving* (a PTZ camera panning), plus its tracker id and how many checks it has been seen for.
- **Dropped**: a detection a check threw away, with its score and the reason, for example *Below the person rule minimum (0.65)*, *Judged still (displacement); car is set to Moving Only*, *Below threshold (0.42 < 0.50); Second Look zoomed in and scored 0.47*, *Camera moving: only objects set to Moving & Still count*, *Outside the zones watching person*, *Not confirmed yet*. Each dropped entry starts with its tracker id and how many checks it has been seen for, so a parked car dropped on every check reads as that same car (*#176 · seen 886x · Judged still…*).
- **PTZ** (cameras with auto-tracking): what auto-tracking decided on that check: which object it is following (*Following Person #12*, *(was #9)* when it switched to a different track), how far off centre it was (*x +0.22 y −0.03*: x is right of centre, y below it; the dead zone is the range it leaves alone), and what it did: *moved right for 0.8s*, *centred*, *waiting for the picture to settle after the last move*, *target not seen this check; holding still*, *Lost the Person*. Use it when a followed object ends up off centre.
- **Nothing seen**: runs of checks where the detector found nothing at all.

Only objects the camera watches are listed (a label with an enabled zone rule, or in the camera's or a zone's label list; a camera with none of these watches everything). The detector also recognises things like benches, potted plants and chairs; those never appear in the log.

On playback, a box seen on only one check (a fast car crossing the frame) stays up until the next check, at most a second, so it is visible rather than drawn on no frame at all.

**Export Detection Log** saves the whole log as a text file, with where each box was in the picture.

Tap a time to jump the video there. **Show dropped boxes on the video** draws the dropped detections as dashed red boxes labelled with their score and tracker id (*Car 77% · #176 · Dropped*), so you can see where a missed object was and match it to its log rows. Use it when an object you can see in the footage got no box: the log says whether the detector never saw it, or saw it and which setting removed it. Faint detections are logged too: the detector is asked down to 20% confidence, and anything under the camera's real minimum (its lowest rule minimum, or Second Look's floor when that is on) is split off before any alert or recording logic and logged as *Below the detection minimum (0.32 < 0.50)*. Only labels and zones the camera watches are logged, at most the 5 strongest per check, so foliage does not flood the log. *Nothing seen* therefore means the detector found nothing above 20%.

## Recordings timeline

Use **Recordings Timeline** (`/recordings/timeline`) to view clip segments in a day-style timeline. Click a segment to play the associated recording directly from the dashboard.

## YAMNet TFLite status

Open **Models → Sound Model** (`/models/sound`) to confirm whether the sound detection backend is available and the YAMNet assets have been downloaded. If the TensorFlow Lite runtime or model files are missing, the page reports the issue.

## Logs and backups

- Application logs are written to `data/logs/app.log` with rotation.
- SQLite backups can be downloaded from **Settings → Maintenance → Database Backup & Restore → Download Database Backup**.
- **Download Full Backup** in the same section produces a zip with the database, recordings, snapshots, legacy event artifacts, and installed model assets. The database-only backup does **not** contain media; use the full backup when you need a portable recovery bundle. The zip is built on the data drive first and is about as large as everything in it, so a full backup is refused when the drive does not have that much room. There is no limit on the size of the library.
- Restores accept either a previously downloaded `.sqlite` database backup or a `.zip` full backup. Full restores validate the archive, protect against traversal and symbolic links, remap media paths to the current storage directories, restore media/models, and create a full safety backup first. A restore that the drive has no room for is refused before anything changes.
- Safety backups are in the `backups` folder of the data directory (`pre-restore-…`, and `pre-update-…` from before an update) and are deleted after 14 days. Copy one elsewhere to keep it longer.
- A database-only restore forgets recordings made after that backup, but their files stay for 14 days too, unless the drive runs short of space. Restoring the safety backup within that time brings them back.
- Safety backups are on the same drive as everything else, so they do not help when that drive fails. Turn on [automatic backups](#automatic-backups) to another drive, or download a backup now and then and keep it on another computer.
- A backup never contains signed-in sessions, and restoring one signs everyone out. It does contain password hashes and the saved camera, email and push credentials, so keep the file somewhere private. Backups made by earlier versions also hold the sessions that were active at the time: delete old copies you no longer need.
- Configuration supplied through environment variables, external `config.yaml` files, protected secret files (including the Cloudflare Tunnel token), and external service credentials must be configured separately after recovery. These are intentionally not copied into a downloadable archive.

### Automatic backups

**Settings → Maintenance → Automatic Backups** saves a backup to another drive every day or every week, at the time you set.

1. Connect a USB drive, second disk or network share to the server and mount it under `/mnt`, `/media`, `/srv` or `/backup`. Add it to `/etc/fstab` with the `nofail` option, so it is mounted again after a restart and the server still starts without it.
2. Choose it under **Backup Drive**, set **Automatic Backups** to Enabled, and save.
3. Press **Back Up Now** once to check that it works.

- The list only shows drives that are mounted. One on the same disk as your settings cannot be chosen, nor, for a backup that includes recordings, one on the same disk as those.
- **Settings and History** is the database: users, cameras, rules, events and the list of recordings. **Everything, Including Recordings** makes the same zip as **Download Full Backup**, about as large as your whole library every time, so weekly suits it better. While it is being made, updates and restores have to wait.
- Files go in a `daygle-backups` folder on the drive, named `auto-daygle-…`. The newest ones are kept, as many as **Backups to Keep** says, and an old one is only deleted once its replacement is complete. Nothing else on the drive is touched.
- If the drive is unplugged, full or read-only, the card shows why, the people chosen under **Camera Offline Notifications** are told once, and it is tried again every hour. Nothing is ever written to the main disk instead.
- A FAT32 drive cannot hold a file over 4 GB. Use exFAT or ext4 for backups that include recordings.
- The files hold password hashes and saved camera, email and push credentials, so keep the drive somewhere private.
- With Docker, pass the drive through as a volume, for example `- /mnt/usb:/backup`, and choose `/backup`.
- To recover on a new disk or computer, install the application, then upload the newest file under **Database Backup & Restore**.

## Update checks

Admins can check for and apply application updates from **Settings → Maintenance → Software Updates**. The current version is shown at the top of the section. The updater saves a copy of the database, verifies the canonical repository origin, refreshes Python dependencies, checks that the new version loads, provisions `cloudflared`, and can migrate the systemd launcher to `python -m app.server`. Service installs schedule a restart after a successful browser-initiated update when permissions allow; otherwise restart the service manually. If an update fails, the previous version is put back and keeps running, and you can try again. An update waits for a running backup or restore, and the other way round. Updating the application also moves `cloudflared` to the pinned release and restarts the tunnel with it; the [Cloudflare Tunnel](#cloudflare-tunnel) card can update the connector alone, without an application update.

For manual service updates, run `./scripts/update.sh` from the configured application directory (the default is `/opt/daygle-ai-camera`), then restart `daygle-ai-camera` if it was not restarted automatically. The updater can install `cloudflared` system-wide or fall back to the application virtual environment for unprivileged GUI updates.

## Operating system updates

The in-app updater only updates the application. The underlying Debian host should be patched separately with `unattended-upgrades`, which installs security and point-release package updates on a daily schedule. Commands below assume a root shell.

```bash
apt-get update
apt-get install -y unattended-upgrades

tee /etc/apt/apt.conf.d/20auto-upgrades >/dev/null <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Download-Upgradeable-Packages "1";
APT::Periodic::Unattended-Upgrade "1";
// AutocleanInterval 7 = run `apt-get autoclean` weekly to trim the .deb cache.
APT::Periodic::AutocleanInterval "7";
EOF
```

Replace `/etc/apt/apt.conf.d/50unattended-upgrades` with a Debian-only origins pattern and conservative defaults:

```bash
tee /etc/apt/apt.conf.d/50unattended-upgrades >/dev/null <<'EOF'
// Debian archives only - third-party/vendor repos are never auto-upgraded.
Unattended-Upgrade::Origins-Pattern {
    "origin=Debian,codename=${distro_codename},label=Debian";
    "origin=Debian,codename=${distro_codename}-updates";
    "origin=Debian,codename=${distro_codename}-security,label=Debian-Security";
};

Unattended-Upgrade::Package-Blacklist {
};

// Email only when an upgrade fails ("always" and "on-change" are louder).
Unattended-Upgrade::Mail "root";
Unattended-Upgrade::MailReport "only-on-error";
Unattended-Upgrade::Remove-Unused-Kernel-Packages "true";
Unattended-Upgrade::Remove-New-Unused-Dependencies "true";
Unattended-Upgrade::Remove-Unused-Dependencies "false";
// Reboot automatically, but only when an update requires it, at this local time.
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "03:00";
// Reboot even if a user is logged in (default true; false skips the reboot).
Unattended-Upgrade::Automatic-Reboot-WithUsers "true";
Unattended-Upgrade::AutoFixInterruptedDpkg "true";
EOF
```

Validate with `unattended-upgrade --dry-run --debug`.

Packages that must never be auto-upgraded (on GPU boxes, the NVIDIA driver and the kernel - see [gpu-setup.md](gpu-setup.md) and [tesla-p4-gpu-setup.md](tesla-p4-gpu-setup.md)) are protected with `apt-mark hold`, which `unattended-upgrades` respects. A hold is stronger than a `Package-Blacklist` entry because it also blocks a manual `apt upgrade`.

### Email upgrade reports via msmtp

`Unattended-Upgrade::Mail` sends nothing unless the host can deliver mail. `msmtp` relays the report through your own SMTP server without a full MTA:

```bash
apt-get install -y --no-install-recommends msmtp msmtp-mta mailutils
```

Write `/etc/msmtprc` (mode `600`) with your server, credentials, and envelope sender (the `example.com` values below are placeholders):

```bash
tee /etc/msmtprc >/dev/null <<'EOF'
defaults
auth           on
tls            on
tls_starttls   on
tls_trust_file /etc/ssl/certs/ca-certificates.crt
logfile        /var/log/msmtp.log

account        relay
host           mail.example.com
port           587
from           notifications@example.com
user           notifications@example.com
password       REPLACE_WITH_PASSWORD_OR_APP_TOKEN

account default : relay
EOF

chmod 600 /etc/msmtprc
touch /var/log/msmtp.log && chmod 600 /var/log/msmtp.log
```

Adjust the TLS lines to the server: port 465 uses implicit TLS (`tls on`, `tls_starttls off`), a trusted-LAN relay uses `tls off`, and a self-signed certificate uses `tls_fingerprint <SHA256>`. Then set the visible `From:` header and point `unattended-upgrades` at the recipient:

```bash
sh -c 'echo "set from=notifications@example.com" > /etc/mail.rc'
sed -i 's|^Unattended-Upgrade::Mail "root";|Unattended-Upgrade::Mail "admin@example.com";|' /etc/apt/apt.conf.d/50unattended-upgrades
```

Test the relay directly (`--debug` prints the SMTP conversation), then through the `mailx` path that `unattended-upgrades` uses:

```bash
printf 'Subject: unattended-upgrades test\n\nThis is a test.\n' | msmtp --debug admin@example.com
printf 'mailx test body\n' | mailx -s 'mailx test' admin@example.com
```

`/var/log/msmtp.log` records every send.

## Memory tuning

The detector keeps model weights and frame buffers in RAM while ffmpeg streams
recording buffers, so the default Debian `vm.swappiness` of 60 can swap out warm
process memory under pressure, causing stutter or slower detection. Lower it so
the kernel prefers keeping running processes in RAM:

```bash
printf 'vm.swappiness=10\nvm.vfs_cache_pressure=50\n' > /etc/sysctl.d/99-swappiness.conf
sysctl --system
```

`vm.swappiness=10` swaps only under real memory pressure - avoid `0`, which can
starve swap and trigger the OOM killer instead. `vm.vfs_cache_pressure=50` keeps
the directory/inode cache slightly longer, which helps a filesystem that is
constantly creating recording files. Verify with
`cat /proc/sys/vm/swappiness` and `free -h`.

## Start Clean (Danger Zone)

**Settings → Maintenance → Danger Zone → Start Clean** deletes all **events, recordings, and alert history** so you can begin fresh. Settings, users, sessions, and alert rules are preserved. The action is irreversible and requires typing `START CLEAN` to confirm.
