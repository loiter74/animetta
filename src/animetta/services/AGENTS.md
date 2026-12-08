# SERVICES — PROVIDER IMPLEMENTATIONS

**Generated:** 2026-12-08
**Commit:** 71f0989e

> Parent: [../AGENTS.md](../AGENTS.md) — backend-wide conventions.

## OVERVIEW

Flat service implementations for LLM, ASR, TTS, VAD, singing (RVC/SVC), Live2D, Bilibili danmaku, dialogue, Earth exploration, expression effects, humor, program scripts, scene analysis, meme processing, voice conversion, and audio separation. Follows consistent provider plugin pattern: ABC interface → implementations → factory → `__init__.py` re-exports.

**⚠️ Services were flattened — no `speech/` or `intelligence/` nesting.**

## STRUCTURE

```
services/
├── llm/                    # LLM (5 providers: deepseek, openai, glm, ollama, local_lora)
├── asr/                    # ASR (5 providers: funasr, faster_whisper, glm, mimo, mock)
├── tts/                    # Text-to-Speech — core/contrib layered
│   ├── interface.py        # TTSInterface ABC
│   ├── factory.py          # TTSFactory
│   ├── mock_tts.py         # Testing stub
│   ├── edge_tts.py         # core: active — zero-dep
│   ├── qwen3_tts.py        # core: active — default
│   ├── gpt_sovits_tts.py   # core: active — local
│   ├── dashscope_tts.py    # core: DashScope cloud TTS
│   ├── mimo_tts.py         # core: MiMo TTS
│   ├── remote_tts.py       # core: remote HTTP TTS
│   ├── failover_tts.py     # provider failover orchestration
│   ├── streaming.py        # streaming helpers
│   ├── audio_validation.py # output audio validation
│   ├── emotion_instructions.py # emotion instruction mapping
│   └── contrib/            # maintained / experimental
│       ├── glm_tts.py
│       ├── kokoro_tts.py
│       ├── vibe_voice_tts.py
│       ├── chattts_tts.py
│       └── glados_effect.py
├── vad/                    # VAD (silero, mock)
├── vc/                     # Voice conversion (RVC, mock)
├── separation/             # Audio source separation (Demucs, mock)
├── audio/                  # Audio pipeline (processor + VAD wrappers)
├── live2d/                 # Live2D action queue + viseme sync
├── singing/                # RVC/SVC song synthesis pipeline
│   ├── interface.py        # SingingInterface ABC
│   ├── svc_pipeline.py     # RVC/SVC chain orchestrator
│   ├── rvc_bridge.py       # RVC voice conversion
│   ├── svc_bridge.py       # SVC voice conversion
│   ├── mixer.py            # Audio mixing
│   ├── separator.py        # Source separation (Demucs)
│   ├── lyrics.py           # Lyric alignment / synthesis
│   └── bilibili.py         # Bilibili song ID integration
├── bilibili/               # Bilibili danmaku livestream service
│   ├── danmaku_service.py  # WebSocket danmaku listener
│   ├── gateway.py          # Danmaku gateway API
│   ├── reply_queue.py      # Reply queue scheduling
│   ├── reply_admission.py  # Reply admission policy
│   ├── response_policy.py  # Response policy
│   ├── reply_media.py      # Reply media handling
│   ├── livestream_session.py # Session state
│   ├── livestream_state.py   # Shared livestream state
│   ├── meme_collector.py   # Trending video + meme collection (moved from meme/)
│   ├── interaction_learner.py # Danmaku interaction pattern learning
│   ├── proactive_topics.py # Proactive topic generation
│   ├── replay_gateway.py   # Program replay gateway
│   └── event_normalizer.py, models.py, text_utils.py, danmaku_buffer.py, api.py, meme_prompts.py, meme_utils.py
├── dialogue/               # Strict two-pass dialogue contracts + services
├── earth/                  # Private Earth exploration capability
├── effects/                # Expression effect runtime
├── humor/                  # Humor Agent (parse, filters, prompts)
├── program_script/         # Configurable linear livestream program scripts
├── scene_analysis/         # Cached room-level livestream scene analysis
└── meme/                   # Meme pattern detection
    ├── analyzer.py         # Meme matching logic
    └── styles.py           # Meme styles
```

## WHERE TO LOOK

| Task | Location | Notes |
|------|----------|-------|
| Add LLM provider | `llm/` | Implement `LLMInterface`, use `@ProviderRegistry` |
| Add ASR provider | `asr/` | Implement `ASRInterface` |
| Add TTS provider | `tts/` | Core at top level, contrib/ for experimental |
| Add VAD provider | `vad/` | Implement `VADInterface` |
| Singing pipeline | `singing/` | `svc_pipeline.py` orchestrates RVC → SVC chain |
| Bilibili danmaku | `bilibili/danmaku_service.py` | WebSocket listener; reply pipeline in `bilibili/reply_*.py` |
| Reply admission | `bilibili/reply_admission.py` + `reply_queue.py` | Admission policy + queue scheduling |
| Scene analysis | `scene_analysis/` | Cached room-level livestream scene state |
| Program scripts | `program_script/` | Configurable linear livestream scripts |
| Humor agent | `humor/` | Parsing, filters and prompts |
| LLM streaming | `llm/openai_llm.py` | Reference — 392 lines |
| VAD processing | `vad/silero_vad.py` | 315 lines — audio chunk processor |
| Audio pipeline | `audio/` | Pre/post-processing wrappers |
| Live2D viseme sync | `live2d/viseme_sync.py` | Phoneme → viseme mapping |

## KEY PATTERNS

- **Interface → Implementation → Factory → Re-export**: Every provider domain follows this exact pattern.
- **`@ProviderRegistry.register_service`**: Decorator-based registration (ADR-003). No if/elif chains.
- **Config + Service pairing**: Provider configs at `config/providers/{type}/` mirror implementations here.
- **Streaming**: LLM responses stream via `astream()` — never buffer full response (ADR-004).

## ANTI-PATTERNS

- ❌ Never use `if/elif` chains for provider selection — use `@ProviderRegistry`
- ❌ Never buffer full LLM response before output — stream tokens (ADR-004)
- ❌ Do not add new providers without corresponding config class at `config/providers/`
- ❌ Do not nest services under `speech/` or `intelligence/` — services are flat

## NOTES

- 17 service types: llm, asr, tts, vad, vc, separation, audio, live2d, singing, bilibili, dialogue, earth, effects, humor, program_script, scene_analysis, meme
- `live/` was renamed to `bilibili/`; meme collection files moved from `meme/` into `bilibili/`
- TTS: 6 core top-level providers (edge, qwen3, gpt_sovits, dashscope, mimo, remote) + failover + mock + 5 contrib
- Mock implementations exist for all core provider types — use for testing and CI
