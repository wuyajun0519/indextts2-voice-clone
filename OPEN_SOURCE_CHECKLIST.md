# Voice-clone open-source checklist

## Completed

- Scope restricted to the standalone voice-cloning client.
- Current production voice-clone UI selected as the source of truth.
- MIT license added.
- Fixed personal LAN addresses and absolute user paths removed from defaults.
- Runtime config, project history, reference voices, generated audio, logs and caches excluded.
- Creator dashboard, avatar generation, knowledge base and auxiliary tools excluded from the repository.
- Runtime data moved to `~/Library/Application Support/IndexTTS2 Voice Clone` with safe legacy copying.
- Python 3.13 upload compatibility added without `cgi`.
- Output download path containment added.
- Responsible-use and security documents added.
- Unit tests and GitHub Actions added.
- Reproducible App/ZIP/DMG build script added.
- Two sanitized screenshots and a short interface demo added.

## Before the first public binary release

1. Test ZIP and DMG on a clean macOS user account.
2. Add Developer ID signing and notarization, or clearly document Gatekeeper steps.
3. Confirm compatibility against the intended IndexTTS2 `/gen_single` deployment.
4. Enable GitHub private vulnerability reporting and add the first version tag.

## Never publish

- The maintainer's real voice references or generated projects.
- `config.json`, local server addresses, logs or run folders.
- The private creator dashboard, avatar module, knowledge database or auxiliary tools.
