# Local Unsloth demo

With Forge's control plane running locally and a saved Repo Watch receipt, start the already-loaded Muse Glimmer 1.5 server in Unsloth Studio. Under **Settings > API**, use an inference key and the served model's advertised ID. Keep both services on loopback. From this checkout:

```sh
python3 scripts/unsloth_repo_watch_demo.py --model '<served-model-id>'
```

The script prompts privately for the Forge control token and the Unsloth inference key unless already set in the local environment. The latest receipt is used unless you pass `--receipt-id`. Default ports are Forge 8787 and Unsloth 8888; override with `--forge-url` / `--unsloth-url` if your loopback services use different ports (include `/v1` for Unsloth). See [Meta’s deployment guide](https://dev.meta.ai/docs/muse-glimmer/deploy) for serving details.

The authoritative saved receipt verdict prints first. Muse can pick which observed check to highlight; it cannot generate the displayed check text, change verdicts, or write to Forge. A stopped/unavailable model prints a separate blocked message and exits 3. No real model is needed for the fixture tests.

## Alpha walkthrough

1. Open the local Forge console. Use a standalone test checkout already registered as a Forge project. In **Tasks**, select it and choose **Run now**. Confirm that the saved receipt shows its exact commit and two Git exits. These are Git metadata checks, not project tests.
2. Set a time a few minutes ahead in your time zone. Stop only the local Forge control-plane service before that time, restart it more than a minute afterward, and reopen **Tasks**. Expect one deferred receipt for the missed occurrence; another restart must not create a duplicate. Disable the schedule after the demo if you don't want it to repeat.
3. For the separate fixed Docker fixture, use a trusted local `forge-sandbox:latest` image (the [existing build instructions](../README.md#quickstart)). Run the two commands below from the same Forge environment. No project path, remote Docker connection, or model is used. An absent Docker daemon/image reports blocked, never pass.
4. Run the Unsloth helper above against the saved receipt. Repeat with Unsloth stopped to demonstrate the blocked local summary without changing the receipt. Use only the quoted local model ID; there is no cloud fallback.

```sh
python3 -m forge_pge.control_plane.repo_watch_fixture pass  # expected exit 0
python3 -m forge_pge.control_plane.repo_watch_fixture fail  # expected exit 1
```

The fixture demonstrates a genuine passing and failing assertion in a fixed toy workload; it is not wired to execute an arbitrary project or to change Repo Watch's saved check verdict.
