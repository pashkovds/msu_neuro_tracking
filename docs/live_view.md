# Watching the rig with the experiment-server GUI

The operator web GUI has moved to
[`msu-neuro-experiment-server/services/gui_web`](../../msu-neuro-experiment-server/services/gui_web/README.md).
Its source, deployment files, configuration and tests are maintained there.
`videoserver_mwe` supplies the tracker and controller; it no longer contains
or deploys a `gui_web` service.

For the canonical remote-mode installation, run from the GUI service directory:

```bash
cd ../msu-neuro-experiment-server/services/gui_web
docker compose --profile gui up
```

Open http://localhost:8003. Follow the GUI README for local/remote modes, rig
selection, persistent settings and network configuration. Keep its data and
`.env` files with that installation.

The GUI selects the protocol and starts recording through the experiment-site
control hub. The hub configures tracker, controller and behavior analyzer
before recording. See [experiment configuration](experiment_configuration.md)
for the message contract, addresses and preparation rules.

The optional OpenCV fallback remains in this repository:

```bash
docker compose up -d gui
```

This opens a native window and requires the host display configuration described
in [README](../README.md). It is a separate client from the migrated web GUI.
