# GPU simulation

Proves the installer's GPU path on a tool host that does not have its GPUs yet, for example while they are still in
the server it replaces. No GPU, driver or reboot is needed, and nothing is installed from the NVIDIA packages.

`bin/` holds four shims that `run.sh` puts first on `PATH`:

| Shim | What it does |
|---|---|
| `lspci` | the real output plus the NVIDIA devices of the fixture set |
| `nvidia-smi` | replays the fixture output, but only once the simulated driver is "loaded" |
| `apt-get install` | runs the **real** `apt-get --simulate`, so every driver package must resolve on this host's kernel |
| `modprobe nvidia` | succeeds only if apt resolved a module for the **running** kernel, as on real hardware |

`fixtures/l4x2/` holds two NVIDIA L4 cards on driver 620, captured from a production host (UUIDs and PIDs removed).

## Run it

```bash
# 1. on the GPU host you are replacing (read-only): capture its GPUs, units, packages and runtime versions
sudo tests/gpu-sim/capture.sh /tmp/capture-gpuhost        # copy the folder to the new tool host

# 2. on the new tool host, after a normal CPU install (toolhost.env, toolhost.secrets and files/ complete)
sudo tests/gpu-sim/run.sh /tmp/capture-gpuhost            # or no argument for the bundled 2 x L4 set
sudo tests/gpu-sim/compare.sh /tmp/capture-gpuhost
```

`run.sh` works in phases:

- **A. As cloned:** `install.sh gpu ollama` must resolve the driver, the matching kernel and its module, then
  **stop with exit 3** for the reboot, before Ollama's installer runs.
- **B. After the reboot:** `install.sh all` runs for real with the GPUs visible. Kokoro gets the CUDA build of
  torch, and the units render `USE_GPU` and `CUDA_VISIBLE_DEVICES`. The services run under systemd without the
  shims, so they fall back to CPU and must still answer `verify`.
- **C.** Ollama's own installer must stop at "NVIDIA GPU installed" and must not install `cuda-drivers`.
- **D.** The exporter must read every GPU.

`compare.sh` diffs the rendered units, the NVIDIA package set and the Kokoro torch, Parakeet onnxruntime and Ollama
versions against the captured host. The one expected difference is `OLLAMA_HOST`, which binds to 127.0.0.1 here
because it sits behind the TLS ingress.

After the simulation the host is configured for its GPUs and keeps running on CPU. When the cards are attached, run
`sudo ./install.sh all`: the gpu step installs the driver and stops for the reboot, then a second
`sudo ./install.sh all` finishes the install.
