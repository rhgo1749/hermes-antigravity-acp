# Multimodal media contract: image / audio / video

Status of multimodal input across the three layers this plugin touches:

1. the official unified CLI ACP server (what it declares it accepts),
2. the Hermes core send path (when native media parts are produced at all),
3. this plugin's wiring (what actually goes on the ACP wire).

Observed 2026-12-18 against the pinned unified CLI build (`1.5.32`) and the
Hermes core tree in production use. No credentials were used for the server-side
observation: an unauthenticated `initialize` handshake returns the capability
declaration directly.

## Server declaration (protocol level)

The official ACP server's `initialize` result carries:

```json
"agentInfo": { "name": "Antigravity ACP Server", "version": "<pin>" },
"promptCapabilities": { "image": true, "audio": true, "embeddedContext": true }
```

- The same triple was recorded in the 1.4.4 clean-room evidence
  ([official-server-1.4.4-clean-room-e2e](official-server-1.4.4-clean-room-e2e-2026-11-07.md))
  and re-verified unchanged on the current pin — it is a stable server contract,
  not a version artifact.
- There is **no `video` key**: video is never declared as a prompt content type.

## Core send path (when parts are produced)

Hermes core turns user attachments into provider content parts through a single
media seam shared by every surface (CLI, TUI, desktop/webapp, messaging gateway):

- **Image** — native inline image parts on vision-capable routes; this plugin has
  always been on that path.
- **Audio** — becomes one `input_audio` part (`{"data": <base64>, "format": ...}`)
  only when the route's audio verdict is `True`. The verdict resolves in order:
  config override (`model.supports_audio`, `providers.<p>.models.<m>.supports_audio`)
  → official catalog lookups for known canonical providers → public model-metadata
  catalogs. A custom provider lane that no catalog knows resolves to *unknown*,
  which the gate treats as **text mode**: the attachment degrades to a plain-text
  hint line (`[Audio attached at: <path> | <duration>]`) instead of a part.
- **Video** — decomposed upstream into uniformly sampled timestamped JPEG frames
  plus the soundtrack; frames are images (they ride the image path when the
  vision verdict is `True`), and the soundtrack follows the separate audio verdict.

Consequence: on lanes whose model names no catalog knows, audio attachments never
become parts — nothing is silently dropped, because nothing was ever sent. This is
why the plugin's then-missing audio mapping had zero user-visible impact.

## Plugin wiring matrix (default Parked engine)

| Modality | Server declares | Core produces parts here? | Plugin wires it? (Parked) | Net behavior today |
|---|---|---|---|---|
| Image | `image: true` | yes (vision-capable routes) | **yes** — inline blocks | Works end to end |
| Audio | `audio: true` | only with a known-capability verdict; unknown lanes → text hint | **yes** — inline `audio` blocks (`[audio #m]`, capped) | Works end to end once the verdict opens (Link-3 shipped) |
| Video | not declared | frames (images) + soundtrack-as-audio decision | frames ride the image path; Parked sends no direct video blocks | Partial: visuals only, via frames |

Image wire shape produced by this plugin (`_Images.blocks()` in
`hermes-plugin/antigravity-acp/parked/conversation.py`): each prompt interleaves
text blocks with `{"type": "image", "mimeType": ..., "data": ...}` blocks placed
right after their visible `[image #n]` marker; images are numbered per session and
capped per prompt (newest kept, skipped ones noted). URL-only image parts become a
text placeholder pointing at the host-side vision tool instead of an attachment.

Inline `input_audio` parts follow the same pattern (#249 Link-3): each valid clip becomes a visible `[audio #m]`
marker plus its inline `{"type": "audio", "mimeType", "data"}` block right after it — numbered per session,
deduplicated by bytes (same clip reuses its number), newest 4 attached per prompt, and unsupported formats,
invalid base64, or oversize clips degrade to fixed text markers that never carry raw data.

## Native audio: the three links, and where each stands

Native audio through this provider requires all three links to exist **in order**:

1. **Plugin declares/accepts media capability** — *open (upstream core)*: today there is no manifest or
   registration surface for a plugin to declare "this route takes `input_audio`
   blocks"; the core gate only reads config overrides and catalogs. Adding a
   declaration seam here is prerequisite work, not optional polish.
2. **Core opens the gate** — *open (per-lane decision)*: once the verdict resolves `True` (via such a
   declaration or an explicit operator override), the send path starts producing
   native audio parts for the lane.
3. **Plugin maps parts to ACP blocks** — *shipped (#249 Link-3)*: each valid `input_audio` part becomes a
   visible `[audio #m]` marker with an inline `{"type": "audio", "mimeType", "data"}` block right after it,
   mirroring what `_Images` does for images. Inline data only — stage-1 probes showed `resource_link` file
   references degrade to plain path text on the deployed surface (same class as video, #250), so no link-style
   mapping exists here.

Bounds and fallbacks (Link-3): duplicate bytes reuse their number within a session; the newest **4** clips attach
per prompt (`MAX_PROMPT_AUDIOS`); each clip is capped at **2 MiB** of raw audio (`MAX_PROMPT_AUDIO_BYTES`, keeping
one JSON-RPC stdio line bounded well below Core's own 50 MiB inline ceiling). Unsupported format, invalid base64,
or an oversize clip degrades to a fixed text marker — raw base64 never reaches prompt text.

Stage-1 wire-probe observations on the deployed surface (unified CLI 1.5.32, tone fixtures): inline `audio/wav` and
`audio/mpeg` blocks were heard with zero errors, `end_turn`, and no foreign tool frames; a ~213 KB-base64 5 s clip
was heard cleanly in ~4.2 s while a same-size 10 s clip showed latency/quality degradation (14–31 s) — the reason
the caps above stay conservative for voice notes.

Guardrail after Link-3: keep `supports_audio` overrides **off per lane until that lane is verified end to end** —
opening the gate stays link 2's decision (operator), not the plugin's. Before Link-3 shipped, a wrongly-opened lane
injected unmapped-part junk into prompts silently; now it at least delivers heard audio within the caps above.

## Related behavior notes

- Nested image-analysis prompts (host-side vision tool relaying through a model
  lane) interact with the foreign-tool tripwire separately from media wiring; see
  issue #244 for the observed production shape.
- Quota-class in-band digests are owned by `parked/vendor_digest.py` and the mux
  guard (#241, #242) — orthogonal to this contract.
