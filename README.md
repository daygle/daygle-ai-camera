# Daygle AI Camera

Daygle AI Camera is a self-hosted AI camera platform for Linux servers and local development. It provides a browser-based web UI for managing RTSP/ONVIF cameras, ONNX YOLO object detection, sound detection, event recordings, alerts, and audit logging.

## Features

- Multi-camera RTSP/ONVIF support with browser management and optional PTZ control
- PTZ auto-tracking: a PTZ camera can follow a chosen kind of object (a cat, a person), with optional zoom and return-to-home
- Object detection via ONNX YOLO models - YOLOv8, YOLO11, and NMS-free YOLO26 families in Nano through Extra Large sizes
- In-app model library that downloads and exports models at a chosen input resolution
- CPU and CUDA (NVIDIA GPU) inference with FP32, FP16, and INT8 precision options
- Sound detection using YAMNet TFLite
- Three-layer detection: pixel-diff motion gate, YOLO object detection, and per-zone motion rules
- Monitoring zones, motion and object rules, per-label confidence, and one event per object (no cooldowns)
- Per-object detection behavior: choose, per class, whether detections count for moving subjects, still subjects, or both (a parked car can be ignored while a passing one still alerts)
- Umbrella `animal` / `pet` group labels so one rule can match any related class (e.g. a cat misread as a dog at night)
- Per-rule object size and shape limits (min/max share of the frame, min/max width-to-height), so an oversized or wrongly shaped box never alerts
- Opt-in low-light / IR contrast enhancement of the detector's input, and an opt-in "second look" that re-checks near-miss detections on a zoomed, mirrored crop
- Optional temporal confirmation gate that requires an object to persist across several detection cycles before it alerts, suppressing single-frame false positives
- Continuous per-camera recording plus event clips with pre/post-event buffering
- Email alerts and ntfy-compatible push notifications, including camera offline and recovery alerts
- A single Events feed for object, motion, and sound detections, with alerted-event badges, linked recordings, and annotated snapshots
- Recording, timeline playback, retention, and manual purge
- User roles: `admin` and `viewer`. Viewers can watch every camera and clip, mark false positives and edit their own profile; everything else is admin only
- Audit log of admin actions, camera diagnostics, and an in-browser application log viewer
- Database backup / restore (database-only or full with media and model assets), automatic backups to another drive, and over-the-air updates
- Optional local vision model (alert verification, event descriptions, plain-English search), with one-click Ollama install and model downloads on the AI page
- Debian install script with a systemd service bundle
- Optional Docker / Docker Compose packaging (CPU image by default, Pascal/Tesla P4 GPU build supported)

## Documentation

- `docs/ai-detection.md` - ONNX object detection: models, precision, device, and advanced tuning
- `docs/face-recognition.md` - face recognition: embedding models, enrolment, matching, and privacy
- `docs/motion-detection.md` - motion detection, object rule tuning, and detection telemetry
- `docs/detection-architecture-audit.md` - Item 10 detection architecture re-audit and follow-up plan
- `docs/detection-benchmarking.md` - labeled detection benchmarks, post-pipeline tuning validation, and quality gates
- `docs/sound-detection.md` - sound detection, audio rules, and runtime setup
- `docs/ptz.md` - PTZ control, responsiveness, and auto-tracking
- `docs/ai-verification.md` - local vision model: alert verification, plain-English event descriptions and footage search
- `docs/false-positives.md` - AI-checked and user-marked false positives, and purging them
- `docs/ai-and-detector.md` - how the object detector and the AI model share verdicts, tags, insights and near-misses
- `docs/operations.md` - health, logs, backups, and service operation
- `demo/README.md` - a public demo server with sample footage, for Google Play app reviewers

## Requirements

- Python 3.11 or newer
- `pip`
- Modern web browser
- Optional: ONNX model for object detection
- Optional sound detection: RTSP audio-enabled cameras and TensorFlow Lite runtime (`ai-edge-litert` or `tflite-runtime`)

### Debian / Linux server deployment

- Debian or Debian-based Linux distribution
- `sudo` or root access for installation
- Network access for `apt` and `pip`
- Optional: reverse proxy or VPN for public exposure
- Optional remote access: `cloudflared` (installed by the Debian installer or updater)

## Installation

### Local development

1. Clone the repository:

   ```bash
   cd /opt/
   git clone https://github.com/daygle/daygle-ai-camera.git
   cd daygle-ai-camera
   ```

2. Create and activate a virtual environment:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

3. Install Python dependencies:

   ```bash
   ./scripts/install_python_deps.sh python requirements.txt
   pip install --no-cache-dir pytest
   ```

   The dependency helper defaults to `auto`: it selects `onnxruntime-gpu` only
   when `nvidia-smi -L` successfully enumerates an NVIDIA GPU. Override that
   choice explicitly when needed:

   ```bash
   DAYGLE_ONNXRUNTIME_VARIANT=cpu ./scripts/install_python_deps.sh python requirements.txt
   DAYGLE_ONNXRUNTIME_VARIANT=gpu ./scripts/install_python_deps.sh python requirements.txt
   ```

   The helper removes the opposite ONNX Runtime wheel before installing, so it
   is safe to switch an existing virtual environment between CPU and GPU.

   When a variant-specific lock is present, the helper installs from it with
   `--require-hashes` instead of resolving `requirements.txt` directly. The
   committed `requirements.cpu.lock.txt` is the reproducible CPU/Linux lock;
   GPU installs intentionally resolve the GPU ONNX Runtime requirement at
   install time and then use the separately pinned CUDA userspace file described
   in the Tesla P4 runbook. Regenerate the CPU lock after changing
   `requirements.txt` with:

   ```bash
   ./scripts/lock_python_deps.sh
   ```

   To regenerate a lock explicitly for a selected variant, use
   `DAYGLE_ONNXRUNTIME_VARIANT=cpu` or `DAYGLE_ONNXRUNTIME_VARIANT=gpu` with the
   same script. The generated GPU lock is local deployment output unless it is
   reviewed and committed for a specific supported GPU platform.

   `onnxslim` (the graph simplifier Ultralytics uses) is intentionally not part
   of the base server install. The model exporter detects it at runtime and
   exports with `simplify=False` when it is absent, so Ultralytics never tries
   to auto-install it. Install it only on hosts that need simplified ONNX
   exports:

   ```bash
   pip install --no-cache-dir onnxslim
   ```

4. Create the bootstrap config:

   ```bash
   cp config.example.yaml config.yaml
   ```

5. Start the application:

   ```bash
   DAYGLE_CONFIG=config.yaml python -m app.server
   ```

6. Open <http://127.0.0.1:8080/> and complete the first-run setup.

### Docker / Docker Compose

A container image is provided for deployments that prefer Docker over the
Debian service. The CPU variant is the default; a Pascal-compatible GPU build
(Tesla P4) is available via a build argument.

```bash
# CPU image
docker compose up -d --build

# or without compose
docker build -t daygle-ai-camera .
docker run -d --name daygle-ai-camera -p 8080:8080 \
  -v daygle-data:/data -v daygle-models:/app/models daygle-ai-camera

# GPU (Tesla P4 / Pascal) build
docker compose build --build-arg ORT_VARIANT=gpu
docker compose up -d
```

Notes:

- All runtime state (config.yaml, SQLite database, recordings, snapshots) lives
  in the `daygle-data` volume and downloaded models in `daygle-models`, so both
  survive container replacement.
- The image runs as a non-root user and uses the same `python -m app.server`
  entrypoint as the systemd service; `DAYGLE_CONFIG` points at
  `/data/config.yaml`.
- GPU builds additionally require the NVIDIA container toolkit and a
  host driver still supporting Pascal (sm_61); see
  [docs/tesla-p4-gpu-setup.md](docs/tesla-p4-gpu-setup.md) and uncomment the
  GPU reservation in `docker-compose.yml`.
- The image ships a HEALTHCHECK that probes the unauthenticated `/healthz`
  endpoint every 30 seconds.

### Debian service install

Run the installer from the repository root with `sudo`:

```bash
./scripts/install_debian.sh
```

The installer will:

- install required system packages
- detect a usable NVIDIA GPU with `nvidia-smi -L`
- install `onnxruntime-gpu` on detected NVIDIA systems, otherwise the CPU wheel
- create a `daygle` maintenance user
- copy the app into `/opt/daygle-ai-camera`
- create `/etc/daygle-ai-camera/config.yaml`
- create `/opt/daygle-ai-camera/data` (readable only by root and the `daygle`
  group) and `/opt/daygle-ai-camera/models`
- install `daygle-ai-camera.service`
- start the service automatically

To force a deterministic choice, set the variable before running the installer:

```bash
DAYGLE_ONNXRUNTIME_VARIANT=cpu ./scripts/install_debian.sh
DAYGLE_ONNXRUNTIME_VARIANT=gpu ./scripts/install_debian.sh
```

The choice is remembered in the virtual environment, so later updates keep it.
Run the installer or `scripts/update.sh` with `DAYGLE_ONNXRUNTIME_VARIANT=auto`
to go back to automatic detection.

The installer does not install NVIDIA kernel drivers or CUDA system libraries;
those are distribution-, kernel-, and Secure-Boot-dependent. For GPU installs,
install the Debian/NVIDIA driver first, verify `nvidia-smi`, then run the
Daygle installer. `onnxruntime-gpu` and `onnxruntime` must not be installed
together in one virtual environment.

#### Tesla P4 / Pascal notes

A Tesla P4 is a Pascal (compute capability 6.1) GPU. Confirm that the selected
ONNX Runtime GPU release and its CUDA/cuDNN requirements still support Pascal
before upgrading the environment. Avoid CUDA 13-era packages that drop Pascal
support; an older CUDA 11/12-compatible ONNX Runtime release may be required.
The driver must also be new enough for that CUDA runtime. Verify the result
from the installed environment:

```bash
/opt/daygle-ai-camera/.venv/bin/python -c \
  "import onnxruntime as ort; print(ort.__version__); print(ort.get_available_providers())"
```

A healthy GPU installation should list `CUDAExecutionProvider`, but note that
`get_available_providers()` reflects what ONNX Runtime was *built* with, not
what can actually load - it can list the provider even when its CUDA/cuDNN
dependencies are missing. For a definitive check, and for the full CUDA
userspace install (the pinned CUDA 12.4 + cuDNN 9.x wheels and loader setup
that `install_debian.sh` does not manage), see
[docs/tesla-p4-gpu-setup.md](docs/tesla-p4-gpu-setup.md). The detector still
uses CPU for runtime dynamic INT8 and falls back to FP32 if a selected model or
provider cannot load.

Check service status:

```bash
systemctl status daygle-ai-camera
journalctl -u daygle-ai-camera -f
```

Open:

```text
http://<server-ip>:8080/
```

Then create the first admin user and configure the app from the web UI.

## Configuration

The bootstrap config file is small and only contains trusted startup settings. Most runtime settings are managed through the dashboard.

Example `config.yaml`:

```yaml
server:
  host: 0.0.0.0
  port: 8080

auth:
  enabled: true

storage:
  database: data/daygle_ai_camera.sqlite3
```

Important bootstrap values:

- `server.host` and `server.port` - Uvicorn listen address and port
- `server.tunnel_loopback_only` - optionally bind to `127.0.0.1` when a tunnel is active
- `system.gpu_temp_warn_c` and `system.gpu_temp_critical_c` - GPU health-card thresholds
- `cloudflare_tunnel.binary` - the `cloudflared` executable name or path
- `auth.enabled` - whether authentication is enabled
- `storage.database` - SQLite database path

The dashboard stores most runtime settings in SQLite and applies them as
runtime overrides. Settings omitted from `config.yaml` use the defaults in
`app/settings.py`; the example file is deliberately a small bootstrap subset,
not a complete dump of every dashboard field.

## Remote access with Cloudflare Tunnel

Daygle can manage one Cloudflare Tunnel connector for secure public HTTPS access without port forwarding, an exposed LAN port, or a reverse-proxy configuration. Cloudflare provisions the public certificate automatically.

1. Sign in to [Cloudflare Zero Trust](https://one.dash.cloudflare.com/).
2. Open **Network → Tunnels → Create a Tunnel**.
3. Choose **Cloudflared**, name the tunnel, and create it.
4. On the connector setup screen, copy the tunnel token (the value after `--token`).
5. In Daygle, open **Settings → Network & Access → Cloudflare Tunnel**, paste the token, choose whether it should start automatically, and save it. The field is intentionally cleared after saving; the **Saved securely** indicator confirms that a token is present without revealing it. For tokens saved through the UI, Daygle stores only non-secret tunnel metadata in SQLite and keeps the token in a protected `0600` file next to the database; the token is never returned by the status API or written to logs.
6. In the tunnel's **Public Hostnames** configuration, map your hostname to `http://localhost:8080` (or the port configured in Daygle). The card reports whether the connector is running, stopped, unconfigured, or needs attention. Start, stop, or restart it from the same card, or let it start automatically on boot.
7. Browse to the HTTPS hostname. No port forwarding or additional SSL/reverse-proxy setup is required.

For headless/service deployments, set `DAYGLE_CLOUDFLARED_TOKEN` in the service environment (a protected systemd drop-in is recommended). That token takes precedence over the saved UI value and automatically starts `cloudflared` at application boot. Create the administrator account at `/setup` over the LAN **before** you set it: until an administrator exists, anyone who can open the hostname can create one. Do not put a token in a shell command or a world-readable config file; Daygle passes it to cloudflared through the child environment rather than its command line. Changing the binding after a UI save takes effect on the next Daygle restart.

LAN serving is the default: even after a tunnel token is configured, Daygle keeps binding the configured `server.host` (typically `0.0.0.0`), so the connector and LAN clients coexist. To make the tunnel the only ingress, disable **Serve LAN While Tunnel Is Active** on the **LAN & Proxy Access** card in Settings → Network & Access (or set `server.tunnel_loopback_only: true` in `config.yaml`; a UI-saved value wins). In that tunnel-only mode Daygle binds Uvicorn to `127.0.0.1` and enables proxy headers, trusting forwarded headers from `auth.trusted_proxies` (loopback is always included); this keeps the connector as the only ingress while preserving the client address supplied by the trusted local connector path for audit and login rate-limit handling.

Deployments that need both the tunnel and LAN access (split DNS: LAN clients resolve the hostname to a local reverse proxy such as OPNsense HAProxy while external clients use the tunnel) keep both ingress paths on the same origin out of the box. The app binds the configured `server.host` (typically `0.0.0.0`) even while the tunnel is active, so the connector and the LAN proxy both reach it. Add the LAN reverse proxy's IP (or CIDR) to `auth.trusted_proxies` (the **Trusted Proxy IPs** field on the **LAN & Proxy Access** card, or config) and have the proxy send `X-Forwarded-Proto` (and `X-Forwarded-For`). Daygle passes that same list to Uvicorn at startup, so `request.url`, HSTS, origin checks, the audit log, and login rate-limiting all see the external scheme and the real client for LAN clients. If the proxy rewrites the `Host` header (nginx's default), have it send `X-Forwarded-Host` with the external hostname; Daygle applies it from trusted proxies only. Trusted-proxy and binding changes take effect on the next Daygle restart.

### Cloudflare Access

Cloudflare Access is optional. If Access is enabled for the hostname, interactive browser logins are redirected to the Cloudflare Access page. The Android app cannot complete that browser flow automatically: configure it to send `CF-Access-Client-Id` and `CF-Access-Client-Secret` headers on every request (including API, image, and recording requests), as required by your Access application policy.

If cloudflared cannot start or later exits, Daygle logs a clear warning and continues serving the LAN normally. Use **Start Tunnel**, **Stop Tunnel**, **Restart Tunnel**, and the status readout in the same Settings panel to manage the connector. Status is refreshed periodically while the Settings page is open.

## Running

- `/setup` - initial admin creation
- `/login` - user login

The web UI has a left sidebar (a slide-in menu on phones). Pages that belong together are tabs of one section.

- **Live** (`/`) - live camera view with detection overlay (the home page)
- **Events** (`/events`) - the activity feed, with plain-English footage search
- **Recordings** - tabs: Recordings (`/recordings`), Timeline (`/recordings/timeline`), Snapshots (`/snapshots`)
- **Setup** (admin)
  - **Cameras** (`/cameras`) - camera management, recording, and PTZ
  - **Zones** (`/zones`) - monitoring zone editor (use **Draw polygon** or **Full Frame** to add areas, and the per-zone **Shape** control to convert between full frame and polygon), visibility controls, and per-area detection scope: assign which objects, motion, and faces each area detects, their confidence, whether each records, and the **Detect From/Until** hours outside which a rule neither records nor alerts. Notification delivery is configured on Alerts
  - **Alerts** (`/alerts`) - notification delivery policies (email, push, schedules, cooldowns) for the objects, motion, faces, and sound classes assigned on Zones and Sounds, plus recognized-person and stranger alerts; multiple policies can target the same subject with different schedules and thresholds
  - **Detection** - tabs: Objects (`/detection`, per-object Moving Only / Still Only behavior and still-alert thresholds), Sounds (`/detection/sounds`, per-camera audio detection classes), Faces (`/detection/faces`)
- **Intelligence** (admin)
  - **AI** (`/ai`) - the local vision model: alert verification, event descriptions, search and AI tags
  - **Models** - tabs: Object Models (`/models`), Face Models (`/models/faces`, face detection and ArcFace recognition models), Camera Models (`/models/cameras`, per-camera YOLO model assignment), Sound Model (`/models/sound`), Settings (`/models/settings`, detection runtime tuning)
- **Admin** (admin)
  - **Settings** (`/settings`) - tabs: Detection & Live, Recording & Storage, Notifications, Network & Access (Cloudflare Tunnel, LAN & proxy, login security), Maintenance (updates, GPU health, backup, danger zone)
  - **Users** (`/users`) - user management
  - **System** - tabs: Health (`/system`, CPU, load, RAM, GPU, VRAM and storage: disk space per drive, what recordings, snapshots, events and the database use, and recordings against the retention limit), Camera Log (`/camera-log`, with free-text search across messages and details), AI Log (`/ai-log`, verification verdicts, descriptions and tag checks, relabels, face-review captures, and AI model startup/engineering diagnostics - detector load, backend selection, INT8 quantization, and model downloads + ONNX export/install/deletion; also free-text searchable) plus the side models (face embedder load, face matcher refresh/scaling sync/reload failures, and YAMNet TFLite asset downloads, update checks and reloads), Application Log (`/application-log`), Audit Log (`/audit`)
- **Donate** - opens the project's GitHub Sponsors page in a new tab
- `/profile` - change your own password and theme (account menu at the bottom of the sidebar)

## Events, recordings, and alerts

Daygle uses the **Events** page as its activity feed, while the **Alerts** page manages notification policies. Each event row represents one object, motion, or sound detection. Events that triggered a notification show an alert badge, and event rows can link to the recording containing that scene and to an annotated snapshot with detection boxes when an image is available.

One recording can contain multiple event rows. Use **Recordings** or **Recordings → Timeline** to review the complete clip, while the event row provides the specific detection context. Every signed-in user can see all cameras, events and recordings; there is no per-camera access.

Email and push notifications use the same alert title/body format. Configure delivery channels under **Settings → Notifications**, then create one or more policies under **Alerts** for each camera/zone/object or camera/sound combination. Multiple policies for the same object are independent, so daytime and overnight thresholds or schedules can coexist. Each object's **Detect From/Until** hours are set on **Zones** and gate both recording and alerts; each alert schedule's **Alert From/Until** window then narrows when email and push go out. Camera offline and recovery notifications use the same channels when enabled.

## AI and sound detection

### ONNX detection

- Open **Intelligence → Models** (`/models`) as an admin.
- On **Object Models**, the status card at the top shows whether detection is running; use **Check Model**, **Reload Detector**, and **Test Detector** to confirm the detector is healthy. Below it, pick a YOLO model (YOLOv8, YOLO11, or YOLO26) and a download resolution, then download and install it. Use **Use** to activate an installed model and **Check for Updates** to re-export newer weights. A new install has no model at all: download one and press **Use** to turn detection on.
- On **Face Models**, install a face-detection model for the parallel face pass, and the ArcFace embedding models used for recognition.
- On **Settings** (`/models/settings`), choose the inference device (Auto, CUDA, or CPU), precision (FP32, FP16, or INT8), the face detection pass, and any advanced tuning such as concurrency, inference threads, GPU memory limit, execution mode, NMS dedupe, and CUDA IO Binding.

Models are stored under `models/`. Nothing is downloaded for you: a new install starts with object detection off, and `/models` tells you to install a model and press **Use**. `yolo26n` is badged **Recommended** as a starting point; pick a YOLO11 or YOLOv8 export if you need INT8 precision on a CPU-only host. See `docs/ai-detection.md` for the full settings reference and `docs/detection-benchmarking.md` for labeled precision/recall/mAP evaluation and confidence sweeps.

### Per-camera model assignment

- Open **Models → Camera Models** (`/models/cameras`) to give any camera its own object-detection model. A quiet driveway can run a fast nano model while a busy yard gets a larger one, and cameras without an assignment keep following the default model from `/models`.
- Use the **Assign Model** column to pick an installed model, then **Assign** / **Change** to switch, or **Unassign** to return the camera to the default. Changes apply on the camera's next detection cycle - no reload or restart needed.
- Assignments use the same runtime tuning (device, precision, threads) as the default detector. Face models are not assignable here - they run in the separate face-detection pass set up on **Face Models** and **Settings**.

### Sound detection

- Open **Detection → Sounds** (`/detection/sounds`)
- Enable sound detection for a camera and add the sound classes it should listen for
- Set each class's confidence and whether it records on `/detection/sounds`; configure schedules and email/push policies on `/alerts`
- Confirm runtime availability on **Models → Sound Model** (`/models/sound`)

If the TFLite runtime is missing, install `ai-edge-litert` or `tflite-runtime`.

### Line crossing (tripwire)

- Open `/zones` and select a camera and area.
- In the area's detection panel, turn on **Line crossing**. A yellow line appears on the footage with a dot at each end - drag the two dots to place it across the path you care about (a driveway entrance, a doorway, a gate).
- Pick the counting **Direction**: *Arrow way* (an object crossing the way the on-screen arrow points), *Against* (the opposite way), or *Both*. The arrow marks the "forward" side so you can see which way counts before saving.
- Optionally limit **Counts** to specific object classes (e.g. only *Car* or *Person*); leave it empty to count any tracked object. Choose whether a crossing records a clip, then click **Save Zones**.
- Configure notifications on the **Alerts** page: pick **Line crossing** as the alert type, select the camera and area, and set email/push, recipients, a cooldown, and an optional **Alert From/Until** quiet-hours window - exactly like object and sound alerts.

Crossings raise an event (and optional recording) whenever a tracked object crosses the line in the chosen direction, and notify you when email/push are enabled. A tripwire builds on the object tracker, so it works wherever objects are detected - no extra model or GPU load.

### Co-presence (several objects together)

Alert on a *combination* of objects rather than one label at a time - a cat **and** a person, a dog **and** a person, a person **and** any pet.

- Open `/zones`, select a camera and area, and turn on **Co-presence**.
- Under **All of these**, add the objects that must all be present (e.g. *Person* and *Pet*). Under **At least one of**, optionally add alternatives (e.g. *Cat* and *Dog*) when any one of them is enough.
- Set **Seen within (s)** - how recently each object must have been seen to count as together. It is a recent-sighting window, not a strict same-frame test, so a sitting cat that drops out of a Moving Only cycle (or a box that flickers for a frame) still counts. Choose whether it records, then click **Save Zones**.
- Configure notifications on the **Alerts** page under the **Co-presence** type - email/push, recipients, a cooldown, and an optional **Alert From/Until** quiet-hours window, like the other behaviour alerts. Optionally tick **Suppress single-object alerts for these objects** so the same cat-and-person moment sends only the combined alert instead of also sending the separate Cat and Person alerts. It only takes effect while the co-presence alert is active (a channel on and inside its notify window).

One alert goes out per co-presence episode: while the objects stay together it stays quiet, and it re-arms once any required object has not been seen inside the window. Group labels (the **Pet** / **Animal** umbrella labels) work here too. Pure logic over the object tracker - no extra model or GPU load.

### Loitering (long dwell)

Loitering *learns your site*: it measures how long objects normally dwell in an area, then alerts when one stays far longer than usual - no fixed timer to guess at.

- Open `/zones`, select a camera and area, and turn on **Loitering** in the detection panel.
- Set **Min dwell** - the minimum seconds before anything can count as loitering (a hard floor). Set **Sensitivity** - how far above the area's *learned normal* dwell before it fires (× the normal spread; lower = more sensitive, `0` fires at the minimum dwell). Optionally limit **Counts** to specific object classes, choose whether it records, then **Save Zones**.
- Configure notifications on the **Alerts** page under the **Loitering** type - email/push, recipients, a cooldown, and an optional **Alert From/Until** quiet-hours window, like the other alerts.

Each area learns from completed visits, so the effective threshold is `max(min dwell, normal + sensitivity × spread)`: a busy patio where people linger won't cry wolf, while a driveway where nobody stops fires at the floor. It works on day one from the minimum dwell and sharpens as history builds; the learned baselines persist across restarts. Also built on the object tracker - pure statistics, no extra model or GPU load.

### Unusual time-of-day

Catches *"something's here when nothing should be"*: each area learns which hours it is normally active, then alerts on activity at a normally-quiet hour (e.g. a person in the driveway at 3am).

- Open `/zones`, select a camera and area, and turn on **Unusual time** in the detection panel.
- Set **Flag under (%)** - an hour counts as unusual when the area normally has activity on at most that percent of days (lower = only the rarest hours fire). Optionally limit **Counts** to specific object classes, choose whether it records, then **Save Zones**.
- Configure notifications on the **Alerts** page under the **Unusual time** type - email/push, recipients, a cooldown, and an optional **Alert From/Until** window.

Hours are your **local** wall-clock time. The baseline needs about a week of history before it fires, and counts the days an area was active (so vacation days don't skew it); learned baselines persist across restarts. Pure statistics on the object tracker - no extra model or GPU load.

### Activity spike

Learns how busy an area normally is each hour, then alerts on an **unusual burst** - far more objects than typical for the hour (a crowd forming, a queue of cars).

- Open `/zones`, select a camera and area, and turn on **Activity spike** in the detection panel.
- Set **Min count** - a floor of distinct objects in an hour before a burst can fire - and **Sensitivity** (how far above the hour's learned normal counts as a spike; lower = more sensitive). Optionally limit **Counts** to specific object classes, choose whether it records, then **Save Zones**.
- Configure notifications on the **Alerts** page under the **Activity spike** type.

The alert fires in real time the moment the hour's running count of distinct objects crosses `max(min count, normal + sensitivity × spread)` for that hour, and stays quiet while it learns (about a week per hour-of-day). Learned baselines persist across restarts. Pure statistics on the object tracker - no extra model or GPU load.

## Updating

### Local update

```bash
git pull
source .venv/bin/activate
./scripts/install_python_deps.sh python requirements.txt
python -m app.server
```

### Service update

For an installed Debian service, use the updater rather than reinstalling the application. The default install directory is `/opt/daygle-ai-camera`; if you set `DAYGLE_APP_DIR`, run the commands from that configured directory instead:

```bash
cd /opt/daygle-ai-camera
sudo ./scripts/update.sh
sudo systemctl restart daygle-ai-camera
```

The updater verifies that the Git origin is the canonical `daygle/daygle-ai-camera` repository, refreshes Python dependencies, provisions the optional `cloudflared` binary, and migrates older systemd launchers to `python -m app.server` when it has the required privileges. It may fall back to installing `cloudflared` inside the application virtual environment when system-wide installation is unavailable.

Admins can also use **Settings → Maintenance → Software Updates**. A successful browser-initiated service update schedules a restart when the installation permits it; otherwise restart the service manually.

## Tests

The backend and the dashboard frontend each have their own suite.

Backend (Python 3.11+, includes a coverage report):

```bash
python -m compileall app
python -m pytest
```

Frontend (`web/` dashboard scripts, requires Node.js 22+ and one
`npm install` for the lint/test tooling):

```bash
npm install
npm run lint
npm test
```

`npm test` runs the `tests/*.test.js` suites with the Node.js built-in test
runner (per-suite invocations like
`node --test tests/test_motion_boundary_js.test.js` also work). ESLint
enforces the recommended correctness rules as errors on `web/` and `tests/`:
cross-script globals are declared explicitly in `WEB_SHARED_GLOBALS`
(`eslint.config.js`), cross-file helpers carry an explicit export marker,
and ignored catches follow the `catch (_err)` convention - so `npm run lint`
gates with zero warnings and no `--max-warnings` pin.

## Troubleshooting

- Cannot log in after first start: open `/setup` and create the initial admin user.
- Setup redirects to login: a user already exists.
- `MODEL MISSING`: no detection model is installed. Open `/models`, press **Download** on a model, then **Use** to activate it. This is the normal state on a fresh install - nothing is downloaded automatically.
- ONNX fails to load: verify model and label paths and confirm the expected ONNX Runtime wheel is installed. For GPU, check that `CUDAExecutionProvider` appears in `ort.get_available_providers()` and that the NVIDIA driver/CUDA/cuDNN versions match the ONNX Runtime release.
- Email alerts fail: verify SMTP settings under `/settings`, and confirm email notifications are enabled for the rule.
- Push notifications fail: verify ntfy settings and use the test notification action. The server URL must be the final address (for example `https://`, not an `http://` address that redirects to it): redirects are not followed.
- Camera connection issues: check stream URL or ONVIF credentials in `/cameras` and use camera test connection.
- Offline camera reports: review `/camera-log` and camera offline settings.
- Sound detection unavailable: confirm `ffmpeg` is installed, the RTSP stream includes audio, and TensorFlow Lite runtime is present.
- Service cannot write data or models: verify storage directories and permissions under `/opt/daygle-ai-camera`.

## Logs

- Application logs: `data/logs/app.log`
- Service logs: `journalctl -u daygle-ai-camera -f`

## License

Daygle AI Camera is released under the [MIT License](LICENSE).

Note that bundled detection models carry their own upstream licenses, which are
independent of this project's license: the YOLO face weights are GPL-3.0
(see `docs/ai-detection.md`) and the ArcFace embedding models are Apache-2.0
(see `docs/face-recognition.md`). Both are downloaded on demand and are not
redistributed in this repository.
