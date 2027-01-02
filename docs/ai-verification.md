# AI alert verification, descriptions and search

AI alert verification reduces false alarms. Before an object alert's email or
push notification is sent, a local vision-language model looks at the event
snapshot and answers one question per alerted label: *"is there really a
person (car, dog, ...) here, or is it a shadow, reflection, bush or poster?"*

- **Rejected alerts are not notified**, but nothing is deleted. The event, its
  recording and its alert rows are kept, and the Events list marks the event
  **🤖 Filtered**. Hover or tap the ⓘ beside the badge to see the model's
  reason. Confirmed alerts show **🤖 Verified**, unless every object on the
  event already shows the model's ✓ (or 🔄), which says the same. Alerts sent without a verdict
  (the model was unsure, failed or was skipped) show **🤖 Unverified**, so a
  model that has stopped answering is visible in the list. The **AI Check**
  filter on the Events page lists just the Filtered, Verified or Unverified
  events, e.g. to check the model is not stopping real alerts.
- **When it can't tell, it alerts.** The model may answer *unsure* when
  something is there but too dark, blurry or small to judge (a grainy night
  frame). An unsure alert is sent and marked Unverified; only a confident
  "not there" stops a notification.
- **Chosen per alert.** Tick **AI Verify** on an object alert on the
  **Alerts** page to have that alert checked. Alerts start unticked.
- **It fails open.** If the model is unreachable, slow, gives an
  answer that can't be read, or the verification queue is full, the alert is
  sent exactly as it would be without this feature.
- **Only object alerts are checked.** Face-recognition, motion and sound
  alerts are never sent to the model.
- **It never slows detection.** Verification runs on its own single-worker
  queue after the event is saved. Only notifications wait for the answer,
  typically 1-3 seconds on a GPU.
- **Snapshots stay local** when the model runs on your own server.

The same model can also check **every** object event, not just alerts, and
mark the false positives so they can be purged. See
[false-positives.md](false-positives.md).

## Model server

The app talks to the model over the OpenAI-compatible `/v1/chat/completions`
API, so any of these work: Ollama, the llama.cpp server, LM Studio, vLLM and
OpenLLM. The model must be able to read images.

On a Tesla P4 or another Pascal GPU, use **Ollama** (or llama.cpp). vLLM, and
OpenLLM, which serves models through vLLM, need a Volta or newer GPU.

### Ollama on the camera server (built in)

On a Debian install (systemd, service running as root) Daygle can install
Ollama and its models itself. Go to **Intelligence → AI** (admin only); the
**Local Model (Ollama)** card at the top of the **Model Server** tab:

1. **Install Ollama.** Downloads a pinned Ollama release (about 1.5 GB) from
   its official GitHub release, checks its SHA-256 and installs it with
   `scripts/install_ollama.sh`: the binary and libraries in `/usr/local`, an
   `ollama` system user, and an `ollama` systemd service listening on
   `127.0.0.1:11434` only, with `OLLAMA_KEEP_ALIVE=-1` (below) already set.
   Allow about 6 GB of disk, plus 2-8 GB per model. The install runs in the
   background; the card shows its log, which is also in the Application Log
   (source **Ollama Local Model**).
2. **Download a model.** Pick a suggestion (`gemma3:4b` is the recommended
   start) or type any name from [ollama.com/library](https://ollama.com/library)
   and click **Download**. A progress bar follows the download.
3. **Use.** Points **Server URL** and **Model** below at that model and saves.
   Then use **Test on Latest Event**.

The card also starts, stops and restarts the service, lists the installed
models (with whether each can read images) and deletes them. Every action is
in the Audit Log.

#### Keeping Ollama and models up to date

When the page opens it checks for updates in the background (at most every
6 hours); **Check for Updates** checks now. The line under the buttons says
when it last checked and what it found.

- **Ollama:** the newest release is read from Ollama's GitHub releases.
  **Update Ollama to x.y.z** downloads it, checks it against the SHA-256 in
  that release's `sha256sum.txt`, and restarts the service on the new
  version. Models are kept. AI checks pause for about a minute while it
  restarts; alerts are still sent. If GitHub cannot be reached (or the
  release has no checksum for this CPU), the version pinned with this Daygle
  release is offered instead. Only an Ollama that Daygle installed is
  updated; for your own install the card says a newer version exists.
- **Models:** each installed model is compared with the Ollama registry. A
  model with a newer version shows **Update available** and an **Update**
  button; **Update All** appears when several do. Updating downloads only
  the parts that changed and keeps the model's name, so the AI settings do
  not change. Models from other registries (such as `hf.co/...`) are not
  checked.
- The in-app Daygle updater also moves an Ollama older than the pinned
  release forward, and never downgrades one updated past it.

- **GPU:** Ollama uses an NVIDIA GPU when the NVIDIA driver is installed; it
  bundles its own CUDA libraries. Daygle does not install drivers. Pascal
  cards such as the Tesla P4 need driver 570 or newer (see
  [docs/tesla-p4-gpu-setup.md](tesla-p4-gpu-setup.md)); for newer cards see
  [docs/gpu-setup.md](gpu-setup.md). Without a GPU the
  model runs on the CPU, which is much slower.
- **Your own Ollama is left alone.** If Ollama was installed another way, the
  card manages its models but does not install over it, update it or replace
  its service. To hand it over to Daygle, run
  `sudo DAYGLE_OLLAMA_FORCE=1 /opt/daygle-ai-camera/scripts/install_ollama.sh`.
- **Turning it off:** set `ollama: {allow_install: false}` in `config.yaml`
  to remove the install and service controls (model management stays).
- **First install:** `DAYGLE_INSTALL_OLLAMA=1 sudo ./scripts/install_debian.sh`
  installs Ollama with the app.
- **Docker:** a container cannot install system services. Uncomment the
  `ollama` service and `DAYGLE_OLLAMA_URL` in `docker-compose.yml`; the card
  then downloads and manages models in that container, and the Server URL is
  `http://ollama:11434/v1`.
- **Not running as root:** the card uses `sudo -n` for the install and the
  service controls, so they fail with a message unless passwordless sudo is
  set up for the service user.

### Ollama on the camera server (manual)

```bash
curl -fsSL https://ollama.com/install.sh | sh
ollama pull gemma3:4b
```

Ollama listens on `127.0.0.1:11434` and uses the NVIDIA GPU automatically.
`gemma3:4b` needs about 4-5 GB of GPU memory, which fits beside the YOLO
detectors on an 8 GB card. Smaller options are `qwen2.5vl:3b` and
`moondream`, which is fastest but least accurate.

Newer models that "think" before answering (`qwen3.5`, `gemma4`) work too:
every request sends `reasoning_effort: "none"`, which Ollama uses to turn
thinking off. Without that the short replies the app asks for would be spent
on thinking and come back empty. A server that rejects the field is asked
without it. If Test still reports "model spent its whole reply thinking",
update Ollama or choose a non-thinking model.

By default (the built-in install sets this already) Ollama unloads an idle model after 5 minutes, so the first alert
after a quiet period waits a few seconds while the model reloads. To keep it
loaded:

```bash
sudo systemctl edit ollama
# add:
# [Service]
# Environment="OLLAMA_KEEP_ALIVE=-1"
sudo systemctl restart ollama
```

Check that the model answers:

```bash
curl -s http://127.0.0.1:11434/v1/models
nvidia-smi   # after the first request, an ollama process uses the GPU
```

## Settings

### Turning verification on for an alert

On the **Alerts** page, choose **Alert Type: Object** and pick a camera and
area. Each object alert has an **AI Verify** checkbox next to Email and Push.
Tick it to have the model check that alert before it notifies you. Motion and
face alerts show "-" because they have no object to check.

Open the alert's settings (the edit button) to set **AI Verify Skip Above**.
Alerts at or above this detector confidence are sent without asking the
model, so it only checks borderline ones. `1`, the default, checks every
alert. For example, `0.85` checks only alerts below 85%.

A camera with several zones has a separate alert for the same object in each
zone. To set them all at once, open the alert's settings and click **Apply AI
Verify to All Zones**: the AI Verify tick and Skip Above value are copied to
that object's alert in every other zone on the camera. Zones without an alert
for that object are left alone (add the object on the **Zones** page first).
Click **Save** to keep the change.

An alert from a group rule (`animal`, `pet` or one of your own groups) is
checked against the group: the model is asked whether a real animal is
visible, not whether the class the detector reported is. An IR-lit cat that
the detector read as `bird` is a real animal but not a real bird, so a group
rule keeps it where a `bird` rule would filter it. A rule for a single class
still asks about that class.

Dwell ("still for N minutes") alerts are not verified.

### Relabelling a rejected alert

When the model rejects an alert, the same request also asks what the object
is instead, chosen from the objects other alert rules in the same zone would
alert on right now (Email or Push on, inside their active hours and notify
window). A group rule offers its members: a `pet` rule offers `cat` and
`dog`, so a cat by day (a `cat` rule) and at night (a `pet` rule) is named
`cat` either way and matches whichever rule is on. A "person" the model calls a cat then
fires that zone's cat rules, just as a cat the detector had reported would:
the event gets a cat alert row and the notification says it was an AI
relabel. The Filtered badge's tooltip shows "looks like a cat".

- It costs no extra model call; the question rides on the verification
  request. A zone with no other rules asks nothing extra.
- The relabelled alert skips the target rule's confidence window (the
  detector's score was for the wrong label); its active hours, notify window
  and size limits still apply.
- It alerts once per object, like a first sighting: a cat already on record
  for the camera, or one the detector also reported on the same event, is
  not alerted again.

### Model settings

Go to **Intelligence → AI** (admin only). The page is split into tabs. **Model Server** holds the server settings, the **Local Model (Ollama)** card and the **Descriptions & Search** settings, saved together with one **Save** button. **AI Insights** lists the confidence raises, ignore-area spots and frequent AI tags the model has suggested. **False Positives** holds the AI false-positive check and purge settings, with its own **Save** button.

| Setting | Default | Notes |
|---|---|---|
| Server URL | `http://127.0.0.1:11434/v1` | The OpenAI-compatible base URL. Enter the final address: redirects are not followed. |
| Model | `gemma3:4b` | Must be a model that can read images. |
| API Key | (none) | Only if the server requires one. Ollama doesn't. |
| Timeout (seconds) | 20 | Per question for alerts, including any wait for another request to finish. On timeout the alert is sent unverified. Background descriptions (Other Events, catch-up, Describe Past Events) wait up to 90 s, because the model keeps working on a request the app gives up on. |
| Alert Events | Off | Under Descriptions & Search. What the model writes for events that send an alert: **Off**, **Tags only**, **Description only**, or **Description and tags**. See [Event descriptions](#event-descriptions). |
| Other Events | Off | The same choice for every other event with a snapshot. |
| Cameras | (all) | Under Descriptions & Search. Tick cameras to limit **Alert Events** and **Other Events** to them. It does not affect verification, which is set per alert. |

**The model gets a close-up** around the detected object, with context, instead of the whole frame. Small models judge small or distant objects much better this way. The close-up is at least 35% of the picture's width and height; on a high-resolution stream (over about 1830 px wide) it goes closer on very small objects, down to 640 px of the original picture, a sixth of a 4K one. The stored setting is `focus_crop`; it is on by default and has no control on the page.

**Test on Latest Event** sends the most recent object event's snapshot to the
model, using the unsaved form values, and shows the verdict, how long it
took and the image the model was shown (the close-up, when one was used).
Use it to check the server, the model name, the speed and the crop before
you tick AI Verify on any alerts.

The cards at the top of the page show the last 7 days of verification:
**Verified**, **Filtered** (and how many notifications that stopped),
**Unverified**, and the **Model** server's state (its last answer or last
error) with the average time per check. The **Alerts** page also warns
beside an alert with AI Verify ticked when the model is failing or not set
up, since such alerts are being sent unverified.

## Event descriptions

The same model can write one factual sentence about each event's snapshot,
for example *"A courier in a hi-vis vest leaves a parcel at the front door."*,
and tag the notable objects in it (*courier*, *hi-vis vest*, *parcel*).

Three settings choose what is written, so alerts, sounds and everything else
can differ (say, a description for alerts and tags only for the rest):

- **Alert Events**: events that send a notification. A description is the
  first line of the email and the push notification, replacing "Alert
  triggered: person detected (87%)"; the confidence and other details stay
  below it. An event whose every alert the model rejected counts as an other
  event.
- **Other Events**: every object or motion event that does not alert, described in the
  background behind alert work. This makes all footage searchable, but uses
  more GPU time: one model call per event.
- **Sound Events**: sounds such as a dog bark, alerting or not. The model
  can't hear, and a sound has no snapshot, so it is shown one picture from the
  recording, a second after the sound, once the clip is saved. That finds what
  was there even when the detector missed it. One model call per sound; a sound
  that isn't recorded gets none. Its notification has already gone out by then,
  and it never fires an AI tag alert.

Each is **Off**, **Tags only**, **Description only** or **Description and
tags**. Tags only asks for the shortest reply, so it is the quickest and
lightest on the GPU; tags still show in the Events list, are searchable and
feed AI tag alerts, but notifications have no sentence. A camera with an AI
tag alert always gets what its alert matches on (see below).

- **Catch-up.** A burst of events (a car parking
  can log five in a second) outruns a small model, so events that do not fit
  in the AI queue are described a little later, once the model is idle, newest
  first. Events from the last 3 hours are caught up; use **Describe Past
  Events** for anything older.
- **The model is told what the object detector found** (e.g. *"An object
  detector flagged: bird. It can be wrong."*). Small objects
  (at most a fifth of the frame) are described from a
  close-up with their surroundings instead of the whole frame. On a wide
  camera, a small distant object is only a few pixels once the frame is
  resized for the model, and without this a small model guesses (a magpie
  captioned as *"a black cat"*). It is told to say "a small animal" rather
  than guess.
- **One image per request, at most 1280 px.** Vision models resize images
  themselves, so larger frames only cost time; sending two images roughly
  doubled the time per description on a Tesla P4.
- **After a timeout, background descriptions pause for 30 s.** The model is
  still busy with the request the app gave up on; without the pause, every
  later request queued behind it and timed out too. Skipped events are
  described by the catch-up once the model is free.
- The description appears under the detections in the Events list and is
  stored in the event's metadata (`ai_description`: text, tags, model, time).
  With **Tags only** the text is empty and only tags are kept.
- **One request per alert.** When an alert is both verified and described,
  or verifies several objects (a person and a car), the questions go to the
  model in one request rather than one each: the image is the slow part of a
  request, so this saves whole model calls before the notification goes out.
  If the reply leaves an object unanswered, that object is asked about on its
  own; if it leaves out the description, the event is described separately.
  Separate requests are also used when one image cannot serve every
  question: two small objects at opposite edges of the frame (each gets its
  own close-up), or a camera with an AI tag alert, whose description needs the
  whole frame, when verification wants a close-up.
- Verification and description come back together. An event whose every
  alert the model rejects is described as an other event: with Other Events
  off it is not described, and with a different choice than Alert Events it
  is described again with that choice.
- If describing fails or times out, the notification is sent without the
  sentence. Descriptions are never a reason for an alert to be late or lost.
- Uses the same server and model as verification. The **Cameras** list limits
  which cameras are described.

### AI tags

With each description the model also lists up to 8 notable objects it can see,
such as `ladder`, `hi-vis vest`, `parcel` or `wheelie bin`. These are often
things the object detector has no class for.

- **Where they appear:** tags show as dashed **🤖** chips under the
  description in the Events list, and on the event's recordings (the list and
  the clip details).
- **Recording filter:** the recordings label filter lists them as
  "Ladder (AI tag, 3)".
- **Search:** tags are searchable, even when the sentence doesn't use the word.
- **Tags are not detections.** They have no box or confidence and do not
  start recordings. They trigger notifications only through an explicitly
  configured AI tag alert rule. A tag that repeats a detected label is hidden
  from redundant display chips, but remains available to that event's
  **Tags only** alert matching.
- **Detections win.** If a real detection of the same label arrives later, it
  takes over from the tag.
- **Where they are stored:** in `ai_description.tags` on the event, and as
  `recording_labels` rows with `source = 'ai'`. The recordings API reports
  them as `ai_labels`, apart from `labels`.
- **Model support:** the model is asked for JSON. A model that ignores the
  format still produces a description, just without tags.

### AI tag alerts

An **AI tag alert** notifies you when the model names something in an area,
such as a ladder, a parcel or a hi-vis vest, even when object detection has no
class for it. Set it up per area:

1. **Zones page:** turn on **AI tag alert** for the area and add what to watch
   for, e.g. `ladder` or `parcel`, pressing Enter after each.
2. **Choose where it must appear (Match in):**
   - **Tags only:** in the model's tag list;
   - **Description only:** in its sentence (whole words; plurals match);
   - **Tags or description:** either.
3. **Set a cooldown**, which is 300 seconds by default.
4. **Alerts page:** choose **Alert Type: AI Tag**, then set email, push,
   recipients and a notify window, as for loitering.

How it behaves:

- **Every event in a rule's area is described**, whatever the Alert Events
  and Other Events settings. A rule can only see described events. Where a
  setting is Off, or leaves out what a rule matches on (Tags only for a rule
  matching the description, Description only for a rule matching tags), the
  event gets both a description and tags. An event outside every rule's
  area could fire no rule, so it is checked before anything is queued and is
  described only as the two settings say: with them Off, it costs no model
  call at all. Descriptions use the whole
  scene on tag-rule cameras so a small-object focus crop cannot hide another
  area's objects; the independent check then restricts evidence to the area.
- **An event counts as in the area** when one of its detections (object or
  motion) geometrically matches the zone, or when the zone covers the whole
  frame. Overlapping and renamed zones use the saved detection geometry;
  legacy detections without usable boxes fall back to their zone name/ID.
  A polygon's bounding rectangle is not treated as full-frame coverage.
- **What a firing does:** it adds an alert to that event, marks it as alerted,
  and sends a notification (see **What the line says** below), followed by the
  description.
- **Double-checked:** before alerting, the model is asked a separate yes/no
  question for each matched word (*"is a real cat actually visible?"*).
  For a partial area, this check receives only that area's image, with pixels
  outside a polygon masked. For a full-frame area, detector focus crops can
  still be used. Verdicts are reused only for identical image regions and
  terms, not across different areas. A word it then says no to
  does not alert, and does not use up the cooldown. If that check fails or
  times out, the alert is sent anyway.
- **What the line says:** *"AI tag alert (AI confirmed): Cat on Front
  (Lawn)."* when the separate check above was asked about every word and
  agreed. The label reports that check, not the object detector: a small
  detector can put 42% *dog* on the box while the model correctly calls it a
  cat. It reads *"AI tag alert (unconfirmed): …"* only when that check could
  not run (no snapshot, model unavailable or timed out), because the alert is
  then sent on the caption alone.
- **AI, not the detector:** only the language model saw the object, so these
  notifications show "AI Tag" as the detection type and never a confidence
  score. Start with areas where an occasional false alert is harmless.
- **Timing:** these alerts arrive a few seconds after the event, once the
  description is ready. If the model server is down, they don't fire.
- **Cooldown:** it is only used up by an alert that is actually sent. A rule
  with no channel on, or outside its notify window, never blocks a later alert.
- **Past events:** Describe Past Events never fires alerts on old events.

**Describe Past Events** (Intelligence → AI) describes events from the last 24 hours to
30 days that have no description yet, up to 500 at a time, so they become
searchable. It respects the selected cameras and the **Alert Events** and
**Other Events** settings, runs in the background one event at a time, pauses while
the live AI pool is busy, and stops if descriptions are switched off.
Already-described events are reused rather than captioned twice.

Model completion calls are serialized across live verification, catch-up,
backfill, search and tests. Alerts, searches and tests go first: a background
caption (Other Events, catch-up, Describe Past Events) never starts while one
of them is waiting. A request already running cannot be interrupted, so an
alert that arrives during a background caption waits for it to finish
(bounded by that caption's own 90 s limit) without using up its own timeout,
then is verified as normal rather than sent unverified. Waiting behind
another alert or a search does count toward the alert's timeout, so an alert
is held for at most about one timeout (the request itself always gets at
least 5 s).

## Plain-English search

The search box on the **Events** page searches the descriptions. Ask it
questions such as:

- `red car in the driveway yesterday afternoon`
- `anyone carrying a ladder`
- `delivery at the front door this morning`

The model turns the question into a query:

- the things that must appear, each with synonyms ("car" also matches
  "vehicle", "ute", "sedan");
- a camera, when you name one;
- a time window ("yesterday afternoon" is 12:00-18:00 yesterday in the admin
  time zone).

The line under the search box shows how the question was understood. The
search runs against a full-text index that matches word forms ("carrying"
finds "carries"). If nothing mentions every concept, it shows events that
match any of them and says so.

The model interprets questions when **Alert Events** or **Other Events** is on. Otherwise, or
without a reachable model, search still works on keywords, camera names and
simple times (today, yesterday, this morning, this afternoon, last night).
Only events that have a description are searchable. Non-admin users see the
same events in search as in the Events list.

## Behaviour details

- Each event checks at most three distinct labels, strongest alert first.
- If the model rejects one label but confirms another, only the rejected
  label's alerts are dropped. Face alerts on the same event are always sent.
- A rejected label gets one re-check: its next sighting, even in the same
  clip, opens a new event and is verified on that frame. This catches a real
  person whose first detection was a poor frame (a small box at the edge of
  the view). If the re-check is also rejected, the label stays covered until
  it leaves the view, so a persistent false positive costs one extra check.
- If the model times out, is unreachable or stays busy, the alert's remaining
  questions (other labels, its description) are not asked: each would wait
  out the same timeout. Unchecked alerts are sent unverified and the catch-up
  describes the event once the model is idle.
- If a job waits in the queue behind other alerts for longer than
  `max(60 s, 3 × timeout)`, it is sent unverified. Late alerts are not delayed
  further. Time spent behind a background caption does not count.
- The verdict is stored in the event's metadata under `ai_verification`, with
  a status of `filtered`, `confirmed`, `unsure`, `error` or `skipped`, plus
  each label's answer and reason, the model name, the latency and a
  timestamp. An unsure label is stored as `{"present": null, "unsure": true}`.
- The model writes each reason before its yes/no answer, so it looks before
  it decides, and is told that night images may be grainy black-and-white
  infrared.
- Filtered and unsure alerts are logged at INFO (`AI verification filtered
  event ...`, `AI verification could not tell ...`). Model errors are logged
  at WARNING.
