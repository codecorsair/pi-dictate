# Pi Dictate

Pi Dictate adds push-to-dictate to the Pi terminal on Linux. Press **Alt+V** to speak, then **Alt+V** again to transcribe. The finalized text goes into your draft; it is never submitted automatically. **Alt+N** discards a recording.

![Pi CLI showing a dictated draft and Pi Dictate’s live listening waveform](https://cdn.jsdelivr.net/npm/@jbcode/pi-dictate@0.4.0/media/pi-dictate.png)

The small Pi extension talks to a same-user Unix socket. A separate host service records and transcribes, so the extension does not need access to the microphone, GPU, or provider credentials. The service defaults to offline transcription. Cloud backends are optional and send audio to the selected provider.

## Quick start: fully local on Linux

You need Linux with PipeWire (`pw-record`), a systemd user session, `uv`, and an NVIDIA GPU with CUDA. The installer uses Python 3.12 and downloads the pinned model and dependencies on first install. Transcription itself is offline. Check the [full requirements](#requirements) if you want a cloud-only setup without a GPU.

1. Install the host service on the machine running Pi (or Pi Roam for its Host service mode). Run these commands as that user, not root. Keep the extracted files for later checks, changes, and uninstall.

   ```sh
   work=$(mktemp -d)
   npm pack @jbcode/pi-dictate@0.4.0 --pack-destination "$work" \
     '--@jbcode:registry=https://registry.npmjs.org/' --registry=https://registry.npmjs.org/ --ignore-scripts
   dist="$HOME/.local/share/pi-dictate-dist"
   mkdir -p "$dist"
   tar -xzf "$work/jbcode-pi-dictate-0.4.0.tgz" --strip-components=1 -C "$dist"
   "$dist/services/dictate/install.sh" install --backend local
   "$dist/services/dictate/install.sh" check
   ```

2. **Pi CLI:** install the extension and restart Pi (or run `/reload`). Press **Alt+V**, speak, then press **Alt+V** again. Run `/dictate-status` to check the connection. This command assumes the public npm registry is used for `@jbcode`.

   ```sh
   pi install npm:@jbcode/pi-dictate@0.4.0
   ```

   **Pi Roam:** you don't need the terminal extension. With the [Roam Dictate plugin](https://www.npmjs.com/package/@jbcode/pi-roam-dictate) installed, select **Host service** under **Settings → Things → Dictate**. Roam and the service must run on the same Linux host as the same user. Roam captures audio in the browser and sends the clip to your Roam host on Stop, where the service transcribes it locally. No speech provider or API key is needed.

## Backends

| Backend | Capture | Runtime | Default model and endpoint |
| --- | --- | --- | --- |
| `local` | 16 kHz mono PCM16 | Offline NeMo/Parakeet on the host GPU | `nemo-parakeet` and a pinned local archive |
| `meta` | 24 kHz mono PCM16 | Meta Model API | `muse-voice-transcribe-1.0` at `api.meta.ai` |
| `openai` | 24 kHz mono PCM16 | OpenAI Realtime transcription | `gpt-live-transcribe` at `api.openai.com` |

Only one backend is selected in host configuration. There is no per-session or per-generation picker, automatic failover, or submission of one recording to multiple providers. Switching backend is a privileged host operation and takes effect after configuration validation and a service restart.

OpenAI's `gpt-transcribe` is a supported commit-oriented alternative. `whisper-1` is not silently treated as a Realtime model and is not the default.

## Requirements

All backends require:

- Linux with PipeWire and `pw-record`;
- a systemd user session;
- `uv` for installation;
- access from the Pi or OMP process to the exact `/run/user/1000/pi-dictate.sock`, unless the socket path is changed for another UID.

Local mode additionally requires an NVIDIA GPU with a working CUDA runtime and several gigabytes for the locked environment and model archive. Cloud-only mode does not install NeMo, CUDA, or the Parakeet archive, but it requires a provider key and outbound DNS/TLS access from the host service.

## Load the extension in Pi or OMP

The package name remains `@jbcode/pi-dictate` and existing Pi package installation is supported. Previously installed packages do not pick up checkout changes automatically; to use this checkout's shortcut update, run either command from the repository root:

```bash
pi -e ./extensions/dictate/index.ts
omp -e ./extensions/dictate/index.ts
```

OMP 18.8.3 supports the existing Pi API imports and `pi.extensions` package manifest. For persistent OMP loading, add the package directory to the `extensions` list in `~/.omp/agent/config.yml` (default profile) or `.omp/config.yml` (project):

```yaml
extensions:
  - /absolute/path/to/harness-tools/extensions/dictate
```

Keep any existing extension entries. Named OMP profiles use `~/.omp/profiles/<name>/agent/config.yml`; an agent-directory override changes the user config location. Restart OMP after changing extension loading. Loading the extension does not install the host service or grant sandbox socket access.

`Alt+V` starts/stops dictation in both Pi and OMP; `Alt+N` still cancels. OMP reserves `Alt+M` for model selection and rejects extension shortcuts on that key. Its default Linux bindings leave `Alt+V` and `Alt+N` free (`Alt+V` is a Windows paste-image alternate, but Dictate requires Linux).

## Install and configure

Run these commands from the extracted distribution directory (`~/.local/share/pi-dictate-dist`) or the source checkout root. The installer owns the installed runtime under `~/.local/share/pi-dictate/` and host configuration under `~/.config/pi-dictate/`.

Install the default offline backend:

```bash
./services/dictate/install.sh install --backend local
```

Install a cloud backend by copying a key from a file. The key is never accepted as a command-line literal:

```bash
./services/dictate/install.sh install --backend meta --api-key-file /path/to/meta-key
./services/dictate/install.sh install --backend openai --api-key-file /path/to/openai-key
```

Configure an installed service or inspect the effective setup:

```bash
./services/dictate/install.sh configure --backend local
./services/dictate/install.sh configure --backend meta --api-key-file /path/to/meta-key
./services/dictate/install.sh configure --backend openai --api-key-file /path/to/openai-key
./services/dictate/install.sh check
```

`--api-key-file` must identify a regular file. The installer copies it into a service-owned mode-`0600` file and does not put the secret in systemd environment variables, process arguments, URLs, protocol frames, diagnostics, or logs. At startup the service reads only the selected backend's key. Inactive backend keys are neither required nor read.

The installed authority is:

```text
~/.config/pi-dictate/
  config.json
  credentials/
    meta-api-key
    openai-api-key
```

The service validates versioned JSON, selected-backend options, paths, numeric bounds, coding terms, and credential ownership and permissions before starting. Configuration changes require the configure operation and a validated service restart. Do not edit extension source or try to write this directory from Pi or OMP.

Local model reuse remains checksum-gated. A custom archive must be accompanied by its explicit SHA-256 and a supported NeMo adapter:

```bash
MODEL=/path/to/parakeet-tdt-0.6b-v3.nemo
./services/dictate/install.sh install --backend local \
  --model-source "$MODEL" \
  --model-sha256 "$(sha256sum "$MODEL" | cut -d' ' -f1)"
```

The installer preserves valid existing model archives, dictionaries, configuration, and credentials on reinstall. Local and cloud modes use different systemd network hardening. Local mode allows only Unix sockets and denies IP networking. Its managed drop-in resets the base syscall filter to permit both `bind()` and `listen()` for CUDA's required local Unix IPC during model startup. `PrivateNetwork=yes` isolates CUDA's abstract Unix listener in the service's private network namespace. Cloud mode leaves the base denial of both `bind()` and `listen()` unchanged, does not enable a private network namespace, and permits IPv4/IPv6 for provider DNS and TLS, but not a TCP listener. Filesystem protection is unchanged in both modes. A backend/hardening mismatch or modified managed policy fails closed. Cloud mode does not provide a stable hostname allowlist because provider addresses can change.

## Socket and sandbox boundary

The Pi profile grants access only to the exact service socket:

```text
/run/user/1000/pi-dictate.sock
```

See the [host-service protocol](https://cdn.jsdelivr.net/npm/@jbcode/pi-dictate@0.4.0/docs/protocol.md) for the v2 client interface. This is a mediated microphone and transcription capability, not a health-only endpoint. Any code running under `pi-local` or a descendant profile can request a recording and receive its finalized transcript. That Pi sandbox still has no PipeWire, `/dev/snd`, CUDA, model, dictionary, provider-key, or direct provider-network access. The checked-in profile policy is intentionally unchanged and is not automatically applied to OMP; review the active sandbox policy before exposing the service socket.

Restart the sandboxed Pi or OMP process after changing its profile or socket exposure. An existing nono process cannot gain a new socket capability in place.

## Controls and delivery

Upgrading from `@jbcode/pi-dictate@0.1.0`? Install the current package version with `pi install`, then run `/reload` or restart Pi. Start/stop is now `Alt+V` instead of `Alt+M`, including in herdr-app. Cancellation remains `Alt+N`.

| Control | Action |
| --- | --- |
| `Alt+V` | Start recording when idle; stop and transcribe while listening |
| `Alt+N` | Cancel the active generation |
| `/dictate-cancel` | Cancel the active generation |
| `/dictate-status` | Open a short read-only hello/ping connection and show backend/model diagnostics |

Shortcuts use the public extension APIs supported by Pi and OMP. They work while the main editor has focus, not while a selector, confirmation, or custom modal owns input. If a modal opens after recording starts, a successful result still goes only to the main editor.

The footer shows backend-neutral service states:

```text
preparing transcription...
● listening  ▁▂▄▇█▆▃▂▅▇▄▂
stopping...
transcribing...
```

The waveform contains only bounded scalar level events. Raw audio, provider events, partial hypotheses, and credentials never cross the socket. Preparation includes local model load or cloud connection and authentication, so recording does not begin until the selected backend is ready. `/dictate-status` reports only bounded backend and model names. It never reports paths, endpoints with query data, key state, or provider payloads.

Only one explicit, bounded final transcript for the active generation can change the editor. Partial hypotheses are discarded at the service boundary. Empty speech reports `No speech recognized.` without changing the editor. Cancellation, stale generations, disconnects, provider failures, and cleanup never paste text.

## Configuration and coding terms

The service reads host-owned configuration at process startup. A representative configuration is:

```json
{
  "version": 1,
  "backend": "openai",
  "idleSeconds": 3600,
  "local": {
    "adapter": "nemo-parakeet",
    "modelPath": "~/.local/share/pi-dictate/models/parakeet.nemo",
    "modelSha256": "...",
    "termsPath": "~/.local/share/pi-dictate/config/coding-terms.txt",
    "boostAlpha": 1.0
  },
  "meta": {
    "model": "muse-voice-transcribe-1.0",
    "apiKeyFile": "~/.config/pi-dictate/credentials/meta-api-key",
    "termsPath": "~/.local/share/pi-dictate/config/coding-terms.txt"
  },
  "openai": {
    "model": "gpt-live-transcribe",
    "apiKeyFile": "~/.config/pi-dictate/credentials/openai-api-key",
    "delay": "low",
    "prompt": "Coding dictation",
    "termsPath": "~/.local/share/pi-dictate/config/coding-terms.txt",
    "languages": ["en"]
  }
}
```

The exact defaults are installer-generated. Unknown keys, malformed JSON, unsupported versions, invalid bounds, incompatible options, missing selected keys, symlinks, multi-line credentials, and insecure credential permissions are rejected. OpenAI `delay` is optional; a credentialed live check confirmed `low`, and accepted values are `minimal`, `low`, `medium`, `high`, and `xhigh`. Omitting it keeps the provider default. Provider endpoints are fixed in production and are not configurable through Pi or OMP. The service clears ambient proxy variables unless an explicitly reviewed proxy feature is added.

The installer seeds:

```text
~/.local/share/pi-dictate/config/coding-terms.txt
```

Use one term or phrase per line and `#` for comments. In local mode, terms feed NeMo phrase boosting. In cloud mode, validated terms may be sent as provider keyword or language-bias context, so do not place secrets or sensitive phrases in the dictionary if they must remain on the host. The dictionary is bounded to 64 KiB, 512 distinct terms, and 128 UTF-8 bytes per term. Restart after an edit:

```bash
systemctl --user restart pi-dictate.service
```

## Privacy, network, and provider policies

Local mode captures and transcribes entirely on the host after installation. The runtime uses the pinned local model with offline settings and the systemd unit denies IP networking. No audio file is created. Application-owned buffers are bounded and released after transcription, cancellation, or failure. `LimitCORE=0` and `MemorySwapMax=0` reduce additional persistence where supported. This is best-effort non-persistence, not forensic zeroization: Python, NumPy, PyTorch, CUDA, drivers, host memory management, crash handling, and swap can retain copies outside the service's direct control.

In Meta or OpenAI mode, the service connects and authenticates before recording. It then streams bounded 24 kHz PCM directly to the selected provider while recording. Stop drains `pw-record` completely before sending the provider end/commit marker, waits for one explicit final event, and returns only that bounded text. Audio is not written to disk and is not sent to Pi or OMP. Provider partials and wire events remain in the host service. The provider's current retention, terms, security, and billing policies apply to cloud audio and any context sent with the session. Review the links below before opting in, and monitor the provider account for usage charges.

Provider references:

- Meta announcement: <https://research.meta.ai/blog/introducing-muse-voice-transcribe>
- Meta speech-to-text guide: <https://ai.developer.meta.com/docs/speech-to-text>
- Meta Realtime Voice API: <https://ai.developer.meta.com/docs/api-reference/voice/realtime>
- Meta voice event schemas: <https://ai.developer.meta.com/docs/api-reference/voice/schemas>
- Meta authentication: <https://ai.developer.meta.com/docs/getting-started/authentication>
- Meta terms: <https://ai.meta.com/terms/>
- OpenAI Realtime transcription: <https://developers.openai.com/api/docs/guides/realtime-transcription>
- OpenAI Realtime WebSocket: <https://developers.openai.com/api/docs/guides/realtime-websocket>
- OpenAI speech-to-text: <https://developers.openai.com/api/docs/guides/speech-to-text>
- OpenAI `gpt-live-transcribe`: <https://developers.openai.com/api/docs/models/gpt-live-transcribe>
- OpenAI terms: <https://openai.com/policies/terms-of-use/>
- OpenAI privacy policy: <https://openai.com/policies/privacy-policy/>

The service uses only the documented public endpoints. It does not reuse Pi's or OMP's provider auth store, put keys in URLs, follow credential-bearing redirects, or use the undocumented `shortwave.facebook.com` Muse Code endpoint.

## Local model, attribution, and measured behavior

Local mode uses NVIDIA's `parakeet-tdt-0.6b-v3` through NeMo. The model archive is about 2.4 GB, and the locked Python environment was about 5.6 GB in the Phase 0 prototype. On the tested RTX 4090, cold preparation took about 10 seconds with phrase-boost setup, warm inference was comfortably faster than real time, and peak CUDA allocation was about 5.1 GB for short clips and 6.15 GB for five minutes. The service caps a local recording at five minutes, approximately 9.6 MB of 16 kHz mono PCM16. Cloud sessions use the same five-minute Dictate cap even though provider sessions can be longer.

See [`../../docs/dictate/parakeet-attribution.md`](../../docs/dictate/parakeet-attribution.md) for the pinned revision, SHA-256, CC BY 4.0 model terms, NeMo Apache 2.0 terms, and source links. The repository does not redistribute model weights.

The service remains warm for the configured idle period, one hour by default, while no recording, inference, preparation worker, or protocol activity is active. Explicit idle settings survive upgrades. Idle exit releases local model/GPU resources. A later socket connection activates a fresh service.

## Service operations and troubleshooting

```bash
systemctl --user status pi-dictate.socket pi-dictate.service
journalctl --user -u pi-dictate.service -n 100
systemctl --user restart pi-dictate.service
systemctl --user stop pi-dictate.service
./services/dictate/install.sh check
```

Stopping the service leaves the socket unit able to reactivate it. Stopping `pi-dictate.socket` removes the socket path. Service output is bounded and does not log keys, raw audio, transcripts, provider request bodies, or partial hypotheses by default.

### Socket or activation failure

```bash
ls -l "$XDG_RUNTIME_DIR/pi-dictate.sock"
systemctl --user status pi-dictate.socket pi-dictate.service
journalctl --user -u pi-dictate.service -n 100
```

The socket should be mode `0600` and owned by the current user. Run `/dictate-status` after a restart to confirm the selected backend and model. Restart the sandboxed Pi or OMP process after a nono policy change.

### Local PipeWire, CUDA, or model failure

```bash
wpctl status
pw-record --raw --format s16 --rate 16000 --channels 1 - >/dev/null
nvidia-smi
```

Press `Ctrl+C` after checking capture. Confirm the model archive checksum and that the local systemd unit still denies IP networking. CUDA model startup requires a local abstract Unix listener, so the managed local drop-in must reset `SystemCallFilter=` and enable `PrivateNetwork=yes`, alongside `RestrictAddressFamilies=AF_UNIX` and `IPAddressDeny=any`. Run `./services/dictate/install.sh configure --backend local` to regenerate the managed policy rather than adding an unvalidated override. A local preparation failure must not start the recorder.

### Cloud key, DNS, TLS, or provider failure

Run `./services/dictate/install.sh check` and verify the selected credential file is a regular mode-`0600` file owned by the service user. Confirm the cloud drop-in is active, DNS works for the fixed provider endpoint, and the host can establish outbound TLS. Do not add a key to a command line or systemd environment. `meta_*` and `openai_*` service errors are intentionally bounded and redacted; provider request bodies are not a debugging log.

For an explicit live contract check, first select the cloud backend, then provide a non-sensitive raw 24 kHz mono PCM16 fixture of at most five seconds:

```bash
~/.local/share/pi-dictate/venv/bin/python -m pi_dictate_service.live_smoke /path/to/sample.pcm
```

This command immediately sends the sample to the configured provider and may incur charges. It reads only the managed selected credential, does not accept a literal key, rejects symlinked or oversized samples, and does not write audio.

### Busy, timeout, or duration errors

The service allows one generation globally. A cancelled preparation or inference worker can remain busy until its non-interruptible operation finishes. A stalled cloud stream, queue overflow, provider timeout, recorder failure, or five-minute limit discards the generation rather than returning a plausible incomplete transcript. Wait for it to settle or restart the service if the owning client crashed and the worker is stuck.

## niri and Ghostty

No compositor-global binding is required. Confirm the live niri configuration does not claim `Alt+V` or `Alt+N`, then validate it outside the agent sandbox:

```bash
niri validate
```

The shortcuts should reach Pi or OMP only while its main editor has focus. No `wl-copy`, `wtype`, `ydotool`, X11 injection, or compositor spawn binding is used.

## Uninstall

```bash
./services/dictate/install.sh uninstall
```

Uninstall disables the socket, removes installer-managed unit copies, reloads systemd, and removes the installed runtime. It preserves `~/.config/pi-dictate/` and credentials by default. Use the installer's explicit, confirmed `--purge-config` path only when those credentials and settings should be removed. Uninstall does not remove unmanaged unit files.
