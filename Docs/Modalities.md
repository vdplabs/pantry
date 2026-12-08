# Modalities

pantry packages declare one or more **modalities**. Resolve and HTTP routes are modality-aware: a chat pack never answers an image or music request.

## Supported today

| Modality key | Package `role` (typical) | HTTP | Runtime |
| --- | --- | --- | --- |
| `text` (resolve also accepts `chat`) | `chat` | `POST /v1/chat/completions` | `echo`, `mlx`, `cuda` |
| `embed` (also `embeddings`) | `embed` | `POST /v1/embeddings` | `echo_embed`, `mlx` |
| `stt` (also `transcribe`) | `transcribe` | `POST /v1/audio/transcriptions` | `echo_stt`, `mlx_whisper` |
| `image_gen` (also `image`) | `image_gen` | `POST /v1/images/generations` | `echo_image`, `mflux` |
| `music` (also `audio_gen`) | `music` | `POST /v1/audio/generations` | `echo_music`, `mlx_audiogen` (optional extra) |
| `video` | `video` | `POST /v1/video/generations` | `echo_video`, `ltx_video` |
| `vision` | `vision` | chat with images / VLM paths | `echo_vlm`, `mlx_vlm` |
| `rerank` | `rerank` | `POST /v1/rerank` | `echo_rerank`, `mlx` |
| `governance` | `governance` | `pantry policy activate` | n/a (signed allowlist pack) |

## Resolve rules

1. Request `modality` is normalized (`chat` → `text`, `stt` / `transcribe` → `stt`, `embeddings` → `embed`).
2. Only packages whose `modalities` list contains that key are candidates.
3. There is **no** fallback to `role: chat` for non-text requests.
4. Soft aliases are scoped: `chat-compact` / `chat-standard` / `chat-extreme` → text; `chat-auto` → query router then a chat tier (see [API.md](API.md#query-router-optional)); `embed-compact` → `embed`; `whisper-1` / `whisper-compact` → `stt`; `image-standard` / `image-compact` → `image_gen`; `music-compact` → `music`; `video-compact` → `video`.

```bash
pantry resolve --modality chat --quality compact
pantry resolve --modality embed --quality compact
pantry resolve --modality stt --quality compact
pantry resolve --modality image_gen
pantry resolve --modality music
pantry resolve --modality video
```

## Speech-to-Text (Whisper)

```bash
curl -s http://127.0.0.1:18787/v1/audio/transcriptions \
  -F "file=@memo.wav" \
  -F "model=whisper-1" \
  -F "response_format=verbose_json"
```

## Embeddings

```bash
curl -s http://127.0.0.1:18787/v1/embeddings \
  -H 'content-type: application/json' \
  -d '{"model":"embed-compact","input":"Hello unified memory"}'
```

## Image generations

```bash
curl -s http://127.0.0.1:18787/v1/images/generations \
  -H 'content-type: application/json' \
  -d '{"model":"flux-schnell","prompt":"a blue square on metal","size":"512x512"}'
```

## Video generations

```bash
curl -s http://127.0.0.1:18787/v1/video/generations \
  -H 'content-type: application/json' \
  -d '{"model":"video-compact","prompt":"clouds over mountains","seconds":2,"response_format":"b64_json"}'
```

## Music / audio generations

```bash
curl -s http://127.0.0.1:18787/v1/audio/generations \
  -H 'content-type: application/json' \
  -d '{"model":"music-compact","prompt":"lo-fi study beat","duration_seconds":5,"response_format":"b64_json"}'
```

Optional real engine: `pip install 'pantry[music]'` (mlx-audiogen). Echo scaffolds remain available for wiring tests.
