# AI Object Detection Guide

Daygle AI Camera runs ONNX YOLO models to detect objects in camera frames. All
of the object-detection engine is configured under **Intelligence → Models**,
an admin-only section with one tab row: **Object Models** (`/models`, the
detector status and the object model library), **Face Models**
(`/models/faces`), **Camera Models** (`/models/cameras`), **Sound Model**
(`/models/sound`) and **Settings** (`/models/settings`, the detector settings).

This guide explains the model library, the detector settings, and the advanced
tuning options. For how object detection fits together with the motion gate and
zone rules, see [motion-detection.md](motion-detection.md).

---

## Object Detection Status

The status card at the top of **Object Models** shows the live detector state
and quick diagnostic actions.

- **Object Detection** - *Running*, *Disabled*, *Model missing* or *Model
  failed*.
- **Model** - the active model name and its file path.
- **Resolution** - the input size the loaded model expects.
- **Close-Ups** - widescreen models only: the square model that runs the
  close-ups (see [Widescreen models](#widescreen-models)).
- **Precision** - the precision actually running. If a requested precision
  fell back (for example INT8 or FP16 dropping to FP32), the requested value is
  shown alongside so silent fallbacks are visible.
- **Device** - the device inference is actually running on (for example CPU or
  CUDA), so a fallback from the GPU shows here.
- **Last Detector Error** - only shown when there is an error to report.

Action buttons:

- **Check Model** - verifies the configured model and label files resolve.
- **Reload Detector** - rebuilds the detector session with the current settings.
- **Test Detector** - runs a one-off inference to confirm the pipeline works.

---

## Model library

### Object models

The model library lists the supported YOLO models across three families. Larger
models are more accurate but use more CPU/GPU per frame.

| Family | Notes |
|---|---|
| **YOLOv8** (n/s/m/l/x) | Traditional NMS-based detection. Broad compatibility. |
| **YOLO11** (n/s/m/l/x) | Refined backbone/neck - faster than YOLOv8 with better accuracy, ~22% fewer parameters. |
| **YOLO26** (n/s/m/l/x) | End-to-end **NMS-free** detection. Up to ~43% faster CPU inference; the model head dedupes its own boxes. |

Each card shows the approximate download size, install state (Available,
Installed, or Active), the exported resolution, and the installed version. The
server's recommended model also carries a **Recommended** badge.

Actions per model:

- **Download** - export and install the model. Pick a resolution first (320
  "Fast" through 1280 "Max"; 640 is the default). Higher resolutions are more
  accurate on small/distant objects but slower per frame. YOLO26 models default
  to a 768 input size. Downloading never changes the default model: the
  operator picks what runs with **Use**, or per camera on `/models/cameras`.
- **Use** - make an installed model the active detector.
- **Update** - re-export a model when newer weights are available. On the active
  model this re-exports in place.
- **Delete** - remove an installed model.
- **Check for Updates** - query the upstream source and flag installed models
  that have a newer release.

Nothing is downloaded on a clean install. A fresh install starts with an empty
`models/` directory and object detection OFF, and the status card on Object
Models says so, with a button that scrolls to the model library below it. This is deliberate: silently exporting
a model at first start would pick a model, require network access, and burn CPU
competing with the capture workers - all without telling anyone. Install a model
(**Download**), then activate it (**Use**); until then only motion rules run.

The recommended starting point is `yolo26n`, badged **Recommended** in the
library, because its end-to-end NMS-free head is the fastest on CPU. Two traits
come with it: the catalog input size is 768, so per-frame cost is higher than
the 640 of a YOLO11 export (fewer detections per second, better small/distant
recall), and NMS-free heads are excluded from runtime INT8 quantization, so a
CPU-only host that needs INT8 should install a YOLO11 or YOLOv8 export instead.
The recommendation is declared once, in `app.ai_settings._DEFAULT_MODEL`.

Models are stored under `models/` alongside the label file `models/coco.names`
(the 80 standard COCO classes).

### Widescreen models

A square 640×640 model shows a 16:9 camera picture with grey bars above and
below it, and the GPU works through the bars too. A widescreen size leaves them
out. Pick one under **Widescreen (16:9 Cameras)** in the size list:

| Size | Compared with | Work per check | Detail on a 16:9 picture |
|---|---|---|---|
| 640×384 | 640×640 | 40% less | Same |
| 768×448 | 768×768 | 42% less | Same |
| 832×480 | 640×640 | About the same | 30% more |
| 1024×576 | 768×768 | Same | 33% more |
| 1280×736 | 1280×1280 | 42% less | Same |

"Work" is the number of pixels the model processes; the real GPU saving is
usually a little smaller. Objects a model only just recognises can score
slightly higher or lower than before.

**Keep a square size of the same model installed.** Motion-Region Boost and
Second Look cut close-ups around the subject, and a tall or square close-up
would come out smaller on a widescreen model. Those close-ups and 4:3 cameras go
to the square model when it shows them larger; whole 16:9 frames and tiles stay
on the widescreen one. This is automatic. It uses
the square size of the same width when that is installed, else the nearest one,
and loads it the first time it is needed, which takes some extra GPU memory.
Without a square size everything runs on the widescreen model and close-ups lose
some detail; the status card says so. While a widescreen model in
use relies on the square size, it shows **Used for Close-Ups** instead of
**Delete**.

To switch, download both sizes and press **Use** on the widescreen one, or try it
on one camera first under **Camera Models** (`/models/cameras`). To compare them
on your own footage:

```bash
python scripts/evaluate_detection.py --input clip.mp4 --model models/yolo26n-640.onnx
python scripts/evaluate_detection.py --input clip.mp4 --model models/yolo26n-640x384.onnx
```

### Loaded labels

The **Objects** page (`/detection`) lists the object classes the current
detector can identify, loaded from `models/coco.names`.

### Umbrella group labels

Besides the individual model classes, object rules and zone allow-lists accept
**group** labels that match any of several related classes with a single
rule. A fresh install starts with two:

- **animal** - matches `bird`, `cat`, `dog`, `horse`, `sheep`, `cow`,
  `elephant`, `bear`, `zebra`, and `giraffe`.
- **pet** - matches `cat` and `dog`.

Groups are managed on the Objects page, where you can add, edit, rename or
remove them.

Groups are useful when a subject is easily confused between neighbouring
classes - for example, an IR-lit cat at night is frequently misclassified as a
`dog`, so an `animal` (or `pet`) rule still fires where a strict `cat` rule
would miss it. Groups only expand on the configured side: a rule for a concrete
class such as `cat` continues to match `cat` only, so adding a group never
changes the behavior of your existing per-class rules. Pick a group from the
**Add Object…** dropdown on the Zones page, under the **Groups** heading. The
dropdown lists your current groups by name. Renaming a group also renames it in
every zone rule, line-crossing rule and Objects-page mode override that uses it.

The Events, Recordings, Snapshots and Timeline pages can list a whole group too: open
**Filters** and pick it under **Groups** in the **Detected** dropdown. It works on
footage you already have, and always uses the group's current members.

**Detected** and **AI Tag** are separate filters on those pages and on the
Timeline. **Detected** lists what the detector found (objects, sounds and
motion); **AI Tag** lists what the [AI model](ai-verification.md) named when it
described the footage, and appears once there is a tag to choose. A cat the
detector missed but the AI described is under **AI Tag** only. Picking both
shows footage that matches both.

A group rule with **AI Verify** ticked asks the vision model about the group,
not the class the detector gave: *"is a real animal visible?"* rather than
*"is a real bird visible?"* for a cat misread as a bird. Readings of classes in
the same group, in the same place, also count towards each other for
[Confirm Frames](motion-detection.md#confirm-frames--confirm-window).

### Box colours

Each row on the Objects page has a **Box Colour** picker that sets the colour
of that object's box and label wherever detections are drawn: Live, recording
and timeline playback, the Zones preview, event snapshots and alert images.
**Reset** returns the object to its group's colour, or the default.

The Group Behavior table has the same picker per object group: a group colour
applies to every member that has no colour of its own. When an object belongs
to several coloured groups, the smallest (most specific) group wins, the same
rule as detection modes.

Generic motion boxes (changed pixels with no recognised object) are not an
object class, so their colour is set separately by **Motion Box Colour** in the
Detection Behavior card; it is stored as the reserved `motion` entry of
`box_colors`, and **Reset** returns motion boxes to the default teal. Gallery thumbnails are rendered once, when the event is
captured, so a colour change applies to thumbnails of new events only; the
full-size snapshot uses the current colour.

---

## Settings

The **Settings** tab (`/models/settings`) holds the detector settings. The main
detection settings are always visible; low-level tuning lives under the
**Advanced** disclosure. Save with the **Save** button - the detector reloads
automatically, and any reload warning is surfaced in the Status panel.

### Primary settings

- **Object Detection** - master toggle for AI object detection. When disabled,
  live AI detection is skipped and the status card on Object Models reads
  *Disabled*. Default: Enabled.
- **Device** - inference device. *Auto* detects a CUDA GPU at startup and falls
  back to CPU; *GPU (CUDA)* forces the GPU; *CPU* forces CPU. INT8 precision
  always runs on CPU regardless of this setting. Default: Auto.
- **Concurrent Cameras** - how many cameras are checked at the same moment.
  Default: 1. All cameras are always watched; the others wait their turn, and a
  camera that is recording goes first. This is not your camera count: cameras
  checked together share one processor or graphics card, so each check takes
  longer, and with a slot for every camera none ever waits, so the recording one
  has no head start. On one graphics card use 1 or 2. Four cameras on one card
  went from about 1.1 to 0.7 seconds per 4K check when this went from 4 to 2.
  This is also the scheduler's global limit: cameras are admitted here, not by
  a pile of threads all blocking on the model's semaphore (see
  [Detection scheduling](#detection-scheduling)).
- **Min Confidence** - minimum confidence score (0-1) a detection must reach to
  be reported. Detections below this are discarded before alert matching.
  Per-label thresholds on the Zones page override this global value. Default:
  0.45.

### Advanced settings

Optional inference tuning that works on its defaults - most setups never need to
touch these. Change one at a time so you can attribute any per-frame impact.

- **Precision** - inference precision.
  - *FP32* - full precision (default).
  - *FP16* - half precision, CUDA only. Exported as FP16 (Ultralytics
    `quantize=16`) when Device is CUDA or Auto on a CUDA-capable host; on
    CPU-only hosts the export silently falls back to FP32. An FP16 export made
    with a CPU-only torch keeps FP32 inputs and outputs around FP16 weights;
    the Status panel still reports it as FP16.
  - *INT8* - CPU-only quantization with automatic calibration. ~4x smaller
    model, ~1-2 mAP cost, and the biggest CPU performance win. Calibration uses
    a few frames from your cameras and two sample photos. The arithmetic after
    the last convolutions stays at full precision. An INT8 model made by an
    older version is rebuilt once on the next start.
- **IoU Threshold** - intersection-over-union threshold for merging overlapping
  detections. Only applies when the class-aware NMS dedupe actually runs.
  Default: 0.45. Independently of this threshold, the dedupe also drops a
  lower-confidence box that sits mostly (80%+ of its area) inside a stronger
  box of the same label, or mostly contains it. That catches a partial
  "legs" or "torso" box stacked on a full-body box, which plain IoU misses.
  It also drops the other half of a top/bottom split: two same-label boxes
  in the same column (nearly the same horizontal span and width) that overlap
  by at least half the shorter box's height, such as a head-to-waist box and a
  chest-to-feet box on one person. People side by side are not affected, and
  neither is a much smaller box (a quarter of the size or less) that scores 60%
  or more and ends above the nearer subject's feet: that is someone further
  back, not a part of the nearer one.
- **Inference Threads** - CPU threads used per inference run. Leave blank to
  auto-detect (up to 4). More threads speed up each inference but use more CPU
  per camera.
- **GPU Memory Limit (GiB)** - maximum GPU memory ONNX Runtime may use on the
  CUDA provider (ignored on CPU). Leaving headroom prevents cuBLAS allocation
  errors. 0 = unlimited (default).
- **Execution Mode** - ONNX Runtime executor mode (CPU path only). *Parallel*
  (default) runs independent graph nodes on a small inter-op thread pool.
  *Sequential* uses a single thread and can be faster on small graphs. A/B test
  on your hardware.
- **NMS Dedupe** - class-aware NMS dedupe pass.
  - *Auto* (recommended) - runs the dedupe on every model. NMS-free YOLO26
    heads dedupe most of their own boxes, but on hard frames (motion blur,
    occlusion, a person in a doorway) they can still emit several stacked
    boxes on one object, so the pass stays on. With at most 300 candidates it
    is cheap.
  - *Skip (NMS-Free Models Only)* - confidence threshold only; affects NMS-free
    YOLO26 models. YOLOv8/YOLO11 always run class-aware NMS because their grid
    head emits thousands of raw boxes.
  - *Force Class-Aware NMS* - always run the dedupe (same as *Auto*).
- **CUDA IO Binding** - Enabled/Disabled. When enabled, frames are copied
  to/from the GPU with ONNX Runtime's `io_binding` API instead of host
  round-trips, which can reduce per-frame latency on GPU systems. CUDA only -
  automatically disabled when CUDA is unavailable. Default: Disabled.
- **Model Path** / **Labels Path** - read-only paths to the active model and
  label file. These are managed by the Model Library above.

---

## Per-camera model assignment

By default every camera runs the one primary object model configured on the
Object Models tab. **Camera Models** (`/models/cameras`) lets a camera run its own model instead - for
example a fast `yolo11n` on a quiet view and a larger `yolo11m` on the view
that matters. Cameras without an assignment keep following the global model.

An assignment is stored in the camera's `detection` block as `model_path`
(plus an optional `labels_path`, default `models/coco.names`) and is picked up
by the live pipeline on the camera's next detection cycle - no detector reload
or restart is needed. Assign, switch, and unassign from `/models/cameras`, or
through the API:

```http
PUT    /api/camera-models/{camera_id}   {"model_path": "models/yolo11s.onnx"}
DELETE /api/camera-models/{camera_id}
GET    /api/camera-models
```

Rules and behaviour:

- The assigned model must be an installed ONNX file inside `models/`. Face
  models are rejected: they run in the separate face-detection pass
  (`face_model_path`), never as a camera's object detector.
- Per-camera detectors share the global runtime tuning (device, precision,
  threads, NMS settings); model-specific knobs such as the NMS-free head and
  input size are re-derived from the assigned model itself.
- Cameras that share one model share one ONNX session; each additional
  assigned model costs its own session, so watch memory when assigning many
  different models.
- A missing or broken assigned model fails only that camera's object detection
  (the live status shows why) - other cameras are unaffected. Deleting a model
  that is still assigned to a camera is refused; unassign it first.
- **Reload Detector** rebuilds the per-camera sessions too, so a device or
  precision change applies to assigned models as well.

---

## Detection scheduling

Every camera detection cycle - background monitor and Live-page alike - is
admitted through one scheduler (`app/inference_scheduler.py`) rather than a
thread per camera. The rules it enforces:

- **Latest frame wins.** Each camera has at most one job waiting, and the frame
  is read when the job *runs*, not when it is queued. A camera that waited
  behind a backlog is scored on the newest picture, and a second request
  replaces the first instead of stacking behind it.
- **Fair round-robin.** Pending cameras are served oldest-request-first, so a
  busy neighbour cannot starve a quiet one.
- **Priority.** A camera that is recording right now is served before idle
  cameras, as is one whose previous cycle finished more than two detection
  intervals ago (it is already behind). A camera that has waited four intervals
  gets the next turn even so, at most every other one, so recording cameras
  cannot shut out the rest.
- **The next check starts when the last one ends** if the camera's interval has
  passed by then. On a 4K stream with a large model a check can take longer than
  the interval; the camera is then checked back to back, not every second interval.
- **One global concurrency limit**, taken from *Concurrent Cameras* above, so
  cameras queue at the door rather than blocking on the model's semaphore.
- **Wait and run are measured separately.** The Live page's stream details card
  shows `wait / run` for the selected camera's last cycle, and the same numbers
  ride on `GET /api/live/detection-status` as `inference_wait_ms`,
  `inference_ms` and `inference_queue_depth`. A growing wait means the detector
  is oversubscribed (lengthen the detection interval of the less important
  cameras, or give them a smaller model). A long run means the check itself is
  slow: lower Concurrent Cameras if it is above 2, else use a smaller model.

## Region boost and tiled inference diagnostics

Optional motion-region boost and whole-frame tiling are conservative recall
helpers for small or distant objects. They keep the existing class-aware IoU
deduplication default of `0.5`: that threshold removes substantially
overlapping duplicate views of one object while retaining nearby same-class
boxes with lower overlap. It has not been tuned without a labeled camera set.
The merge also drops a same-label box nested inside (or around) a stronger one
-- 80%+ of the smaller box inside the larger -- so a crop that only saw part
of an object does not add a second box on top of the full-frame one, and the same
top/bottom split rule applies.

Tiled inference drops a tile detection whose remapped area exceeds `0.1` of the
full frame because the full-frame pass is expected to be more reliable for a
large object and retaining the tile box can fragment or duplicate it. This can
be a false negative if the full-frame pass misses that object, so each drop is
logged at debug level with the tile coordinates and measured area. Detector
failures in either region boost or tiling are also logged at debug level with
normalized and pixel coordinates plus a stack trace; the failed crop/tile is
still skipped so the existing per-frame failure isolation is unchanged.

An object cut off by the edge of a tile is dropped too: tiles overlap, so a
small object is whole in the next tile, and the cut-off half would add a second
box. Region-boost crops do not overlap, so there a cut-off box is kept unless
another box of the same label already covers that object.

## Object size and shape limits

Each object rule on the Zones page has a **Size & Shape** button (the ruler icon
beside Remove; its badge counts the limits set) that opens four optional limits.
A box outside them still shows on the live view, but never
alerts or records for that rule:

- **Min Size / Max Size (% of Frame)** - the box's share of the whole picture.
  A "person" covering 60% of the frame is almost always a misread up close (a
  coat on a hook, a moth on the lens); a max size catches it.
- **Min / Max Width ÷ Height** - the box's proportions in real pixels. A
  standing person is about 0.3-0.6 and a car side-on 1.5-3, so a person rule
  with a max of about 1.2 ignores a "person" lying flat across a bench or
  fence.

Blank means no limit, and rules without limits behave exactly as before. Motion
and face rules have no size limits. The limits are checked wherever a rule's
confidence window is: the zone matcher, the alert engine and the record check.

## Overlapping person and animal boxes

Daygle evaluates a person and an animal against their own detection rules
even when their boxes overlap. This keeps a person visible when they carry a
large pet or pass closely behind an animal.

One case is resolved as a single object. A small, low-contrast animal can come
back from the detector twice in one frame, for example as `cat` at 85% and
`person` at 68% on the same spot. A person box is dropped as the same object
only when both of these hold:

- it overlaps a more confident animal box (bird, cat, dog, horse, sheep, cow,
  elephant, bear, zebra, giraffe) by at least 50% intersection over union, and
- it is clearly wider than tall in pixels (more than 1.3 times as wide as it
  is tall, measured against the frame's real aspect ratio), which an upright
  person is not.

An animal walking straight at the camera is upright, so its false `person` box
has a person's shape. There the close-up of **Region Boost** decides: when it
recognised an animal (40% or more, and more surely than any person in that
place), a `person` box from a wider view that overlaps it is dropped, but only
if that box is at most a tenth of the picture high. A person is that small only
tens of metres away; nearer people are always kept.

The animal counts even when no zone watches it. The detection log lists the
dropped box as "Same object as cat (85%)". AI alert verification can also
check a Person detection when enabled.

## Continuing confirmed object tracks

Once an object passes confirmation and an alert or recording rule, a weaker
sighting can keep its box visible on live view and playback for up to three
seconds after the most recent qualifying sighting. The detection must still
match the same track, label, zone and rule. Its score can dip down to 60% of
the rule minimum, with a maximum drop of 20 percentage points. Full-frame
boxes rejected by the detector or Second Look can also continue an existing
track down to 15% confidence if they closely match its expected box and fit
only one track. The tracker gives precedence to regular detections.

The Detection Log shows **Continued track** with the original confidence.
Continued sightings do not start or extend recordings, create alerts, or
renew the three-second window. A new track needs its own confirmation.

## Low-light enhancement and second look

Two opt-in Live Performance settings help the detector on hard frames; see
`docs/motion-detection.md` for the details:

- **Low-Light Enhancement** (Off / Auto / Always) boosts local contrast on the
  copy of a dark or IR frame the detector sees.
- **Second Look** re-checks detections that score just under the threshold on a
  zoomed crop and a mirrored crop, and keeps them only when both agree.

Both are timed in the pipeline breakdown as `low_light` and `second_look`.

## Investigating false object detections

**Daylight shadows labelled as animals.** Ignore Shadows filters the MOG2
motion signal. With Always Run Object Detection enabled, the object model
also evaluates still images and can classify a shadow edge as an animal. A
higher minimum confidence on the affected Cat rule can block a weak match
from triggering that rule. Check representative cat footage before choosing
the minimum. If AI Insights suggests an ignored spot, applying it suppresses
that label there, including real animals that cross the same spot.

**Vehicle details labelled as people in IR.** Check the recording's Detection
Log to see whether the kept box came from the full frame, Region Boost, or
Tiling. Try turning off Tiling for the affected camera's night profile first
if the box came from a tile. Tiling trades whole-scene context for detail on
small objects, so compare against real people at the far end of the scene.
Persistent mistakes can meet multi-frame confirmation even when the boxes do
not move. Second Look and AI Near-Miss Check only re-check eligible full-frame
predictions below the camera's inference threshold. To check above-threshold
Person alerts, enable [AI Verify on the alert](ai-verification.md#turning-verification-on-for-an-alert).

New recording logs show the winning detection pass and, when applicable,
whether Second Look or AI Near-Miss contributed. If a profile is shared by
several cameras, edit a camera-specific profile to isolate a test.

## Investigating missed detections

The live pipeline records detector output before downstream filtering, so a
missing alert does not necessarily mean ONNX missed the object. The audit of
`live_monitor.py`, `detection_state.py`, `object_settings.py`, and
`zone_detection.py` found these higher-probability causes:

- **Object post-processing:** confidence filtering and model-head NMS can remove
  a raw box before it reaches the live pipeline. Region and tile merging
  deduplicate boxes of the same class using spatial overlap and containment.
- **Zone/rule filtering:** normalized box geometry, zone box-centre test, camera
  or zone label allow-lists, and per-rule minimum confidence can remove a
  detector result from alerting while it remains visible in live status. The
  status path reports detected labels and a below-threshold reason where
  available.
- **Motion/object classification:** the Objects setting defaults to **Moving
  Only**. A valid still detection is intentionally filtered unless its label is
  configured for `any` or `still`; track displacement can override the pixel
  mask after a track matures. Configure **Detection Mode** on the Objects
  page to override that default per object or object group. Camera Day/Night
  profiles do not change moving/still object behavior.
- **Camera-motion (PTZ) suppression:** while the camera itself is moving,
  image-space movement is unknowable, so object movement is reported as
  `unknown` and non-`any` labels cannot alert until it settles. Movement is
  detected from an app-issued PTZ command and, for PTZ/auto-track cameras, a
  persistent frame-wide pixel change (35% or more of the picture on two analysed
  frames in a row; once active, every further high-change frame extends it, and
  the hold stretches to 1.5x the gap between frames so a slow detection cadence
  does not let a long pan flicker in and out). The per-camera **PTZ Motion
  Detection** switch (`detection.ptz_motion_detection`, on the camera editor's
  PTZ tab) controls the automatic detection: `auto` (default) follows the
  camera's PTZ-enabled flag, `on` forces it (a fixed camera on a movable
  mount), and `off` disables it so a fixed camera's object alerts are never
  suppressed by a headlight sweep, IR switch, or a large close subject.
  When the camera stops moving, the motion detector re-learns the scene from
  the next frame (as after a reconnect). Without this, the background would
  still show the old view for several seconds and motion zones would fire on
  the changed picture.
  The object tracker does the same: while the camera moves, every track keeps
  its id but forgets its box history, so moving/still is measured afresh on the
  new view. A zoom rescales every box, and without this a parked car's box
  "growing" across the zoom read as moving for several checks after the
  camera stopped.
- **Temporal confirmation:** the global default accepts one detection cycle.
  Profiles can require multiple sightings within a window, optionally in the
  same location, and will hold an isolated valid detection until it persists.
- **One event per object (no cooldowns):** after matching, the presence gate
  (`app/event_presence.py`) decides whether a detection is a NEW event. An
  object raises one event and alert when it appears and none while it stays in
  view - even if it briefly hides and the tracker gives it a new id, because
  the gate counts how many of each type are in view together rather than
  trusting track ids. A second object of the same type alerts when both are in
  view at once (the higher count must hold for two sightings); a different type
  alerts straight away. A type is forgotten once it has been unseen for the
  recording's extension step, even while that clip is still capturing, so an
  animal that leaves and returns to the same footage raises a new event and is
  AI-verified and notified again. Faces use the same
  gate: one alert per recognised person, and one per unknown-face rule unless
  more strangers are in view together than before. Sound and behaviour rules
  keep their own cooldowns.
- **Motion gating:** object inference normally runs every cycle because
  `always_run_object_detection` defaults to true. If an operator disables that
  setting, no-motion frames skip ONNX; motion-only rules remain independently
  evaluated. Motion-gate failures fail closed for motion, but do not suppress
  object inference when the detector is available.

No speculative tuning was made in these layers. Use the live status fields,
startup diagnostics, and debug logs to identify which stage removed a detection
before changing thresholds or rules.

## Choosing a configuration

- **CPU-only host** - start with `yolo11n` or `yolo26n` at 640. If CPU load is
  high, try INT8 precision (biggest CPU win) or a smaller resolution. Raise
  Concurrent Cameras above 1 only if you have spare cores.
- **NVIDIA GPU host** - install the NVIDIA driver and `onnxruntime-gpu` (see the
  README), set Device to *Auto* or *CUDA*, and confirm *Device* reads
  CUDA in the Object Models status card. FP16 precision and CUDA IO Binding can further reduce
  latency. Use **GPU Memory Limit** to leave headroom on shared GPUs. With 16:9
  cameras, a [widescreen model](#widescreen-models) does about 40% less work for
  the same detail.
- **Accuracy over speed** - move up a model size (m/l/x) and/or a higher export
  resolution. YOLO26 models offer strong accuracy with NMS-free inference.

---

## Face detection

The detector is label-driven, so it can run a **face-detection** model in place
of (or alongside, on a second camera profile) the COCO object models. A face
model reports a single `face` label that flows through zones, object rules,
the presence gate, the Events feed, and annotated snapshots exactly like `person` or
`car` - you can, for example, write a rule that alerts only when a face is
visible, rather than any time a full body is detected.

> **Detecting a face is not recognising *who* it is.** This feature draws boxes
> around faces; it does not identify individuals. Matching a face to a named
> person (enrolment + embeddings) is a separate, larger capability and is not
> part of this page.

Under the hood, three pieces make a model a face detector (all wired up for you
when you download one from the library - see below):

1. **A face-detection ONNX model** in `models/`.
2. **A labels file** - `models/face.names` ships with the application and
   contains the single label `face`.
3. **`keypoint_count`** - most YOLO-face weights are pose models with a 5-point
   facial-landmark head. Their ONNX output carries `4 bbox + 1 class score +
   5×3 landmark` columns per anchor. Setting `keypoint_count` (5 for those
   weights) tells the detector to read the class score from the correct column
   instead of mistaking a landmark coordinate for a class score. Plain
   detection-head face models (no landmarks) use `keypoint_count = 0`.

### Downloading a face model

The model library ships a **YOLO11 · Face** family - Nano, Small, Medium, and
Large - on the **Face Models** tab (`/models/faces`). Downloading one works
exactly like any other model: its source weights are fetched, exported to ONNX
through the same Ultralytics pipeline, and the active AI settings are bound to
`models/face.names` and `keypoint_count = 5` automatically. No manual settings
edit is needed. Downloading or updating a face model does **not** turn Face
Detection on or off: the pass keeps whatever enabled state it already had. To
start using a downloaded face model, enable **Face Detection** in AI Settings
(or press **Use** on its card). Switching back to a COCO model resets
`labels_path` to `models/coco.names` and `keypoint_count` to `0`.

Pick a size the same way you would for object detection: Nano for low-power
hosts, Medium/Large for IR or night-vision cameras where small or low-contrast
faces are harder to catch.

> **Licensing.** The bundled face weights come from
> [YapaLab/yolo-face](https://github.com/YapaLab/yolo-face) (release `1.0.0`)
> and are **GPL-3.0** licensed; they are exported through Ultralytics like every
> other catalog model. The weights are downloaded on demand from their upstream
> release - they are not redistributed inside this repository - but a deployment
> that enables the one-click download should be comfortable with those terms.

### Adding your own face model

To use different weights, add an entry to `YOLO_MODELS` (`app/ai_settings.py`)
using the same schema as the `yolo11*-face` entries: the standard model keys
plus `labels: 'models/face.names'`, `keypoint_count` (5 for a 5-point landmark
head, `0` for a plain detection head), and a `weights_url` - an explicit `https`
source for weights Ultralytics cannot resolve by name. The download flow fetches
`weights_url`, exports it, and binds the labels/keypoint settings automatically.

---

## Troubleshooting

- **`MODEL MISSING`** - open **Object Models**, download/select a model, then
  press Reload Detector in its status card.
- **No objects detected after enabling a face model** - older versions saved a
  face model as the primary detector, which disables object detection. The
  server now repairs this automatically at startup (the face model moves to
  the parallel Face Model slot and an object model is restored as primary),
  and the API rejects saving a face model as the primary. The Status panel
  shows both slots: Object Model (primary) and Face Model (parallel pass).
- **ONNX fails to load** - verify the model and label paths and confirm the
  expected ONNX Runtime wheel is installed. For GPU, check that
  `CUDAExecutionProvider` appears in `onnxruntime.get_available_providers()` and
  that the NVIDIA driver/CUDA/cuDNN versions match the ONNX Runtime release.
- **Requested precision not active** - the Status panel shows the running
  precision next to the requested one. FP16 falls back to FP32 on CPU-only
  hosts; a model or provider that cannot load also falls back to FP32.
- **CUDA IO Binding has no effect** - it only activates when the CUDA provider
  is actually loaded. On CPU it is disabled automatically.
