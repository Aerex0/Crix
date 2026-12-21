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

`incanta bench speed --runs 20 --ttft-ms 0 --tps 0 --stt-ms 0 --tts-ms 0 --vision-ms 0 --jitter 0`: 20 runs per scenario, seed 1; speech to text 0 ms, model 0 ms to first token at 0 tokens/s (instant), +0 ms when a screenshot is attached, speech engine 0 ms to first audio, jitter ±0%; the simulated app acknowledges input in 20 ms and changes its screen 150 ms later, a system call takes 40 ms and a screenshot 220 ms. 11th Gen Intel(R) Core(TM) i5-11400H @ 2.70GHz, Linux 7.3.9-1-cachyos, Python 3.12.13, 2026-12-20, commit 0eea31a. Raw: [`speed-own-overhead.json`](benchmarks/speed-own-overhead.json).

| scenario | channel | action p50 / p95 | first audio p50 / p95 | done p50 / p95 | model calls | tokens in | screenshots | success |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| instant | fast path | 40 / 43 | 40 / 43 | 40 / 43 | 0.0 | 0 | 0.0 | 20/20 |
| compound | fast path | 40 / 40 | 81 / 81 | 81 / 81 | 0.0 | 0 | 0.0 | 20/20 |
| system | system API | 41 / 42 | 41 / 42 | 41 / 42 | 2.0 | 2189 | 0.0 | 20/20 |
| click | accessibility | 21 / 22 | 171 / 172 | 171 / 172 | 2.0 | 2439 | 0.0 | 20/20 |
| type | accessibility | 21 / 21 | 171 / 172 | 171 / 172 | 2.0 | 2284 | 0.0 | 20/20 |
| answer | answer | - | 0 / 0 | 0 / 0 | 1.0 | 1013 | 0.0 | 20/20 |
| pixels | pixels | 241 / 242 | 392 / 392 | 392 / 392 | 3.0 | 5998 | 2.0 | 20/20 |

- The same click by element instead of by pixels: done p50 392 → 171 ms, 3 → 2 model calls, 5998 → 2439 tokens in.
- Two intents in one sentence with no model call: both done p50 81 ms after the end of speech.

### With a free hosted model's timing

The stand-in model waits 1200 ms before its first token and then writes 80 tokens a second, chosen to resemble a free model on OpenRouter; speech to text and the first audio use times typical of faster-whisper on a small GPU and Kokoro. Instant and compound commands never wait for the model.

`incanta bench speed --runs 20`: 20 runs per scenario, seed 1; speech to text 300 ms, model 1200 ms to first token at 80 tokens/s, +900 ms when a screenshot is attached, speech engine 150 ms to first audio, jitter ±15%; the simulated app acknowledges input in 20 ms and changes its screen 150 ms later, a system call takes 40 ms and a screenshot 220 ms. 11th Gen Intel(R) Core(TM) i5-11400H @ 2.70GHz, Linux 7.3.9-1-cachyos, Python 3.12.13, 2026-12-20, commit 0eea31a. Raw: [`speed-free-model.json`](benchmarks/speed-free-model.json).

| scenario | channel | action p50 / p95 | first audio p50 / p95 | done p50 / p95 | model calls | tokens in | screenshots | success |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| instant | fast path | 335 / 382 | 488 / 540 | 488 / 540 | 0.0 | 0 | 0.0 | 20/20 |
| compound | fast path | 314 / 382 | 507 / 586 | 507 / 586 | 0.0 | 0 | 0.0 | 20/20 |
| system | system API | 1665 / 1803 | 3095 / 3331 | 3095 / 3331 | 2.0 | 2189 | 0.0 | 20/20 |
| click | accessibility | 1596 / 1754 | 3109 / 3366 | 3109 / 3366 | 2.0 | 2439 | 0.0 | 20/20 |
| type | accessibility | 1826 / 1907 | 3346 / 3568 | 3346 / 3568 | 2.0 | 2284 | 0.0 | 20/20 |
| answer | answer | - | 1792 / 1892 | 1792 / 1892 | 1.0 | 1013 | 0.0 | 20/20 |
| pixels | pixels | 3960 / 4210 | 6399 / 6771 | 6399 / 6771 | 3.0 | 5998 | 2.0 | 20/20 |

- The same click by element instead of by pixels: done p50 6399 → 3109 ms, 3 → 2 model calls, 5998 → 2439 tokens in.
- Two intents in one sentence with no model call: both done p50 507 ms after the end of speech.

### With a fast hosted model's timing

The same requests with a stand-in model that starts in 350 ms and writes 300 tokens a second, chosen to resemble a fast inference provider such as Groq.

`incanta bench speed --runs 20 --ttft-ms 350 --tps 300`: 20 runs per scenario, seed 1; speech to text 300 ms, model 350 ms to first token at 300 tokens/s, +900 ms when a screenshot is attached, speech engine 150 ms to first audio, jitter ±15%; the simulated app acknowledges input in 20 ms and changes its screen 150 ms later, a system call takes 40 ms and a screenshot 220 ms. 11th Gen Intel(R) Core(TM) i5-11400H @ 2.70GHz, Linux 7.3.9-1-cachyos, Python 3.12.13, 2026-12-20, commit 0eea31a. Raw: [`speed-fast-model.json`](benchmarks/speed-fast-model.json).

| scenario | channel | action p50 / p95 | first audio p50 / p95 | done p50 / p95 | model calls | tokens in | screenshots | success |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| instant | fast path | 335 / 382 | 488 / 540 | 488 / 540 | 0.0 | 0 | 0.0 | 20/20 |
| compound | fast path | 314 / 382 | 507 / 586 | 507 / 586 | 0.0 | 0 | 0.0 | 20/20 |
| system | system API | 728 / 786 | 1257 / 1336 | 1257 / 1336 | 2.0 | 2189 | 0.0 | 20/20 |
| click | accessibility | 694 / 760 | 1346 / 1409 | 1346 / 1409 | 2.0 | 2439 | 0.0 | 20/20 |
| type | accessibility | 752 / 795 | 1432 / 1495 | 1432 / 1495 | 2.0 | 2284 | 0.0 | 20/20 |
| answer | answer | - | 832 / 894 | 832 / 894 | 1.0 | 1013 | 0.0 | 20/20 |
| pixels | pixels | 2170 / 2312 | 3711 / 3981 | 3711 / 3981 | 3.0 | 5998 | 2.0 | 20/20 |

- The same click by element instead of by pixels: done p50 3711 → 1346 ms, 3 → 2 model calls, 5998 → 2439 tokens in.
- Two intents in one sentence with no model call: both done p50 507 ms after the end of speech.
