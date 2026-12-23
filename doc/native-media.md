# Native Telegram media (opt-in)

Set `COCO_NATIVE_MEDIA=1` in the bot process environment and restart CoCo.
Unset it to restore existing file-path and transcription behavior. Use a bound
local topic directly, not dashboard steering. Downloaded attachments stay in
the local CoCo media directories. Treat these directories as private.

Image documents use `localImage`. Audio documents, voice notes and audio use
`localAudio` only if both turn schemas advertise it. Restart after upgrading
Codex. Schema support does not imply gateway support. Native mode does not
fall back to Whisper or local frame extraction.

MP4 and video WebM use a **separate** hosted Responses request, not the Codex
conversation or its queue. Configure `COCO_VIDEO_BASE_URL` (HTTPS API root
including `/v1`, or loopback), `COCO_VIDEO_MODEL` and `COCO_VIDEO_API_KEY`
only if the provider is trusted to receive full videos and captions. Supply
secrets through the service environment, never through chat or Git. The
provider must support Files upload/deletion and hosted `video_read`. CoCo
requests deletion after analysis. On cleanup failure check provider storage.
The standalone answer is not retained in the Codex thread.

For Sub2API Codex account staging, set `COCO_SUB2API_CODEX_VIDEO=1`.
This MP4-only mode adds `X-Sub2API-Video-Backend: codex` on upload only.
Enable `codex_video_read_bridge` for the relevant gateway group/accounts.
