# MindSync Canvas Context

## Current State

- CLI version: `0.9.0`; Bridge version: `0.3.1`; Delivery version: `0.1.0`.
- Bridge: `127.0.0.1:8787`, loopback only.
- Delivery: `127.0.0.1:8790`, loopback only. It monitors completed Bridge video jobs and Quark userscript events, copies videos to `outputs/mindsync-delivery/`, deduplicates by SHA-256, sends macOS notifications, and imports into the currently open Jianying draft media library after 12 seconds of keyboard/mouse idle time. It never edits Jianying draft JSON and never adds media to the timeline.
- Quark manual-task coverage uses the local userscript at `http://127.0.0.1:8790/mindsync-delivery.user.js`. Its first run baselines existing history; later completed cards trigger the card's own download button. It does not open a second MindSync profile, so it avoids invalidating the Quark login. Installation still requires Quark/Tampermonkey UI approval.
- n8n: `127.0.0.1:5678`, workflow `MindSync Local Canvas` is published.
- Form entry: `http://127.0.0.1:5678/form/mindsync/form`.
- Webhook entry: `POST http://127.0.0.1:5678/webhook/mindsync/generate`. It also accepts read-only `kind=feishu_extract` requests.
- Bridge runs headless by default and polls MindSync adaptively (`3s`, `6s`, `12s`, then `15s`). n8n reads Bridge state every `5s`.
- `/health` exposes the loaded Bridge/CLI versions, headless mode, queue state, and polling interval so stale processes are visible immediately.
- Any old `/form-waiting/*` page predating the latest n8n restart is stale. Open the form entry again.
- 2026-08-10 read-only verification: `doctor --headless` returned `ready`; `status-latest --headless` returned `completed`, 20 hydrated records, and stable fingerprint `d92337abd2644f3b`. No paid task was submitted during this verification.
- 2026-08-11 authorized subtitle-removal upload test: Bridge job `46789db1433547d8b88b30367ae984d3` uploaded `mindsync-at-video-test.mp4` (4.096 seconds, 2,488,219 bytes) once with a stable idempotency key. MindSync did not expose a new history card within 30 seconds or after delayed read-only checks; history remained five completed records, so the job terminated as `submission_unknown` with `SUBMITTED_STATUS_UNKNOWN` and was not retried. The test filename was not present in the five existing cards. Treat any further upload as a new manual test, not an automatic retry.
- The same test found that the current subtitle result button does not emit a Playwright download event. CLI `0.9.0` now falls back to the selected card's authenticated HTTPS `<video>` source and validates the downloaded file header. Real download verification succeeded for fingerprint `84b907c491299c03`, producing `outputs/mindsync-canvas/subtitle-download-existing-test.mp4` (MP4, 3,357,129 bytes, 7.434 seconds). This validates status/fingerprint/download behavior but is an existing completed result, not the result of the unknown upload.

## Form Context Contract

1. Page 1 creates `kind` (`video`, `image`, `subtitle_removal`, or `feishu_extract`).
2. Page 2 keeps `kind` in a hidden field and creates `model`.
3. The model switch routes to one model-specific capability form. That form keeps both `kind` and `model` as hidden fields and collects a fuzzy request, an optional prompt supplement, asset strategy, reference mode, assets, ratio, resolution, quantity, a model-specific video duration dropdown, and explicit confirmation. Verified duration sets include Seedance 2.5 `4–30`, Sora-2 `4/8/12`, Veo-3.1 `4/6/8`, Wan2.6-I2V `2–15`, Kling V3 `3–15`, Gemini-Omni `3–10`, and the remaining listed Seedance/HappyHorse ranges recorded in `build-workflow.mjs`.
4. `校验并构建请求` expands the fuzzy request into a bounded prompt, chooses `全能参考` or `首尾帧` when reference mode is automatic, validates the accumulated context, and creates the Bridge body. The internal `context` object is retained in the n8n execution data but is not sent to MindSync.
5. Bridge `asset_strategy=auto` selects recent matching media only from `work/mindsync-canvas/input/` and `outputs/mindsync-assets/`; `manual` validates supplied paths and `none` sends no assets.

6. `video_batch` is a separate two-stage path. The form exposes model-specific duration dropdowns for ten optional script segments and creates a Bridge `review_required` batch. The review page shows the batch ID, ordered assets, model settings, duration and prompt hash for every populated segment; only its explicit confirmation calls `/v1/batches/{id}/submit`. Webhook callers must use `action=prepare` with a stable `idempotency_key`, then a separate `action=submit` request with JSON boolean `confirm: true`. Batch submission is one CLI/browser session: the first item uploads the ordered references, later items reuse them. Unknown submission, authentication loss or page drift stops the remainder without retry.

`subtitle_removal` skips the model switch and uses a dedicated form containing one `video_path` plus explicit confirmation. The normaliser emits only `kind`, an empty prompt, one asset, `asset_strategy=manual`, and `confirm=true`. Bridge and CLI then enforce MP4/MOV, 500MB, 30 seconds, allowed-path restrictions, single-account serialization, and no retry after an unknown submission. The CLI/MCP commands are `doctor_remove_subtitles`, `prepare_remove_subtitles`, `remove_subtitles`, `status_latest_remove_subtitles`, and `download_latest_remove_subtitles`; the mutating MCP call requires boolean `allow_upload=true` and `confirm=true`.

`feishu_extract` is a separate, read-only branch. It validates an HTTPS Feishu/Lark Sheets, Docs or Wiki URL, calls `POST /v1/feishu/extract`, and returns an extracted review plan from `state/feishu-extracts/`. It must never reach the job-submission node, use the MindSync profile, upload a file, or consume account credits. The Bridge uses official Feishu OpenAPI credentials from `FEISHU_APP_ID` and `FEISHU_APP_SECRET` only; no secrets belong in the n8n workflow, source tree, output plan, or handoff package. If credentials or document scope are absent it returns a deliberate `FEISHU_AUTH_REQUIRED` or `FEISHU_PERMISSION_DENIED` result rather than screen-scraping browser data.

Generation Webhook callers may send `request` (preferred) or an already-built `prompt`, plus `asset_strategy` (`auto`, `manual`, or `none`) and `reference_mode` (`自动选择`, `全能参考`, or `首尾帧`). Subtitle-removal callers send `kind=subtitle_removal`, exactly one path in `assets`, and no generation settings. Every caller must supply a JSON boolean `confirm: true`; the same validation is applied before a paid Bridge submission.

MindSync history may render skeleton cards and may omit a remote task ID. The CLI waits for card hydration and computes a stable fingerprint that excludes status-only text. Bridge may reconcile an ID-less task only while that fingerprint remains identical; a mismatch is terminal and must never trigger a paid retry.

The current automated suite passes `123` tests plus `23` subtests. The no-ID stable-fingerprint path, skeleton filtering, serial execution, idempotency, path restrictions, terminal unknown submissions, failed-download cleanup, profile lock, person asset ID validation, safe person asset download path, subtitle media validation, dual confirmation, subtitle fingerprint binding, authenticated subtitle-video source fallback, Bridge/manual delivery discovery, download binding, video hash deduplication, idle queuing, unknown-import termination, and multi-video ZIP expansion all have coverage.

CLI `assets-list` / `asset-download` and MCP `list_person_assets` / `download_person_asset` handle the first person-asset-library integration. Downloads are restricted to `outputs/mindsync-assets/` (or `MINDSYNC_ASSET_ROOT`) and are immediately eligible for the existing n8n auto-asset strategy. All browser commands share the profile lock, including commands launched by the Bridge.

CLI `match-xlsx-assets` and MCP `match_xlsx_person_assets` parse embedded XLSX images and match them against local image files or ZIP asset packages with a watermark-tolerant perceptual signature. Automatic acceptance requires both a score threshold and a runner-up margin; ambiguous items stay in `manifest.json` as candidates. MCP XLSX input is restricted to `work/mindsync-canvas/input/` (or `MINDSYNC_XLSX_INPUT_ROOT`). Bridge/n8n remain unchanged because matched files use the existing `outputs/mindsync-assets/` root.

## Updating Options

The model and capability snapshot is generated by `n8n/workflows/build-workflow.mjs`. Update the arrays and the per-model capability map only after a read-only MindSync page check. Keep the same duration rules in `mindsync_cli.VIDEO_MODEL_DURATIONS`; the n8n Code node, Bridge request model, and CLI all reject unsupported model-duration pairs. Regenerate and run `n8n/import-workflow.sh`, which imports and publishes the current version; never test option changes by clicking the final generation button.
