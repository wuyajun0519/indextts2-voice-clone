# Release process

1. Run `python3 -m unittest discover -s tests -v`.
2. Run `scripts/build_release.command` on macOS.
3. Test the ZIP and DMG on a clean macOS user account.
4. Confirm that first launch creates data only under `~/Library/Application Support/IndexTTS2 Voice Clone`.
5. Confirm that no `config.json`, database, log, reference voice, generated media or run folder is present inside the release.
6. Create a GitHub release and attach `IndexTTS2-Voice-Clone-v0.1.0-macOS-arm64.zip` and `IndexTTS2-Voice-Clone-v0.1.0-macOS-arm64.dmg` from `dist/`. The version and architecture are derived automatically during the build.

The default build uses ad-hoc signing. For a trusted public binary, replace it with Developer ID signing and notarize the app before uploading.
