# Motion Detection Guide

This guide explains how Daygle AI Camera detects motion and objects, what each setting controls, and how to tune the system for your cameras and environment.

---

## How detection works - three layers

Every frame from every camera passes through three layers in order. Each layer builds on the previous one.

### Layer 1 - Background-subtraction motion gate

This runs on every single frame and is deliberately cheap. It shrinks the image to a small thumbnail (320×240 pixels) and compares it to a learned background model of what the camera normally sees.

**Motion Engine.** The default engine is **MOG2** - an adaptive Gaussian-mixture background model (OpenCV `BackgroundSubtractorMOG2`). Unlike a single averaged background, it models each pixel as a mixture of recent states, so it tolerates gradual light changes, swaying foliage, and flickering screens far better, and it can classify **cast shadows** separately so a moving shadow does not register as motion. A legacy single-frame **Diff** engine remains selectable (and is used automatically if your OpenCV build lacks MOG2).

**Denoise.** After the background comparison, the raw changed-pixel mask is morphologically cleaned (open then close) to erase isolated single-pixel sensor noise - a major false-positive source on IR/night cameras - and to consolidate real motion into solid blobs. This is on by default and can be disabled per install.

If enough pixels have changed, it declares motion. A quiet whole-frame signal does **not** stop object inference by default: `always_run_object_detection` is enabled, so YOLO runs in parallel on every detection cycle. Per-zone motion rules (Layer 3) are also scored from the diff mask first, so motion confined to a small monitored zone can fire that zone's rule without opening the frame-wide gate. When operators disable `always_run_object_detection`, the motion signal becomes the CPU-saving gate for YOLO, with periodic scans as the stationary-subject escape hatch.

**Why this matters:** motion and object detection are separate signals. Motion remains a cheap, independent alert/recording axis, while the default always-on object path protects recall for still, slow, distant, and low-contrast subjects. The legacy CPU-saving mode remains available for constrained hardware.

**What it produces:** A motion confidence value between 0 and 1. Low confidence means a small amount of subtle movement. High confidence means a large portion of the frame changed significantly.

---

### Layer 2 - YOLO object detection

By default this runs on **every** detection cycle, in parallel with Layer 1 - a
still, slow, or low-contrast subject is never hidden from the detector because
the pixel diff was quiet. Only when you disable **Always Run Object Detection**
does Layer 1 gate it, in which case it runs when Layer 1 says motion was
detected, when a per-zone motion rule fires from the diff mask, or when a
periodic scan is due (see below). It runs the full YOLO neural network on the
frame and identifies specific objects - person, car, dog, etc. - with bounding
boxes and confidence scores. The active model (a YOLOv8, YOLO11, or YOLO26
variant) is selected on the **ONNX** page; see [ai-detection.md](ai-detection.md).

These results are then matched against your zone rules. If a zone covers the area where an object was detected and you have a rule for that object label, an alert and/or recording fires.

---

### Object tracking

Every confirmed object detection is stamped with a **stable track id** so the
same person/car keeps one identity across detection cycles instead of being a
fresh anonymous box each frame. The tracker is a lightweight greedy IoU matcher
(same-label only) - no extra dependencies. A subject that moves further than its
own box between cycles (a walking person at a 0.5-1.5s cadence) no longer
overlaps its previous box, so an unmatched detection may also claim a recently
seen same-label track when it sits near where that track's last step predicts
and is a similar size. An animal may be further away: up to five body lengths for
every second since it was last seen, because a cat crossing the view covers more
than its own length between two checks. That needs changed pixels where it now
is, and two clear sightings (50% or more) to start with. A vehicle gets the same
allowance for its second sighting: up to three of its own lengths a second, so a
car driving past is recognised on its second check instead of counting as a new
one each time. A stationary track (one whose measured velocity is near
zero) only accepts a detection within half its box size, so two cars parked side
by side never swap identities. Once a track has stayed still for a full
history window it is anchored to its settled box: a passing car briefly hiding
part of it, or headlight glare reshaping its box, no longer reads as movement.
At night the detector may redraw a parked car when headlights light it, for
example boxing only its roof. A box that jumps inside the settled one and then
holds steady there is treated as that redraw, not as the car leaving.
Only a box that stays away from the anchor for several cycles in a row (and not
while something else covers it) releases the anchor, so a car that pulls out
still reads *moving* within a few detection cycles. A distant parked car at
night can drop out of detection for a few seconds at a time. If it comes back on
exactly its settled box within 10 minutes, it gets its old track back, still
anchored, instead of starting as a new object. A new object is judged only by
its changed pixels, so a moth or rain streak crossing it at that moment would
otherwise read it as *moving*. A small box (a distant car) must have at least
6 changed pixels in the motion thumbnail (or a quarter of a box too tiny to
hold that many) before it reads *moving*: one or two stray pixels from a
swaying branch or night sensor noise are not movement, while a really moving
object changes most of its box. It annotates each detection with `track_id`,
`track_age` (cycles seen), and `track_new` (first sighting). The moving/still
classifier reads a track's age and movement: on a second sighting a box that grew
or shrank reads *moving* (a size change under 0.5% of the frame is detector
jitter, which matters for small, distant boxes), while a box that only shifted
is judged by the motion mask, as a first sighting is. A small box that merely
changed size by less than 3% of the frame is judged by the mask too, and so is
an object seen fewer than 8 times that has moved less than half its own length:
the detector redrawing its box around a parked car is not movement unless
pixels inside it changed. Light is not movement either. Headlights change nearly
every pixel they cross, so a part of a parked car that the detector takes for a
cat or a person at that moment would read as *moving*. When at least 10% of the
picture around the box changed too, and the box still shows the same pattern as
the learned background, only brighter or darker, the change is put down to light
and the object is judged still (`light`). An animal or person covers that
pattern, so one walking through the beam still reads *moving*. If the two cannot
be compared, for example on a flat or burnt-out patch, nothing changes. Each detection in a
recording's track also records why it was judged moving or still
(`motion_basis`: `displacement`, `track_step`, `mask`, `light`, `settled` or `no_mask`) with its
`track_age` and `track_displacement`, so a wrong verdict can be traced. These ids flow into
the detection history and recording rows, giving the playback overlay continuity
and providing the foundation for de-duplicated events, dwell-time, and
line-crossing.

### Layer 3 - Motion zone rules

This is an optional alert that fires from Layer 1's pixel-diff result, without caring what YOLO found.

You configure it on the **Zones** page: each area has a **Motion** row with a single toggle. Flip it on and the motion rule is created on **Normal**. Each area has one setting, its **trigger**: *trigger when X% of this area moves*. It is measured on the changed pixels inside the area's own outline, so motion elsewhere in the camera view never counts towards it. Pick a preset in the Threshold column:

| Preset | Trigger |
|---|---|
| Very sensitive | 0.5% of the area |
| Sensitive | 1% |
| Normal | 2% |
| Relaxed | 4% |

**Custom** (or the cog button) lets you type any percentage. Under the cog you also set **Must last: 1 / 2 / 3 checks**: how many motion checks in a row must see the area above its trigger before it counts. Two is the default. One reacts on the first check. Three ignores brief flickers such as headlights or a bug on the lens, at the cost of reacting a moment later. When the trigger has been passed for long enough, the alert fires without needing YOLO to identify anything, after a short hold that lets an object in the same zone take priority (see below). Recording, email/push and time windows are set on the Alerts page. Continued motion in a zone is treated as one event. Motion in a different zone can raise its own event.

**The live meter.** Under the Motion row, and for each motion area in the Live page's *AI Detection Status* card, a meter shows how much of the area is moving right now, in the same units as the trigger. For example, *Driveway: 0.4% Moving · Triggers at 2%*. The trigger tick sits in the middle of the bar, so a bar past the tick will fire. Each area reads **Quiet** (nothing moving), **Moving** (movement below the trigger, or above it but still waiting for its next check) or **Triggered** (passed the trigger for long enough to record or alert). With a single motion area, that status is the badge beside the *Motion* heading. With several, each area has its own badge and the heading shows the most active one. The meter also shows *Highest in the Last 10 Minutes*. To pick a trigger, watch that peak while the scene is quiet and set the trigger just above it.

A motion rule without a stored trigger runs at **Normal (2%)**.

**The motion box follows its subject after the rule fires.** For 10 seconds after an area's motion last fired, its motion box is also saved to the recording's playback track on checks where the area still moves at a quarter or more of its trigger. So a subject the motion mask only half sees, such as a plain white truck panel or a car passing behind a bush, keeps its box on playback instead of showing it for one check only. These boxes only draw the subject: they never raise an event or alert, start or extend a recording, or restart the 10 seconds.

Use this when you want to be notified any time *anything* moves in an area, regardless of what it is.

**Objects take priority over motion.** A detected object must qualify to alert or record before it can explain motion. A stationary object can still qualify under its own rule while unrelated motion remains eligible. Three rules apply:

- **Same cycle:** a motion box that a detected object's box covers is dropped, so the event shows the object rather than a second *Motion* subject.
- **Motion before an object** (headlights sweeping the zone before the car is recognisable): motion with no object in its zone is held for the **Object Priority Window** (Settings, default 3s). If an object appears in that zone meanwhile, the motion is absorbed into the object's event and never alerts on its own. If none does, the motion event fires when the window ends, stamped with the moment the motion began and showing that frame, so its recording's pre-roll starts where the motion did.
- **Motion after or beside an object** (tail-light glow, beam spill on the road ahead of the car): motion in a zone where a qualifying object that was not marked still was seen within the window counts as that object's.

When the camera moves, pending motion from the previous view is discarded.

The cost is that a genuine motion-only alert arrives up to the window's length later. Set the window to 0 to restore immediate motion alerts. If an object at night is often recognised later than the window (a car only identified once it is close), raise it.

---

## Tuning with your own footage

The defaults are generic. To tune them with evidence from *your* cameras, replay
a saved clip (or a folder of frames) through the same motion + object detectors
the live monitor uses:

```
python scripts/evaluate_detection.py --input clip.mp4 \
    --model models/yolo11n.onnx --labels models/coco.names --shadow auto
```

It reports the motion rate, changed-pixel-fraction distribution, per-label
detection counts and mean confidence, and per-frame timing - so you can pick
each area's motion trigger and the object **confidence** floor from real numbers instead of guessing. Pass `--annotate
<dir>` to write frames with the detection boxes drawn on, `--gated` to measure
the legacy motion-gated path, or `--json` for machine-readable output. It only
reads frames - nothing is written to the app database or config.

For evidence-based threshold selection, add a normalized ground-truth JSON file
with `--ground-truth`. The evaluator then reports class-aware precision, recall,
F1, AP@0.5, and mAP@0.5:0.95. It can also replay one dataset across several
confidence floors with `--confidence-sweep 0.25,0.35,0.45,0.55` and save the
comparison as JSON with `--output`. It can replay the **whole alerting decision**
(zone scope, N-of-M confirmation, the alert/record decision) with
`--post-pipeline --camera-config`, and compare the always-on and motion-gated
operating modes with `--scenarios`. See [Object Detection
Benchmarking](detection-benchmarking.md) for the annotation format, dataset
coverage guidance, metric definitions, and regression workflow.

### Diagnosing a missed detection on a running camera

When a camera did not alert on something you saw, the question is usually
*which stage dropped it*. `GET /api/live/detection-telemetry` (optionally with
`?camera_id=...`) answers that directly:

```json
{
  "last_cycle": {
    "inference_mode": "always_on",
    "camera_motion": false,
    "candidates": {"detected": 3, "after_motion_mode": 1, "after_zone_scope": 1,
                   "after_confirmation": 0, "alertable": 0},
    "rejected": {"motion_mode": 2, "confirmation": 1}
  },
  "totals": {"cycles": 412, "candidates_detected": 908, "candidates_alertable": 133}
}
```

If the camera is alerting correctly but *late*, the question is *which stage ate
the frame budget* - a different question with a different endpoint.
`GET /api/live/pipeline-timing` (same `?camera_id=` option) answers it:

```json
{
  "cycle":      {"p50": 71.4, "p95": 96.2, "max": 121.0, "count": 50},
  "unaccounted": {"p95": 3.1, "count": 50},
  "over_budget": false,
  "stages": {
    "motion_detection": {"p50": 4.1, "p95": 6.0, "max": 9.8},
    "preprocess":       {"p50": 1.8, "p95": 2.4, "max": 3.1},
    "inference":        {"p50": 41.0, "p95": 55.9, "max": 74.2},
    "postprocess":      {"p50": 2.2, "p95": 3.6, "max": 5.0},
    "tracking":         {"p50": 0.3, "p95": 0.5, "max": 0.9},
    "zone_rules":       {"p50": 1.1, "p95": 2.0, "max": 4.4},
    "event_persist":    {"p50": 9.0, "p95": 18.0, "max": 41.0}
  },
  "frame_read": {"p50": 2.2, "p95": 3.0, "max": 4.1},
  "pools":     {"clip_pool": {"pending": 0, "dropped": 0}, "enrichment_pool": {"pending": 0, "dropped": 0}},
  "scheduler": {"pending": 0, "running": 1, "max_workers": 2}
}
```

Read it like this:

- `p50` is the typical cycle; `p95`/`max` are what a person notices. A stage
  whose p50 is fine and whose p95 is not is the one causing intermittent lag.
- `preprocess`, `inference` and `postprocess` are the detector's own internal
  split. They have opposite fixes - inference scales with input size and
  precision, preprocessing is resize + letterbox overhead, postprocess is NMS -
  so never read them as one "inference" number.
- `unaccounted` is the gap between the measured cycle and the sum of its stages.
  It is the roadmap's **p95 cycle overhead < 10 ms** acceptance target, and it
  doubles as a completeness alarm: while `over_budget` is true, some stage is
  still unmeasured and the breakdown is not yet safe to act on.
- `frame_read` is sampled *before* the cycle begins, so a slow number there is an
  ingest/RTSP problem, not a detection problem.
- `pools` and `scheduler` are the backpressure view: a growing `pending` with a
  healthy `inference` p50 means work is queued behind the model, not inside it.

Without `camera_id` the stage percentiles pool every camera's samples and
`by_camera` keeps the per-camera view for attribution.

Read it as a funnel: `after_motion_mode` far below `detected` means the
still/moving filter is eating your subject (check the label's detection mode);
`after_confirmation` at zero with detections present means the N-of-M window is
never filling; a `camera_motion: true` in `last_cycle` means a PTZ move
suppressed the cycle and the behavioural engines were paused for it.

## Recommended setup for maximum reliability

Out of the box, Daygle runs object detection on **every** cycle, decoupled from motion (the [Always Run Object Detection](#always-run-object-detection) default) - the configuration that gives the most reliable object recall. This is worth understanding because it shapes how the layers interact:

1. **[Always Run Object Detection](#always-run-object-detection) is on by default.** YOLO runs every cycle regardless of motion, so an object is never hidden from the detector because the pixel-diff was quiet. Motion-only rules remain independent. This eliminates the "person stands still and disappears" gap, the slow/distant-subject gap, and the first-frames-after-reconnect gap. With it on, the **Periodic Scan** setting below is redundant (leave it at `0`).
2. **Use [Confirm Frames](#confirm-frames--confirm-window) = `2`** (Confirm Window `3`) when false-positive resistance is more important than minimum alert latency; the default is single-frame response.
3. **MOG2 motion keeps running** as an independent signal for motion-only zones and "any movement" alerts - it is simply no longer *gating* the object detector.

**On low-power hardware** (a Raspberry Pi or similar) that cannot run YOLO continuously, **disable Always Run Object Detection** to restore the CPU-saving motion gate: object detection then runs only when Layer 1 detects motion or a periodic scan is due. On that path, the trade is a small amount of recall (a subject that does not trip the motion gate - standing still, slow, distant, or low-contrast at night - can be missed) for a large CPU saving, and the **Periodic Scan** setting becomes the mitigation for stationary subjects.

---

## The background model

Layer 1 compares each frame against a learned background - a model of what the camera sees when nothing is happening. With the default **MOG2** engine each pixel is modelled as a mixture of Gaussians; with the legacy **Diff** engine it is a single exponential moving average. Either way, the adaptation speed is controlled by **Background Adapt Speed** (background alpha).

**Important behaviour (MOG2):** the model adapts every frame at **Background Adapt Speed** (background alpha), and MOG2 distinguishes a moving subject from a stopped one by how long each pixel stays changed:

- A subject that keeps **moving** lands on new pixels each frame, so no pixel is ever learned - it stays visible as motion the whole time it moves.
- A subject that **stops** (a car that parks, a person who stands still) sits on the same pixels, so it is gradually absorbed into the background over roughly `1 / background alpha` frames, and the motion signal returns to its baseline. This is why a parked car does **not** pin the motion bar at ~30% forever - it fades within seconds. (An earlier "freeze during motion" behaviour caused exactly that stuck-bar bug and has been removed; the legacy **Diff** engine still freezes and can show the old behaviour.)
- Recording continuity for a subject that stops is handled by **Minimum Post-Event Seconds** / **Keep Recording After Motion**, not by holding the motion signal.

Because a stopped subject fades from *motion*, catching it while it's still there is the job of object detection (Always-On, or the **Periodic Scan** below).

---

## Periodic scan

When set to a non-zero value, the system forces a full YOLO scan every N seconds regardless of what Layer 1 says.

This solves the standing-still problem: even if a person has been absorbed into the background model and Layer 1 is quiet, YOLO runs on schedule and can still detect the person standing there.

**What fires on a periodic scan:**
- Object rules (person, car, etc.) - yes, as normal
- Motion zone rules - **no**. Since no pixel motion was detected, the motion confidence is zero and motion rules stay silent.

**When to use it:**
- Set to `30` - `60` seconds if you need to track whether someone remains present in an area
- Set to `120` seconds or higher if CPU is limited and you mainly care about the moment of entry
- Leave at `0` (disabled) if you only need to detect activity, not sustained presence

It does nothing while **Always Run Object Detection** is on (the default): every
check already runs YOLO.

---

## Per-object still / moving detection

By default YOLO reports every object it can recognise, whether the subject is
walking down the drive or parked in it. The **Objects** page
(`/detection`, admin) lets you decide, per object class, whether detections
should count when the subject is **moving**, **still**, or **both** (the
default). This is a separate knob from the motion gate: it does not change
when YOLO *runs*, only which detections become events, recordings, and
alerts.

**How "moving" is decided.** Each cycle already computes the Layer-1 motion
diff mask. An object whose bounding box overlaps a meaningful share of changed
pixels is *moving*; otherwise it is *still*. A subject that stops (a parked
car, someone standing still) is absorbed into the background model over
roughly `1 / background alpha` frames and naturally reads as still,
while a subject that keeps moving lands on fresh pixels every frame and stays
moving. When no pixel change was measured at all (the first frame after a camera
reconnect), the detection is treated as still.

**Animals that sit down.** A cat that walks in and then sits still would
otherwise stop counting the moment it stops, often before it was confirmed. So
under **Moving Only**, an animal that was seen moving keeps counting for up to
60 seconds after it last moved, for alerts and recordings alike, as long as its
box still shows something that was not there before it came. It keeps its
**`Still`** tag, and playback logs give `settled` as the basis. Part of a parked
car that the detector mistakes for a cat was there all along, so it stays
ignored. This applies to the built-in animals and to labels added to the
*Animal* group; an animal that was already sitting there when it was first seen
does not count (use **Moving & Still** for that).

**Settings.** The page has a **Default Mode** selector (`Moving Only`,
`Moving & Still`, or `Still Only`) plus one row per label the loaded
model can identify, each with `Inherit` (use the default) or an explicit
override. The **Effective** column shows what actually applies. Settings are
global (all cameras) and stored in the database. The default is **Moving
Only**; choose **Moving & Still** to restore the historical behaviour of
counting every detected subject.

**Seeing the classification.** Every detection now carries its classification:
when the live view's object overlay is on, each box label is followed by a
small **`Moving`** (teal) or **`Still`** (amber) tag, and the same tag replays
on the timeline / recordings playback overlay. Email and push notifications
for the alert also report it with a **State: Moving** / **State: Still** line
in the body (and a State row in the email table), so you know at a glance
whether the object was moving or standing still when it triggered. The tag
comes from the same Layer-1 diff-mask decision the filter uses, so what you
see on the feed is exactly the decision being applied. Motion-zone boxes,
sound alerts, and older recordings recorded before this feature have no tag.

**What the Live page shows.** The Live overlay and its AI Detection Status card
show only objects your settings ask for: an object rule on the camera matches
the object, where it is and how sure the detector is, and its Detection Mode
allows it. A parked car set to **Moving Only** is not drawn, and neither is a car
outside every zone that watches cars. An object that matches is drawn straight
away, also while it waits for a second sighting or for a moving camera to
settle. It keeps its box for up to three seconds after it stops or the detector
is less sure of it, so a slow walker does not blink. A camera without object
rules shows everything it detects.

Clip playback leaves out the same still objects, for recordings you already have
too. To see what was found and left out, open a recording's detection log, where
**Show Dropped Boxes on the Video** draws them.

**Still alerts ("still for N minutes").** Each row also has a **Still alert
after (min)** field. When set, the monitor watches how long that object has
been detected **continuously still** (its pixels absorbed into the background
model - a package left in view, a pet that settled down, a car parked in the
frame) and fires a one-shot alert the first cycle the streak passes N minutes:

- The alert creates a normal event with a snapshot, links a recording when the
  camera can record, and writes an alert-history row named `Still for N min:
  <object>`, so it shows up on the timeline / dashboard / audit log like any
  other alert.
- Existing zone rules still apply: if the still object sits inside a monitored
  zone with an email/push rule for that label, that rule notifies normally -
  no extra per-label notification setup is needed.
- The streak is label-level (two still packages of the same class share one
  count) and resets the moment the subject moves again or leaves the frame, so
  a fresh still run can alert again later. The dashboard and events list badge
  alerted events with an amber **Still N Min** pill.

Typical use: a delivery spot - set `package` (or `person`) to **Still alert
after 10 min** so a package that has been sitting for ten minutes alerts,
while a person just walking past never does. Combine with the Detection Mode
`Still Only` when you only care about stationary subjects.

**Typical use:**

- A driveway camera where a parked car would otherwise fire `car` events
  constantly: set `car` to **Moving Only** - a car arriving or leaving still
alerts, one left in view does not.
- A camera watching a spot where people routinely stand still (a doorway, a
  counter): set `person` to **Still Only** if you only care about loitering.
- A low-traffic scene where every detected object is interesting: set the
default to **Moving & Still** so moving and stationary subjects both count.

This filter applies to **object** detections only (Layer 2). Per-zone
**motion** rules (Layer 3) are a separate pixel-diff axis and are never
filtered, so a "car moving only" setting does not silence a "motion in the
driveway" zone rule.

---

## Settings reference

All of these live under **Settings → Detection & Live → Live Performance**. The motion engine settings are grouped under the **Advanced Motion Engine** disclosure on that card, with plain names: **Ignore Small Light Changes** (pixel threshold), **Clean Up Speckle Noise** (denoise), **Ignore Shadows** (shadow suppression), **Background Model** (MOG2; the legacy Simple Difference is only listed while a setup still uses it), **Background Adapt Speed** (background alpha), **Wake-Up Threshold** (gate fraction), **Motion Score Scale** (scale fraction), **Periodic Scan Interval**, and **Analysis Width / Height** (motion frame size). How much movement counts as motion is not set here; it is each area's trigger on the Zones page. The card's **Reset Defaults** button refills the form with the built-in defaults; nothing is applied until you press **Save**.

These remain the global defaults. The card groups them as **Detection Timing**, **Confirmation**, **Object Detection**, **Events** and **Live View & Display** (the last group only affects the Live page and video decoding, not what is detected).

### Camera profiles

Each camera runs a **Day** profile and a **Night** profile: named sets of detection settings that override the global defaults for that camera. Profiles are managed on **Settings → Camera Profiles** and chosen per camera with the **Day Profile** and **Night Profile** dropdowns on **Cameras → Edit Camera → Advanced**, next to **Active Profile** and **Automatic Selection** (Manual, Schedule, Solar or ONVIF IR state).

- **Profiles are linked.** A camera stores which profile it uses; editing a profile updates every camera that uses it, straight away. To tune one camera differently, **Duplicate** the profile and choose the copy for that camera.
- **Global Default** is the profile with no changes: every value follows Detection & Live.
- **Built-in profiles** (separate Day and Night versions of **Cat / Small Animal**, **Balanced**, **Maximum Recall**, **Low CPU**, **Night / IR** and **Fast Motion**) are read-only; **View** shows their values and **Duplicate** makes an editable copy. Your own profiles can be edited and deleted; a profile a camera still uses cannot be deleted.
- A profile can set background detection, detection and face intervals, detection frame rate, adaptive cadence, confirmation frames/window/IoU, always-run object detection, periodic scans, region boost, tiling, low-light enhancement, second look, the pixel-change threshold, speckle clean-up, shadow suppression and the motion-frame size. A value set in a profile overrides the global one either way: for example **Background Detection** set to *Enabled* runs even when the global setting is *Disabled*. A field another one makes irrelevant is dimmed with the reason under it (Periodic Scan while Always Run Object Detection is on; Confirm Window and Confirm Location while Confirm Frames is 1).
- Profiles never carry the motion-engine values that moved to the global Advanced Motion Engine (Wake-Up Threshold, Motion Score Scale, Background Adapt Speed, Background Model). A per-camera value for one of these, stored by an older version, is cleared, so every camera follows the global Advanced Motion Engine.

**Upgrading.** On the first start after the upgrade, every camera keeps its detection settings: a mode with no values is linked to Global Default, a mode whose values match a profile is linked to it, and any other mode gets a new profile named after the camera (for example *Driveway (Night)*). Cameras with identical values share one profile.

The built-in Day profiles set **Ignore Shadows** to *Auto*, and the Night profiles set it to *Off* because IR frames carry no colour. **Cat / Small Animal**, **Maximum Recall** and **Night / IR (Night)** turn **Second Look** on; the others turn it off. Every built-in profile sets **Low-Light Enhancement** to *Off*: it did not find more in tests (see below). Cameras already on a built-in Night profile that used *Auto* switch to *Off* at the first start after the upgrade; your own profiles keep their setting. **Adaptive Cadence** is off for **Fast Motion**, **Maximum Recall** and **Cat / Small Animal (Night)**, because short visits must not wait out a stretched interval. **Cat / Small Animal** compares movement at 640 × 480: at 320 × 240 the speckle clean-up can erase a distant cat, and **Region Boost** then has nothing to zoom in on.

Profile selection can be manual, schedule-based (Day Starts / Night Starts in the camera's timezone), driven by the camera's ONVIF IR state, or solar - sunrise/sunset recalculated daily from the camera's coordinates and timezone. A camera that has both coordinates and a timezone is switched to solar automatically (and returns to manual if the location is cleared), so the manual, schedule and ONVIF modes are for cameras without a complete location.

### Motion Engine

Selects the background-subtraction algorithm. **MOG2** (default, recommended) is an adaptive Gaussian-mixture model that handles gradual light changes, swaying foliage, and cast shadows. **Diff** is the legacy single-frame adaptive-background model; it is also used automatically when the OpenCV build lacks MOG2.

Default: `MOG2`

### Denoise

Morphologically cleans the changed-pixel mask (open then close) to remove isolated single-pixel sensor noise and consolidate motion into solid regions. Leave enabled unless you are deliberately trying to catch sub-pixel-scale changes.

Default: `Enabled`

### Shadow Suppression

Rejects MOG2-classified cast shadows so a moving shadow does not register as a **motion** alert. **MOG2 only** (has no effect with the Diff engine). This setting filters Layer 1 pixel motion; it does **not** filter Layer 2 YOLO object detections. With **Always Run Object Detection** enabled (the default), YOLO still evaluates every frame and can report a low-confidence object in a static shadow. Tri-state:

- **On** (default) - always reject shadows from motion alerts.
- **Off** - never reject; use on very dark or IR scenes where a genuine subject can be misread as a shadow and dropped.
- **Auto (day only)** - reject shadows only while the scene is bright, and automatically stop at night/IR (when the frame's mean brightness drops below the night threshold). Best for a camera that runs colour by day and IR by night without manual switching.

If a snapshot is labelled with an object such as `Cat 35%` while the motion status is quiet, that is an object-detector result, not a shadow-suppression failure. Raise that object's rule minimum confidence, remove the object rule, or disable **Always Run Object Detection** if you prefer object inference to run only after motion.

Default: `On`

### Motion-Region Boost

Full-frame YOLO downscales the whole image to the model's input size, so a
subject that is only a few pixels far from the camera can fall below the
detector's resolution. With this enabled, after the full-frame pass the detector
is **re-run zoomed into each moving region** (derived from the motion diff mask),
and the crop detections are mapped back and merged (de-duplicated by IoU). A
distant person in one corner is then detected at much higher effective
resolution.

Up to six separate moving areas get a close-up, largest first, and small ones
near each other share one. A small animal is therefore still looked at while
bushes move in the wind. An animal walking straight at the camera changes only
its narrow outline, so a few small patches are enough for a close-up; a single
speck of noise is not. An animal that walked in and sat down keeps its close-up
for up to a minute after it last moved, or until it is gone.
Cost scales with the number of areas (a few extra
inferences, more on a busy scene),
so it's off by default; enable it on cameras watching a large area where
subjects appear small, ideally after checking the benefit with
`scripts/evaluate_detection.py`.

Default: `Disabled`

### Tiled Inference

Motion-Region Boost only zooms into regions that **moved**, so it can't help a
small subject that is **stationary** (a person standing still far down a
driveway, someone crouched behind a parked car). Tiled inference closes that
gap: it splits the whole frame into an overlapping grid (**2×2**, **3×3**, or
**4×4**) and runs the detector on **every tile each cycle, regardless of
motion**, so a distant subject in any tile is detected at that tile's higher
resolution - moving or not. Tile detections are mapped back and merged with the
full-frame pass (IoU de-dup); tile detections that come out large are dropped
(a big object is already caught full-frame, and this avoids fragmenting it), and
so are objects cut off by a tile's edge (the next tile shows them whole).

Cost is one inference per tile (3×3 = 9× per cycle), so it's off by default and
best on cameras covering a **large or deep area**. On a tight/doorway view where
subjects are already large, leave it off - Motion-Region Boost (or nothing) is
enough. Validate the recall gain against the cost on a real clip first:

```
python scripts/evaluate_detection.py --input clip.mp4 --model models/yolo11n.onnx --tiling 3x3
```

Default: `Off`

### Low-Light Enhancement

YOLO models learn mostly from daylight photos, so a dark night frame or a flat
grey IR frame hides a subject that a person can still pick out. With this on,
the copy of the frame handed to the object detector gets a local contrast boost
(CLAHE) first: colour frames on their lightness channel, IR frames on their grey
channel. Snapshots, recordings, the motion model and face recognition all keep
the original picture, and boxes map back unchanged.

- **Off** - the detector always sees the raw frame (default).
- **Auto (Dark Frames Only)** - enhance only while the frame's average
  brightness is below 50/255, the same "night" line the motion engine uses for
  Ignore Shadows = Auto. Daytime frames pass through untouched.
- **Always** - enhance every frame, for a camera that is always dim.

The cost is a few milliseconds per cycle on a 1080p frame. CLAHE can also lift
sensor noise into texture, so compare a night clip with it on and off before
leaving it on (see `docs/detection-benchmarking.md`). Setting it in a camera's
**Night Profile** only is a good way to try it. On labelled photos darkened to
look like night it did not find more: no difference on grey IR frames, and a few
percent fewer objects on dark colour frames. Real night footage can differ.

Default: `Off`

### Second Look

A small, dim or partly hidden subject can score just below the camera's
inference threshold on the full-frame pass. Second Look re-checks those
near-misses. Individual zone rules still apply their own thresholds later.

1. The full-frame pass keeps candidates down to 60% of the inference threshold
   (0.5 becomes 0.3), with a floor of 0.05 unless the threshold is already lower.
2. For each near-miss with a label and position some rule on this camera
   watches, the full-resolution frame is cropped around the box with context,
   and the detector runs on the crop and on a mirrored copy of it.
3. Both views must detect the same label at the same spot, and their average
   confidence must clear the inference threshold. The re-checked box and score
   are recorded with `second_look`.

Every other sub-threshold detection is dropped, so nothing below the threshold
reaches the overlay, events or alerts. At most two near-misses are re-checked per
cycle (strongest first), so the extra cost is at most four inferences, and only
on cycles that have a near-miss. One that failed in the last 10 seconds and has
not moved goes behind the others, so parked cars do not keep a fainter subject
from being re-checked. It composes with Low-Light Enhancement (the
re-check uses the enhanced frame) and with Region Boost / Tiling.

Default: `Disabled`

### Always Run Object Detection

When enabled (the default), YOLO object detection runs on **every** detection cycle regardless of motion, so a still, slow, or low-contrast subject is never hidden from the detector (see [Recommended setup for maximum reliability](#recommended-setup-for-maximum-reliability)). Disable it to restore the CPU-saving motion gate - object detection then only runs when the motion gate fires (or a periodic scan is due) - on low-power hardware that cannot run YOLO continuously. Motion detection continues to run independently either way.

Default: `Enabled`

### Detection Interval (s)

How often each camera is checked. At `0.5` seconds, each camera is checked twice per second. Lower values mean faster alerts but more CPU usage.

Default: `0.5`

### Face Detection Interval (s)

How often the **secondary face model** scans the frame, independently of the
Detection Interval above. When a face model is enabled alongside an object
model, both scan the same frame, so a face pass on every cycle roughly doubles
per-cycle inference cost.

Two rules govern when the face model runs at all:

- **Cameras with nothing to do with faces never run it.** A camera skips the
  pass entirely unless it has an enabled face-detection rule (per-person or the
  stranger/`_unknown` rule), an enabled zone `face` object rule, or face
  recognition switched on with a loaded model - the last of which keeps
  identity names on events and unknown-face captures for review working.
- **Cameras that do use faces run it on this interval.** Object detection keeps
  the Detection Interval above and its sub-second alert latency; face rows
  (overlays, face events, face-rule alerts) simply appear at this cadence.

Raising it is the cheap way to cut GPU use on deployments where face alerts do
not need sub-second latency. Note that a face rule paired with **Confirm Frames**
above 1 should be checked afterwards: a face is only present on the cycles the
face model runs, so a long confirm window over a slow face cadence may never be
satisfied.

The value is also available per camera (and per Day/Night profile) on the camera
edit form, so a busy daytime profile can keep object detection fast while the
night profile stretches the face pass.

Default: `1` (1 Hz - half the face-model cost of the 2 Hz object default)

---

### Confirm Frames / Confirm Window

A temporal "N of the last M" gate that suppresses an object until it has been
seen in several consecutive detection cycles. It reduces single-frame false
positives (a flicker briefly misread as a `cat`, a `person`, or any other
class) without raising your confidence thresholds, so you can keep a lower
per-label confidence and still avoid noise.

- **Confirm Frames** is *N* - how many recent detection cycles must contain the
  object's label before it can alert or record. `1` disables the gate (react on
  the first frame, the historical behavior).
- **Confirm Window** is *M* - how many recent cycles the count looks back over.
  Only applies when Confirm Frames is above `1`, and is automatically clamped up
  to at least Confirm Frames.

The gate applies to every object label uniformly, and counts only cycles that
actually ran YOLO (with the default always-on mode, a quiet frame can still run YOLO; with the motion gate enabled it is skipped and does not count).
It runs *after* zone/label filtering, so the window only tracks objects the
camera is configured to care about. Motion rules are gated separately and are
unaffected.

An object the tracker has already seen on Confirm Frames checks is confirmed
straight away, even when some of those sightings never reached the gate (for
example a fast car whose first box was judged still and dropped by Moving
Only). A car that crosses the frame in three checks would otherwise lose one
of them and could go unconfirmed.

Sightings of the same object under another label of a shared
[label group](ai-detection.md#umbrella-group-labels) count towards each other. At night an IR-lit cat can read as
`person`, then `bird`, then `dog` on successive checks, so no single label
repeats. A `bird` and then a `dog` in the same place (boxes overlapping by at
least 30%, or by Confirm Location if that is higher) now confirm as one object,
because both are in the `animal` group. The detection keeps the label it
was given on that check. Labels that share no group (a `person` and a `cat`)
never count towards each other, and a group member elsewhere in the frame
never counts. In a recording's **Detection Log**, an object confirmed this way
reads *confirmed by label group*.

**Default: `1` / `1`** (single-frame response). This minimizes first-alert latency
for people entering view. Set Confirm Frames to `2` and Confirm Window to `3` to
filter one-frame false positives; that adds roughly 0.5-1s at the default
detection interval. Raise it to `3` for very noisy scenes.

---

### Skip Confirmation Above

A detection scoring at least this confidence counts on its first sighting,
without waiting for Confirm Frames. Borderline detections still have to be seen
again. False detections (a shadow read as a person, foliage read as a cat) are
almost always borderline, while a real person or car in clear view usually
scores well above 80%, so a clear sighting no longer waits a check, and an
object only in view for one check (a fast car) still counts.

- **0** (default) turns it off: every detection is confirmed.
- **0.80** is a good starting value. If something wrong gets through, raise it.
- Only applies when Confirm Frames is above `1`.
- It only changes confirmation. Second Look, zones, Moving Only / Still Only and
  AI verification all still apply: an alert from a rule with AI verification is
  still checked by the vision model before you are notified.
- In a recording's **Detection Log**, an object let through this way reads
  *confirmed by confidence*.

---

### Confirm Location (IoU)

An optional *spatial* requirement layered on top of Confirm Frames. By default
the confirmation gate only counts how many recent cycles contained the object's
**label** - so a label that keeps reappearing anywhere in frame is confirmed
even if each appearance is in a completely different spot. Confirm Location adds
the missing "same place" check: a label is confirmed only when its box overlaps
a same-label box from the confirmation window by at least this
[IoU](https://en.wikipedia.org/wiki/Jaccard_index) (Intersection-over-Union).

- **`0`** (default) - off. Label-only confirmation, the historical behavior.
- **`0.1`-`0.3`** - require the object to persist in roughly the same place. A
  genuine subject barely moves between cycles at the 2-4 Hz detection cadence,
  so a modest overlap is easy to clear.

**Why this helps with rain, snow, and night-vision noise.** On an IR / low-light
camera, rain and snow streaks, sensor noise, and wind-blown foliage make the
object detector emit weak, *jittery* boxes - a spurious `cat` or `person` that
lands in a different part of the frame each cycle. Those ghosts can still satisfy
label-only confirmation (the label repeats), but they never overlap themselves
from one cycle to the next, so a small Confirm Location threshold filters them
out while leaving a real, stationary-ish subject untouched.

- **A tracked object that moves still confirms.** A person or car crossing the
  frame can move further than its own width between checks (checks can be ~2s
  apart on a quiet camera), so its boxes never overlap. When the object tracker
  matched it to the same object in an earlier check (same tracker id), that
  check counts too. Rain and snow ghosts keep no tracker identity, so they are
  still filtered.
- Only applies when Confirm Frames is above `1`; `face` detections and any
  detection without a box bypass the spatial test and fall back to label-only
  confirmation.
- Pairs well with raising [Ignore Small Light Changes](#ignore-small-light-changes-pixel-threshold) to
  `40`-`60` on IR cameras and setting a sensible per-object **Confidence**
  threshold on the Zones page.

**Tuning tip:** If a camera fires false `cat` / `person` alerts in rain or at
night, set Confirm Location to `0.2` (with Confirm Frames `2`-`3`). Lower it
toward `0.1` if a real subject is still occasionally suppressed; the recording's
Detection Log shows such drops as *Not confirmed yet (… in the same place or as
the same tracked object)*.

Default: `0` (off)

---

### Periodic Scan Interval (s)

How often a full YOLO scan runs regardless of pixel-diff motion. Set to `0` to disable.

See the [Periodic scan](#periodic-scan) section above.

Default: `0` (disabled)

---

### Ignore Small Light Changes (pixel threshold)

How much a single pixel's intensity must change (on a 0-255 scale) to be counted as a changed pixel. The setting offers **Low** (15), **Medium** (30) and **High** (50), or **Custom** for any value. This is one of the three motion settings a camera's Day / Night profile can override, alongside **Clean Up Speckle Noise** and **Ignore Shadows**, because night and IR noise genuinely differ between cameras.

- **Too low:** Sensor noise, IR flicker, and minor lighting changes trigger the gate constantly
- **Too high:** Subtle or distant motion is missed

Default: `30`

**Tuning tip:** On IR or night-vision cameras, choose **High** (or a custom `40`-`60`), often just in the camera's Night profile, to filter out sensor noise.

---

### Wake-Up Threshold (gate fraction)

The minimum fraction of the **whole picture** that must change before a check counts as having motion at all. `0.005` means 0.5% of the thumbnail pixels must exceed the pixel threshold. It decides when object detection wakes up if *Always Run Object Detection* is off. Whether an area records or alerts is decided by that area's own trigger on the Zones page.

- **Too low:** A flickering light in one corner of the frame triggers the gate constantly
- **Too high:** Small or distant subjects (a person at the far end of a long driveway) are missed

Default: `0.005`

**Tuning tip:** For a tree or flag that keeps an area firing, raise that **area's trigger** (or move the area away from it) rather than this whole-picture value.

---

### Motion Score Scale (scale fraction)

The pixel change fraction that maps to 100% motion confidence. At `0.03`, if 3% of pixels changed, confidence is 1.0. At 1.5%, confidence is 0.5.

This does not affect when an area with a trigger fires. It only sets the confidence score stored on motion events (and, for an area not yet converted to a trigger, the old Sensitivity maths).

Because confidence is capped at 100%, most real movement scores 100%. The Recordings, Events, Snapshots and Timeline pages therefore show the **share of the zone's pixels that changed** on the Motion pill (for example **Motion · 4.2%**) rather than the confidence. Hover the pill to see what the number means. Motion saved before this was added has no stored share, so those clips still show the confidence.

- **Lower:** More sensitive confidence scoring - small movements get higher scores
- **Higher:** Only large, obvious movements score close to 1.0

Default: `0.03`

---

### Background Adapt Speed (background alpha)

How fast the background model adapts to scene changes when no motion is detected. `0.05` means each new frame contributes 5% to the background.

- **Higher:** Background adapts faster - a light turning on is absorbed quickly, but a stationary subject is also absorbed more quickly
- **Lower:** Background adapts slowly - more stable, but it takes longer to settle after a genuine scene change (lighting shift, camera moved)

Default: `0.05`

---

### Analysis Width / Analysis Height (motion frame size)

The size in pixels of the thumbnail used for the Layer 1 pixel-diff. Larger dimensions give finer per-zone precision but cost more CPU on every frame.

**Important:** changing either value resets every camera's background model, so the gate re-learns the scene on the next few frames.

Defaults: `320` × `240`

---

## Tuning for common situations

### Noisy IR / night-vision camera

Symptom: YOLO runs constantly, live detection status shows "motion detected" on every quiet frame.

1. Set **Ignore Small Light Changes** to **High** (in the camera's Night profile if only nights are noisy)
2. If an area still fires, watch its *Highest in the Last 10 Minutes* on a quiet night and raise that area's trigger just above it, or set **Must last** to 3 checks
3. Save and watch the live meter - the area should read **Quiet** during quiet periods

---

### Missing detections of distant subjects

Symptom: A person at the far end of the driveway isn't triggering alerts.

1. Draw a smaller area around where the subject appears - a distant person is a much larger share of a small area
2. Lower that area's trigger (**Sensitive** or **Very sensitive**)
3. Set **Ignore Small Light Changes** to **Low** - subtler pixel changes count
4. Consider also lowering the object rule's **min confidence** in zone settings

---

### Person stands still and disappears from detection

Symptom: Alerts fire when someone enters but stop after they stand still for a few minutes.

Enable **Periodic Scan Interval** - set to `30` or `60` seconds. YOLO will continue running on schedule and will detect the stationary person.

---

### Tree or flag constantly triggering motion

Symptom: A waving tree or flag in the corner of frame keeps triggering motion alerts even with nothing happening.

1. Watch the area's *Highest in the Last 10 Minutes* while only the tree moves, then raise the area's trigger above it (for example **Relaxed**)
2. Alternatively, adjust the area's outline on the Zones page to exclude that corner of the frame

---

### Lights turning on/off causing false motion

Symptom: Motion fires when a room light turns on, even with no person present.

This is correct behaviour - lights genuinely change a large fraction of pixels. Two options:
- Set **Ignore Small Light Changes** higher so minor brightness changes don't count
- Use a zone that only covers the area you care about (a doorway, not the whole room), and set object rules rather than motion rules so only identified people/objects trigger alerts

---

## How the layers interact - example timeline

The timeline below shows the **default** configuration: **Always Run Object
Detection is ON**, so Layer 2 runs on every cycle and never waits on Layer 1.
A second timeline shows the same scene with the motion gate restored, which is
what you get after disabling that setting.

### Default (always-on object detection)

```
00:00  Camera is quiet. Background model is stable.
       Layer 1: no motion ✓
       Layer 2: YOLO runs (always-on) → nothing found
       Layer 3: silent (no pixel motion in any zone)

00:05  Person enters frame and walks toward door.
       Layer 1: motion detected (confidence 0.72)
       Layer 3: motion zone rule fires → motion alert ✓
       Layer 2: YOLO runs → "person 91%" → person rule alert + recording starts ✓
       Background model: FROZEN (motion detected)

00:20  Person reaches door and stops. Stands still.
       Layer 1: pixel diff drops below gate → no motion
       Layer 3: silent (no pixel motion in any zone)
       Layer 2: YOLO STILL RUNS → "person 89%" → detection continues ✓
                (this is the "person stands still and disappears" gap being closed)
       Background model: starts slowly adapting toward stationary person

03:00  Person leaves frame.
       Layer 1: motion detected briefly as they exit → alert fires
       Layer 2: YOLO runs → nothing found → detections stop

03:30  Scene is quiet again. Background resets to empty doorway.
```

Note what the always-on timeline does **not** need: a periodic scan. Every
stationary-subject case above was caught by a normal cycle. If you use the
default, leave **Periodic Scan Interval** at `0`.

### Motion-gated mode (Always Run Object Detection disabled)

The same scene on a low-power host that cannot run YOLO continuously. The trade
is recall: a subject that never trips the pixel gate can be missed between scans.

```
00:00  Camera is quiet. Background model is stable.
       Layer 1: no motion
       Layer 2: SKIPPED (motion gate closed) ✓

00:05  Person enters frame and walks toward door.
       Layer 1: motion detected (confidence 0.72) → gate opens
       Layer 3: motion zone rule fires → motion alert ✓
       Layer 2: YOLO runs → "person 91%" → person rule alert + recording starts ✓

00:20  Person reaches door and stops. Stands still.
       Layer 1: pixel diff drops below gate → no motion
       Layer 3: silent
       Layer 2: SKIPPED - the person is now invisible until something changes
       Background model: starts slowly adapting toward stationary person

00:50  (Periodic scan = 30s - fires at 00:50)
       Layer 1: still quiet (person's zone shows near-zero pixel diff)
       Layer 2: FORCED YOLO scan → "person 88%" → detection continues ✓
       Layer 3: silent (no pixel motion in any zone)

01:20  (Periodic scan fires again)
       Layer 2: FORCED YOLO scan → "person 84%" → detection continues ✓

03:00  Person leaves frame.
       Layer 1: motion detected briefly as they exit → alert fires
       (Next periodic scan: YOLO finds nothing → detections stop)
```

**Periodic Scan Interval is the mitigation for stationary subjects in this mode,
and it is load-bearing**: set it to `0` on a motion-gated camera and a person
who stops walking simply stops being detected.

---

## Zone motion rules vs object rules - when to use each

| Use a **motion rule** when… | Use an **object rule** when… |
|---|---|
| You want to know anything moved, regardless of what it is | You only want alerts for specific things (person, car, etc.) |
| You need the fastest possible alert (fires before YOLO finishes) | You need to avoid false alerts from animals, shadows, or lights |
| CPU is very limited and you want minimal YOLO calls | Accuracy matters more than speed |
| You're monitoring a restricted area where any movement is suspicious | You're monitoring a public area with lots of expected background activity |

You can combine both on the same zone - the object rule is authoritative when YOLO identifies the subject, while the motion rule remains available as a fallback for movement that has no matching object.

---

## Known limitations

### Per-zone pixel-diff and the fallback path

Motion confidence is computed independently for each zone from the changed pixels inside that zone as it is drawn. Movement in Zone A does not inflate Zone B's confidence score, and movement just outside a drawn shape does not count towards it. "Trigger when X% of this zone moves" is a share of the shape's own area, so a trigger tuned before shapes were measured this way fires on slightly smaller movement; raise it if a shaped zone becomes too eager. Rectangular zones read as they always did.

When a zone fires, the green overlay box on snapshots, events and playback surrounds the main thing that moved, not the whole zone and not every scattered change in it:

- Patches of change close together (a shirt and legs, a bonnet and a boot) are boxed as one subject. Movement further away, such as a bush in the wind, still counts towards the zone's trigger but does not stretch the box.
- Pixels where only the light changed are left out, so the box goes around a car rather than the ground its headlights light up. A beam can also wash the ground out completely. While headlamps are in view and the box would be much larger than a car, only what changed since the check before is boxed, because lit ground stays lit while the car moves on. When the beam itself is still sweeping, the box goes around the lamps, so it can be smaller than the car for a moment. Rain and insects shining in the infrared light are not taken for headlamps. This only affects where the box is drawn, never whether motion is found.
- In a zone drawn as a shape, only movement inside the shape is boxed.

Without a diff mask (first frame, fail-open, forced scan) the box falls back to the zone's full rectangle. On playback, a motion box is hidden when a moving object's box explains it, but not by a parked car or a resting animal.

This per-zone path requires the internal diff mask - a 240×320 boolean array produced by the background comparison. In rare error conditions (first frame after startup, numpy exception), the diff mask is unavailable and the system falls back to the frame-wide confidence score for all zones. The fallback is temporary and resolves on the next frame.

### Shadows and light reflections

With the default **MOG2** engine and **Shadow Suppression** on, cast shadows are classified separately and dropped, so a person's moving shadow no longer triggers Layer 1 by itself. This does not prevent the independent YOLO pass from producing a false object label: **Always Run Object Detection** is enabled by default, and YOLO can still label a texture or shadow edge as (for example) `cat` at low confidence. A hard-edged shadow or a headlight sweeping a wall can also be misread as motion, and on very dark/IR scenes shadow suppression can occasionally drop a genuine subject (disable it there).

**Workaround:** Keep **Shadow Suppression** on for daytime/colour scenes; set **Ignore Small Light Changes** higher to filter minor brightness changes; and use zone geometry to avoid placing motion zones in areas prone to shadows or reflections. For false object labels, raise the matching object's minimum confidence (the screenshot's `Cat 35%` should not pass a rule configured above 0.35), or disable **Always Run Object Detection** to restore motion-gated inference. Using object rules (person/car) instead of motion rules still avoids motion-only shadow alerts, but it cannot make a low-confidence YOLO classification correct.

### The camera changing its own brightness

Someone close to an infrared camera makes it dim the whole picture (*Smart IR*, auto exposure), and brighten it again once they have left. That is not motion. When at least 85% of the picture gets brighter or darker together and still shows the same scene, Daygle works out what each brightness turned into and only counts the pixels that did something else. A person or animal there at that moment still counts, although a faint one can take a check longer. A light on part of the picture, such as headlights, still counts, and so does a covered lens.

If a camera's infrared keeps flickering, a fixed infrared level in the camera's own settings gives steadier pictures as well.

### First frame after startup or camera reconnect

When the app starts or a camera reconnects after an outage, the first delivered frame becomes the baseline background. If a person is already standing in the scene at that moment, the **motion gate** will not report them until they move - but with the default **Always Run Object Detection**, Layer 2 runs on that very cycle and identifies them anyway, so no wait is needed. On a motion-gated camera, the **Periodic Scan** setting is the mitigation: the first scheduled scan runs YOLO regardless of the gate and will detect anyone present.
