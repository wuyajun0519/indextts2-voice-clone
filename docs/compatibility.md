# Compatibility contract

The workbench does not install or redistribute IndexTTS2. Users connect it to an existing Gradio deployment.

Minimum expected contract:

- a reachable HTTP(S) base URL;
- a public Gradio API endpoint, normally `/gen_single`;
- audio upload for the voice reference;
- text input for synthesis;
- optional emotion-reference audio and emotion weight;
- an audio file in the response.

The client supports two `/gen_single` profiles without forcing one into the other:

- the official 24-input IndexTTS2 profile;
- a custom 25-input profile that inserts `speech_speed` at input index 16.

When users test the Windows connection, the client inspects the selected endpoint in Gradio's `/config` response and automatically adopts a detected 24- or 25-input template. The parameter panel hides `speech_speed` for the official profile and shows it only for the custom profile. Existing saved 25-input configurations remain unchanged.

Deployments with a different endpoint, input count or parameter order may require editing the template in settings. Model weights and server-side code remain subject to their own licenses.
