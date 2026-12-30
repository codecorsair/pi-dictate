# TinyASR attribution

The `tinyasr` local adapter uses Telegram's TinyASR runtime and `en-ru-uk` model. The repository does not redistribute either one: the installer clones the commit below, builds the runtime with Cargo, and unpacks the models it contains.

- **Source:** <https://github.com/dkaraush/tinyasr>
- **Revision:** `c2e03f26442ab2e4b9e14c3919a85eede2f86d84`
- **Model:** `en-ru-uk.tzf` from [`TelegramMessenger/TinyASR`](https://huggingface.co/TelegramMessenger/TinyASR)
- **License:** Apache License 2.0; the installer keeps a copy beside the model
- **Training data:** primarily [YODAS v3](https://huggingface.co/datasets/espnet/yodas3) (CC BY 3.0); see the dataset card for per-source attribution
- **Voice activity detection:** [Silero VAD](https://github.com/snakers4/silero-vad) (MIT)

The model and VAD checksums are pinned in `services/dictate/install.sh`.
