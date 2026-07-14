# Compatibility contract

The workbench does not install or redistribute IndexTTS2. Users connect it to an existing Gradio deployment.

Minimum expected contract:

- a reachable HTTP(S) base URL;
- a public Gradio API endpoint, normally `/gen_single`;
- audio upload for the voice reference;
- text input for synthesis;
- optional emotion-reference audio and emotion weight;
- an audio file in the response.

The UI can inspect the server's Gradio configuration and stores the selected 25-item input template locally. Deployments with a different endpoint or parameter order may require editing the template in settings. Model weights and server-side code remain subject to their own licenses.
