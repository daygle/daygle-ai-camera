# NVIDIA GPU setup

Detection runs on an NVIDIA card when the driver works. Install the driver,
check that `nvidia-smi` lists the card, then run the Daygle installer (or
`scripts/update.sh` on an existing server). It picks everything else from the
card:

| Cards | Stack | ONNX Runtime | CUDA libraries | Driver |
|---|---|---|---|---|
| GTX 16, RTX 20 / 30 / 40 / 50 series and newer | `standard` | 1.26 | 12.8 ([requirements-gpu.txt](../requirements-gpu.txt)) | 525 or newer; 570 for the RTX 50 series |
| Tesla P4, GTX 10 series and older | `pascal` | 1.20 | 12.4 ([requirements-gpu-pascal.txt](../requirements-gpu-pascal.txt)) | 580 at most; see [the Tesla P4 guide](tesla-p4-gpu-setup.md) |

The libraries are about 2 GB to download the first time, and go into the
application's own virtual environment. If that download fails, the app still
works on the CPU; run the update again to retry.

**Only the `pascal` stack has been validated on real hardware (a Tesla P4).**
For the `standard` one, the installation and the loading of the libraries have
been checked, but not detection on a card.

## Check that it works

Set **Device** to **Auto** or **CUDA** in the detector settings
(`/models/settings`), then press **Test Detector** on `/models`. The status card
there should read CUDA, and `nvidia-smi` should list the Python process. The AI
Log has a warning if a GPU was asked for and detection runs on the CPU.

The first test after an install or a driver change can take longer, most of all
on an RTX 50 card: ONNX Runtime 1.26 has no code built for it, so the driver
compiles it once.

## Changing the card

1. Shut down, swap the card, and check `nvidia-smi`.
2. Run the update once (`scripts/update.sh` if the app is already up to date).
   It installs the libraries for the new card and removes nothing you need.
3. Press **Test Detector**.

Moving off a Tesla P4, you can also lift its driver hold
(`apt-mark unhold`, see [the Tesla P4 guide](tesla-p4-gpu-setup.md)): newer
cards are not tied to the 580 driver.

## Two cards in one server

Detection and video decoding use the first card CUDA lists, normally the
fastest. With an older and a newer card together, the installer uses the
`pascal` stack, which runs on both, and the driver must stay at 580 for the
older one. An RTX 50 card beside an older one gets the `standard` stack.

## Overriding the choice

Set these when running `scripts/install_debian.sh` or `scripts/update.sh`:

- `DAYGLE_GPU_STACK=standard` or `pascal`: use that stack whatever the card.
- `DAYGLE_GPU_STACK=none`: leave the CUDA libraries alone.
- `DAYGLE_ONNXRUNTIME_GPU_REQUIREMENT="onnxruntime-gpu==..."`: another ONNX
  Runtime release. You then install the CUDA libraries it needs yourself, except
  on `pascal` cards.

They apply to that run only; an in-app update goes back to the automatic choice.

## Docker

The build cannot see your card, so name the stack. `ORT_VARIANT=gpu` builds the
`standard` one; add `GPU_STACK=pascal` for a Tesla P4 or GTX 10 series card:

```bash
docker compose build --build-arg ORT_VARIANT=gpu --build-arg GPU_STACK=pascal
```

## What the update protects

PyTorch, used only to export models, brings CUDA 13 libraries that overwrite the
detector's cuDNN in place. Every update swaps PyTorch for its CPU-only build,
removes the colliding CUDA 13 wheels, and reinstalls any CUDA 12 library that is
missing, outdated or changed.
