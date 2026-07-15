# Security

The local macOS services bind to `127.0.0.1` and are intended for a single-user desktop environment.

- Do not expose ports `8787-8797` to the public Internet.
- Only connect the app to IndexTTS2 servers you trust.
- The Windows inference endpoints currently use plain HTTP and do not provide authentication. Keep them on a trusted LAN or place them behind a secure authenticated tunnel.
- Do not commit `config.json`, run folders, databases, logs, uploaded audio, reference voices, or generated media.

To report a vulnerability, use **Security → Report a vulnerability** in this repository. Please do not disclose exploitable details in a public issue.
