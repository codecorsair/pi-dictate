# TinyASR attribution

The `tinyasr` local adapter uses Telegram's TinyASR runtime and language packs. The repository does not redistribute either one: the installer fetches the sources of the commit below, builds the runtime with Cargo, and downloads the models it needs from the same commit.

- **Source:** <https://github.com/dkaraush/tinyasr>
- **Revision:** `c2e03f26442ab2e4b9e14c3919a85eede2f86d84`
- **Models:** `en-ru-uk.tzf` by default, and any packs added with `install.sh language`, from [`TelegramMessenger/TinyASR`](https://huggingface.co/TelegramMessenger/TinyASR)
- **License:** Apache License 2.0; the installer keeps a copy beside the model
- **Training data:** primarily [YODAS v3](https://huggingface.co/datasets/espnet/yodas3) (CC BY 3.0); see the dataset card for per-source attribution
- **Voice activity detection:** [Silero VAD](https://github.com/snakers4/silero-vad) (MIT)

The model checksums are pinned in `services/dictate/src/pi_dictate_service/packs.py`, and the VAD checksum in `install.sh` and `languages.py`.
