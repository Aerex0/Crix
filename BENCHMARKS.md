# Benchmarks

## Offline speed

How long Incanta takes from the moment you stop talking to what you see and
hear: the first action, the first audio of the reply, and the end of the
task. Each test runs offline through the real agent loop, router, tool
registry, safety checks and latency clock, with stand-ins for speech to text,
the model, the speech engine and the app, so anyone can rerun it:

```sh
incanta bench speed                        # the tables below, on your machine
incanta bench speed --ttft-ms 0 --tps 0    # Incanta's own overhead, model time removed
incanta bench speed --render               # rebuild this page from benchmarks/
```

Every number on this page comes from the raw runs in [`benchmarks/`](benchmarks/)
(every run, every mark); `incanta bench speed --render` writes this file from them.

Columns, in ms from the end of speech:

- **action**: the first input reached the app (a D-Bus call, an accessibility action or a pointer event).
- **first audio**: the reply started playing.
- **done**: the agent finished the turn.
- **model calls** per run, **tokens in** (prompt and tool schemas sent to the model, estimated at 4 characters a token, plus about 1100 per screenshot), **screenshots** sent to the model, and **success** (the expected tools ran and a reply was spoken).

Scenarios:

- `instant` (fast path): an instant command: the router answers, no model call. Says "volume to fifty".
- `compound` (fast path): two intents in one sentence, still no model call. Says "turn on bluetooth and play music".
- `system` (system API): a system tool chosen by the model. Says "connect my sony buds".
- `click` (accessibility): press a button by its name in the element table. Says "click compose".
- `type` (accessibility): type into a field by its name and submit. Says "search for flights to goa".
- `answer` (answer): a spoken answer, no tool. Says "what is the capital of france".
- `pixels` (pixels): the same click done the screen-agent way: screenshot, vision, coordinates. Says "click compose".

### Incanta's own time

The model, speech to text and the speech engine answer at once, so these runs show the time Incanta itself adds on top of the simulated app: router, prompt, tool selection, registry, safety checks and the clock. Model calls and tokens still show the work a real model would get.

`incanta bench speed --runs 20 --ttft-ms 0 --tps 0 --stt-ms 0 --tts-ms 0 --vision-ms 0 --jitter 0`: 20 runs per scenario, seed 1; speech to text 0 ms, model 0 ms to first token at 0 tokens/s (instant), +0 ms when a screenshot is attached, speech engine 0 ms to first audio, jitter ±0%; the simulated app acknowledges input in 20 ms and changes its screen 150 ms later, a system call takes 40 ms and a screenshot 220 ms. 11th Gen Intel(R) Core(TM) i5-11400H @ 2.70GHz, Linux 7.3.9-1-cachyos, Python 3.12.13, 2026-12-21, commit 1006044. Raw: [`speed-own-overhead.json`](benchmarks/speed-own-overhead.json).

| scenario | channel | action p50 / p95 | first audio p50 / p95 | done p50 / p95 | model calls | tokens in | screenshots | success |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| instant | fast path | 40 / 42 | 41 / 43 | 41 / 43 | 0.0 | 0 | 0.0 | 20/20 |
| compound | fast path | 40 / 41 | 82 / 83 | 82 / 83 | 0.0 | 0 | 0.0 | 20/20 |
| system | system API | 42 / 45 | 43 / 46 | 43 / 46 | 2.0 | 2437 | 0.0 | 20/20 |
| click | accessibility | 22 / 23 | 173 / 174 | 173 / 174 | 2.0 | 2709 | 0.0 | 20/20 |
| type | accessibility | 22 / 23 | 173 / 175 | 173 / 175 | 2.0 | 2554 | 0.0 | 20/20 |
| answer | answer | - | 1 / 2 | 1 / 2 | 1.0 | 1148 | 0.0 | 20/20 |
| pixels | pixels | 243 / 244 | 394 / 395 | 394 / 395 | 3.0 | 6405 | 2.0 | 20/20 |

- The same click by element instead of by pixels: done p50 394 → 173 ms, 3 → 2 model calls, 6405 → 2709 tokens in.
- Two intents in one sentence with no model call: both done p50 82 ms after the end of speech.

### With a free hosted model's timing

The stand-in model waits 1200 ms before its first token and then writes 80 tokens a second, chosen to resemble a free model on OpenRouter; speech to text and the first audio use times typical of faster-whisper on a small GPU and Kokoro. Instant and compound commands never wait for the model.

`incanta bench speed --runs 20`: 20 runs per scenario, seed 1; speech to text 300 ms, model 1200 ms to first token at 80 tokens/s, +900 ms when a screenshot is attached, speech engine 150 ms to first audio, jitter ±15%; the simulated app acknowledges input in 20 ms and changes its screen 150 ms later, a system call takes 40 ms and a screenshot 220 ms. 11th Gen Intel(R) Core(TM) i5-11400H @ 2.70GHz, Linux 7.3.9-1-cachyos, Python 3.12.13, 2026-12-21, commit 1006044. Raw: [`speed-free-model.json`](benchmarks/speed-free-model.json).

| scenario | channel | action p50 / p95 | first audio p50 / p95 | done p50 / p95 | model calls | tokens in | screenshots | success |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| instant | fast path | 336 / 383 | 488 / 541 | 489 / 541 | 0.0 | 0 | 0.0 | 20/20 |
| compound | fast path | 314 / 383 | 509 / 588 | 509 / 588 | 0.0 | 0 | 0.0 | 20/20 |
| system | system API | 1677 / 1806 | 3098 / 3334 | 3098 / 3334 | 2.0 | 2436 | 0.0 | 20/20 |
| click | accessibility | 1598 / 1756 | 3113 / 3369 | 3113 / 3369 | 2.0 | 2710 | 0.0 | 20/20 |
| type | accessibility | 1828 / 1911 | 3350 / 3571 | 3350 / 3572 | 2.0 | 2555 | 0.0 | 20/20 |
| answer | answer | - | 1796 / 1894 | 1796 / 1894 | 1.0 | 1148 | 0.0 | 20/20 |
| pixels | pixels | 3962 / 4211 | 6403 / 6775 | 6403 / 6775 | 3.0 | 6405 | 2.0 | 20/20 |

- The same click by element instead of by pixels: done p50 6403 → 3113 ms, 3 → 2 model calls, 6405 → 2710 tokens in.
- Two intents in one sentence with no model call: both done p50 509 ms after the end of speech.

### With a fast hosted model's timing

The same requests with a stand-in model that starts in 350 ms and writes 300 tokens a second, chosen to resemble a fast inference provider such as Groq.

`incanta bench speed --runs 20 --ttft-ms 350 --tps 300`: 20 runs per scenario, seed 1; speech to text 300 ms, model 350 ms to first token at 300 tokens/s, +900 ms when a screenshot is attached, speech engine 150 ms to first audio, jitter ±15%; the simulated app acknowledges input in 20 ms and changes its screen 150 ms later, a system call takes 40 ms and a screenshot 220 ms. 11th Gen Intel(R) Core(TM) i5-11400H @ 2.70GHz, Linux 7.3.9-1-cachyos, Python 3.12.13, 2026-12-21, commit 1006044. Raw: [`speed-fast-model.json`](benchmarks/speed-fast-model.json).

| scenario | channel | action p50 / p95 | first audio p50 / p95 | done p50 / p95 | model calls | tokens in | screenshots | success |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| instant | fast path | 336 / 383 | 488 / 541 | 489 / 541 | 0.0 | 0 | 0.0 | 20/20 |
| compound | fast path | 314 / 382 | 508 / 588 | 508 / 588 | 0.0 | 0 | 0.0 | 20/20 |
| system | system API | 730 / 788 | 1260 / 1340 | 1260 / 1340 | 2.0 | 2436 | 0.0 | 20/20 |
| click | accessibility | 697 / 761 | 1349 / 1412 | 1349 / 1412 | 2.0 | 2710 | 0.0 | 20/20 |
| type | accessibility | 754 / 797 | 1434 / 1499 | 1434 / 1499 | 2.0 | 2555 | 0.0 | 20/20 |
| answer | answer | - | 837 / 896 | 837 / 896 | 1.0 | 1148 | 0.0 | 20/20 |
| pixels | pixels | 2173 / 2315 | 3717 / 3986 | 3717 / 3986 | 3.0 | 6405 | 2.0 | 20/20 |

- The same click by element instead of by pixels: done p50 3717 → 1349 ms, 3 → 2 model calls, 6405 → 2710 tokens in.
- Two intents in one sentence with no model call: both done p50 508 ms after the end of speech.
