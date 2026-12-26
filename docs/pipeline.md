# The pipeline and `slm-ocr parse`

The **pipeline** turns a **document** (a PDF, PNG or JPEG) into `result.v1` JSON and Markdown. It is a library, `slm_ocr.pipeline`, with a thin command on it, `slm-ocr parse`. It needs no GPU of its own: **recognition** is done by an **engine** it reaches over HTTP, and **layout detection** runs on the CPU. The terms in bold are defined in the [glossary](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/GLOSSARY.md), and the choices behind the pipeline (C16 to C30) in the [milestone 3 breakdown](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/plans/milestone-03-pipeline.md).

## The steps

1. **Check the document.** By its signature it is a PDF, PNG or JPEG. It is at most 10 MiB (a library caller may set another limit, `DocumentConfig.max_document_bytes`; the command, the worker and the API may not), it parses, it needs no user password, it has no more pages than the limit, and an image is within [the limits on its size](#the-limits-on-an-image).
2. **Page triage**, page by page. Today every page goes on to be recognised. The signals a later version will decide on go into the parse report.
3. **Rasterise** the page: a PDF page at the configured DPI, an image at its own pixels, either scaled down until its long side is within the cap. Rotation and orientation are applied.
4. **Layout detection** (**two-stage** only): PP-DocLayoutV3 finds and labels the **regions**, and boxes that repeat or nest are dropped.
5. **Cut out and prepare** each region, or in a **single-stage** pipeline take the whole page: resize it and encode it as the recogniser profile says.
6. **Recognise** each one through the engine, at most `concurrency` requests in flight, and normalise the answer by element type.
7. **Assemble** the **elements** in reading order, and the Markdown.

Pages go through as a stream: at most two page images are held at once, and no file is written. A parse contacts no host but the engine, and follows a redirect only to the engine's own scheme, host and port (see [an engine on Modal](#against-an-engine-on-modal)). No proxy is taken from the environment, and the engine's certificate is checked against `certifi`'s bundle only, so an engine behind a private certificate authority cannot be reached from the command.

## The limits on an image

Both are judged from the image's header, before a pixel is decoded, and an image over either is `unreadable_document`.

- **At most 89,478,485 pixels**, Pillow's own limit on a decompression bomb.
- **Rows no longer than Pillow can decode.** It counts the bits of a row in a C `int`, and refuses a width over 2,147,483,647 ÷ *bits a pixel* (rounded down) − 7, however much memory there is. Within the pixel limit only these PNGs can have such a row, and only when very wide and very flat:

  | PNG | Bits a pixel | Widest accepted |
  |---|---|---|
  | 8-bit RGB | 24 | 89,478,478 |
  | 8-bit RGBA | 32 | 67,108,856 |
  | 16-bit grey with alpha | 32 | 67,108,856 |
  | 16-bit RGB | 48 | 44,739,235 |
  | 16-bit RGBA | 64 | 33,554,424 |

  An animated PNG whose first frame is narrower than the image is judged on the frame.

One more is met only while the pixels are decoded: libjpeg refuses a JPEG with a side over 65,500 pixels, although its header can say up to 65,535. Such a JPEG is `unreadable_document` too, with the message "the image cannot be decoded". Contract 1.1.0 states both side limits.

A real shortage of memory while the pixels are decoded is not blamed on the document: the `MemoryError` propagates as a fault. The API's [checker](api.md#document-checks) and the worker's [parse process](worker.md#the-parse-process) are the exceptions: each runs under a cap on its memory, so for the checker a document that needs more is unreadable, and the worker gives up on its job as `memory_limit`.

## Running it

The layout model's weights, about 130 MB, are downloaded once, by a command of their own:

```sh
just fetch-models          # or: uv run slm-ocr models fetch
```

They go to `~/.cache/slm-ocr/models`, or `--models-dir` / `SLM_OCR_MODELS_DIR`, from a URL that names the revision by commit, and are used only if their SHA-256 is the one written in the code. `parse` downloads nothing: without the weights it fails and names the command.

Then, from the repository root, with the [simulator](simulator.md) running in another terminal (`just sim`):

```sh
uv run slm-ocr parse core/tests/documents/text-page.pdf \
  --engine-url http://127.0.0.1:18000 --model test/recogniser --profile glm-ocr \
  --max-tokens 1000000 \
  --output result.json --markdown result.md --report
```

Standard error holds only what the command has to say: the parse report, why a parse failed, or what is wrong with the command line. ONNX Runtime's native logger can write a warning there as it is imported, on some virtual machines, so the command discards what is written to standard error during that one import. A program that uses the library sees it.

The result goes to standard output unless `--output` names a file. It is UTF-8 JSON that validates against [`result.v1.schema.json`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/contracts/result.v1.schema.json). `--markdown` also writes the result's `markdown` to a file.

## Configuration

Flags and `SLM_OCR_*` variables, and nothing else. A flag wins over its variable, and a variable that is empty counts as not set. A wrong value of either is a usage error that names it. The [worker](worker.md#configuration) reads the same variables, with the same messages.

| Flag | Variable | Default | |
|---|---|---|---|
| `--engine-url` | `SLM_OCR_ENGINE_URL` | required | Where the engine is, `http` or `https`, without `/v1`. |
| `--model` | `SLM_OCR_MODEL` | required | The name the engine serves the **recogniser** under. |
| `--profile` | `SLM_OCR_PROFILE` | required | The recogniser profile: `glm-ocr` or `qwen3.5-4b`. |
| `--shape` | `SLM_OCR_SHAPE` | `two-stage` | `two-stage` or `single-stage`. |
| `--concurrency` | `SLM_OCR_CONCURRENCY` | 32 | The most recognition requests in flight. |
| `--dpi` | `SLM_OCR_DPI` | 200 | The resolution a PDF page is rendered at. |
| `--max-long-side` | `SLM_OCR_MAX_LONG_SIDE` | 3500 | The most pixels the longer side of a page image has, up to 100,000. |
| `--max-pages` | `SLM_OCR_MAX_PAGES` | 500 | A document with more pages is refused. |
| `--models-dir` | `SLM_OCR_MODELS_DIR` | `~/.cache/slm-ocr/models` | Where the layout model's weights are. |
| `--max-tokens` | `SLM_OCR_MAX_TOKENS` | the profile's | The token limit of a response. |
| `--engine-header` | `SLM_OCR_ENGINE_HEADERS` | none | `Name: value`, sent with every request. |
| `--wait-ready` | `SLM_OCR_WAIT_READY` | do not wait | Seconds to wait for the engine first. |
| `--read-timeout` | `SLM_OCR_READ_TIMEOUT` | 180 | Seconds to wait for the engine to send more. |
| `--overall-timeout` | `SLM_OCR_OVERALL_TIMEOUT` | 300 | Seconds one recognition request may take, its retries and redirects included. |
| `--report` | `SLM_OCR_REPORT` | off | `1`, `true`, `yes` or `on`, or `0`, `false`, `no` or `off`. |

`--output`, `--markdown` and the document itself have no variable.

- **Headers can be secrets**, such as the credentials of an authenticating proxy, so prefer the variable, which holds one header a line and keeps them off the command line. If any `--engine-header` is given, the variable is not read. A value is never quoted in an error, and the report masks every one. A header with nothing after its colon is a usage error, and a document that cannot be read is reported without its path, because a value left out of the quotes can be read as the document. An argument the command does not recognise can be a header that was mistyped or not quoted, so it is named by its flag alone, or not at all.
- **A single-stage pipeline** detects no layout and crops nothing, so it refuses `--models-dir`. `SLM_OCR_MODELS_DIR` can stay set: a single-stage parse does not read it.
- **`--wait-ready`** is for a **cold start**. It asks the engine's `GET /health` each second, through connection errors and server errors, until it answers with success. It gives up once the next question would be later than the given time, so it can return up to a second early, and at once on a 4xx other than 408 and 429, or on any redirect it does not follow: a 3xx other than a 303 with a `Location`, a 303 to another origin, the 21st of one question, or a `Location` that is not a URL.
- **Retries.** A request is sent again, up to four times in all, after a connection error or a 429, 502, 503 or 504. It goes over a new connection, and one that answered 503 is closed, so that behind one address with several engines a request can leave an engine that is being removed, if that engine answers 503 or breaks the connection, as the simulator does. A real vLLM does neither when it drains (read from its source, not run), and what it answers then is not yet sent again ([issue #212](https://github.com/daharalabs/slm-ocr-pipeline/issues/212)). After a 503, the last of the four is not sent until 30 s after the first 503, the longest the Kubernetes target's engine [drains](kubernetes.md), where `--overall-timeout` leaves that time and the engine named no wait in `Retry-After`. So against an engine that keeps answering 503, a request fails after about 30 s. Retries are not configurable from the command.
- **Timeouts** are numbers of seconds above 0. `--overall-timeout` bounds each recognition request, not the parse, and not `--wait-ready`, which has its own time. A connection has 10 s to open. A request that stays quiet for longer than `--read-timeout` fails and is not sent again.

The library's `PipelineConfig` has more than the command offers: the layout thresholds and thread count, the label table, the crop margin and the number of page images held. See [`config.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/core/src/slm_ocr/pipeline/config.py) and [`layout.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/core/src/slm_ocr/pipeline/layout.py).

## Against an engine on Modal

An **engine** served on Modal stands behind Modal's proxy, which answers 401 to a request without the headers `Modal-Key` and `Modal-Secret` of a proxy auth token, and it may have no container running until a request arrives (a **cold start**). `parse` needs three things for that. Give the headers in `SLM_OCR_ENGINE_HEADERS`, so that they stay off the command line:

```sh
export SLM_OCR_ENGINE_HEADERS="Modal-Key: $MODAL_PROXY_TOKEN_ID
Modal-Secret: $MODAL_PROXY_TOKEN_SECRET"

uv run slm-ocr parse document.pdf \
  --engine-url "$ENGINE_URL" --model zai-org/GLM-OCR --profile glm-ocr \
  --wait-ready 900 --overall-timeout 900
```

`ENGINE_URL` is the address Modal gives the engine, and the two token variables are your own names for the token's ID and secret. The 900 s are an example, not a measured figure.

- **`--wait-ready`** waits for the engine before the first document is sent to it, for as long as you allow the cold start to take.
- **`--overall-timeout`** matters for a call that outlasts 300 s, the default.
- **`--read-timeout`** is best left above 150 s, as the default of 180 s is, for the reason below.

Modal [ends a web request after 150 s](https://modal.com/docs/guide/webhook-timeouts) with a 303 redirect to the same URL, with a query that names the call still running (Modal's figures, not measured here). The client follows it with a `GET`, which waits for that call's answer and is redirected again every 150 s. It does not send the document again, which would start a second generation, and a retry after a redirect repeats the `GET`. It follows only to the scheme, host and port of `--engine-url`, so that no header and no document goes elsewhere, and at most 20 redirects for one request, about 50 minutes. So the default overall timeout of 300 s ends a call at about its second redirect. No other redirect is followed. With a read timeout under 150 s, a call that Modal would have redirected fails instead.

## Try it on a Mac

### Not a benchmark

On an Apple-silicon Mac, `parse` can run against a real recogniser on the same machine, to see the pipeline work from end to end with no GPU account and no spend. It is a smoke test. Nothing it shows says how accurate, fast or costly the pipeline is, and its output may differ from that of the engines the project measures (vLLM and SGLang on an L4) and is not compared with it.

The local engine is llama.cpp's `llama-server`: the official build of release b13681 for macOS on arm64, with the GGUF conversions of the two recognisers that `ggml-org` publishes. Licences and revisions are in [`NOTICE`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/NOTICE); the choices are C63 to C66 of the [milestone 4 breakdown](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/plans/milestone-04-inference-on-modal.md).

### The commands

```sh
just fetch-models             # the layout model, once
just mac-engine glm-ocr       # or: just mac-engine qwen3.5-4b
```

`just mac-engine` stays in the foreground until Ctrl-C, listening on `127.0.0.1:18080` only. On its first run it downloads the engine and the profile's weights into `~/.cache/slm-ocr/mac-engine/`. On each run it checks the size and SHA-256 of every file before using it and unpacks the engine afresh, and anything but macOS on arm64 is refused before a download. Stop one engine before starting another: both profiles use the same port and the same unpacked copy. Deleting that directory removes all of it.

The downloads need this much disk, and the unpacked engine a little more:

| | Download |
|---|---|
| The engine's archive | 18 MB |
| `glm-ocr` weights | 2.3 GB |
| `qwen3.5-4b` weights | 9.1 GB |

The `qwen3.5-4b` run needs a larger machine than some Apple-silicon Macs are.

Then, in another terminal, from the repository root:

```sh
uv run slm-ocr parse core/tests/documents/text-page.pdf \
  --engine-url http://127.0.0.1:18080 --model zai-org/GLM-OCR --profile glm-ocr \
  --concurrency 2 --wait-ready 900 --read-timeout 1800 --overall-timeout 1800 \
  --output result.json --markdown result.md
```

For the other recogniser give `--model Qwen/Qwen3.5-4B --profile qwen3.5-4b`, and for a single-stage pipeline add `--shape single-stage`.

Keep `--concurrency 2`: the engine takes two requests at once, and a third would wait in its queue while its timeouts run. An answer is not streamed, so the client hears nothing until the whole of it is ready; the timeouts above are generous for that reason, and can be raised further.

### What differs from the measured engines

The shipped [recogniser profiles](#recogniser-profiles) run unchanged, and the engine is set to match them: served under the recogniser's repository name, with a context that holds the largest page and the longest answer (never lowered to fit the memory there is), image sizes bounded as the profile bounds them, prompt caching off, no speculative decoding and, for Qwen 3.5, thinking off. What stays different:

- **The weights.** GLM-OCR's text model is cast from bfloat16 to float16 and its vision projector is quantised to 8 bits, the only projector that repository offers. Qwen 3.5 4B is converted at bfloat16. The measured engines run the original weights.
- **Where GLM-OCR's conversion comes from.** Its repository records no source revision. That it was converted from the weights of the pinned revision is inferred, because they have not changed since the first upload.
- **The image path.** llama.cpp decodes and preprocesses images its own way, and runs on Apple's Metal through its own kernels.
- **The chat templates.** Qwen 3.5's GGUF file embeds the template of the recogniser's pinned revision. GLM-OCR's does not: the one in its file has no tool calling and no thinking switch. For the request the pipeline sends, this engine's rendering of the two differs by one line break, at the end of the prompt: the pinned template ends it after `<|assistant|>`, the embedded one does not. The embedded one is used.
- **The engine's own settings.** It runs two slots, has its built-in chat app and its slots endpoint off, answers browser requests from the engine's own origin only, and downloads no model files (`--offline`).

## Recogniser profiles

A **recogniser profile** holds what depends on the recogniser: one prompt for each **recognition kind**, the sampling fields, the sizes it takes an image at, the image encoding, the table format asked for and the token limit. Nothing tuned for one recogniser is applied to another. The profiles ship as TOML in [`recogniser_profiles/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/core/src/slm_ocr/pipeline/recogniser_profiles/), each saying which model card it was written from.

| Profile | Image sides a multiple of | Pixels | Sampling | Token limit |
|---|---|---|---|---|
| `glm-ocr` | 28 | 12,544 to 4,816,896 | greedy | 8,192 |
| `qwen3.5-4b` | 32 | 65,536 to 16,777,216 | greedy, thinking off | 8,192 |

Neither is tuned: that waits for real recognisers (milestones 4 and 5).

## Outcomes and exit codes

| Exit code | Outcome | What is written |
|---|---|---|
| 0 | `succeeded`: no element failed. A document with no region is one, with no elements. | The result. |
| 3 | `partial`: at least one element failed and at least one that was sent was read. | The result, in which a failed element has `status` `failed`, a message and no text. |
| 1 | `failed`: the document was refused, or every element sent to the recogniser failed. | The code and a message on standard error, and no result. |
| 1 | The parse could not be made: the file could not be read or written, the weights are missing, or the engine was not ready in time. | A message on standard error, and no result. |
| 2 | A wrong command line or variable. | The usage and what is wrong, on standard error. |

The codes of a `failed` parse are the contract's: `document_too_large`, `unsupported_document_type`, `unreadable_document`, `too_many_pages` and `processing_failed`.

An element fails when its request to the engine fails or its answer is cut off by the token limit, and only then. Any other fault ends the command with a traceback and is never reported as a failed region. A response that was cut off is not kept as text.

A region whose label mapping has `kind = None` is not sent to the recogniser and becomes a `succeeded` element with empty `text` (with the format `html` for a table and `latex` for a formula). That claims there was nothing to read, whatever the region holds, because `result.v1` has no way to say "not read". No label of the default table uses it.

## The parse report

`--report` writes one line of JSON to standard error, for a failed parse too, ahead of its error. It holds the package version, the profile, the layout model's revision (`null` if the layout model did not run), the configuration with secrets removed, the seconds spent in each stage, the counts of pages, regions, requests and retries, each failed region and why, and each page's triage signals. It holds no text of the document. The stages run side by side, so their sum can be more than the total. No report is written when no parse was made, as when the file cannot be read, the weights are missing or the engine was not ready in time.

## What the Markdown is safe against

Recognised text is untrusted: it is whatever was on the page. In the document's `markdown` it cannot add raw HTML or a link to it. `<` and the brackets of link syntax are escaped (inside math a space is added instead, which LaTeX ignores; [which text is math](#which-text-is-math) is below), and a code block's fence is longer than any run of backticks in it. The only raw HTML is a table made of nothing but table tags, and the comment `<!-- element <id> failed -->` that stands for a failed element. Page headers, footers, page numbers, side text and footnotes are left out, except the note under a table or figure. They are still elements of the result.

It is **not** safe against:

- an element's own `text`, which is what was recognised and is for you to escape before rendering it;
- a bare URL that your renderer turns into a link by itself;
- the commands with which a math renderer makes links.

The module's [docstring](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/core/src/slm_ocr/pipeline/markdown.py) lists what is shown as text rather than as recognised.

### Which text is math

A formula element is a `$$` block. In other text a math span is kept as math: `\(…\)`, `\[…\]`, `$$…$$`, and two kinds of single-dollar span.

| Written | Read as | The rule |
|---|---|---|
| `$a < b$` | math | No space just inside either dollar, and no digit after the closing one, as in pandoc's [`tex_math_dollars`](https://pandoc.org/MANUAL.html#extension-tex_math_dollars). |
| `$ a < b $` | math | A space or tab just inside both dollars, on one line. Neither dollar is half of a `$$`, and the closing one is before no digit and does not open a span of the first kind. |
| `$5 and $10` | text | The second dollar has a space before it and none after it. |
| `$ 5 and $ 10` | text | A spaced span does not run from one amount, a dollar, a space and a digit, to another. |
| `$ a < b$` | text | A space on one side only. |

Dollars pair in the order they are read, so a stray `$` before a spaced span can take its opening dollar, and the span is then escaped as text. Renderers differ on the spaced kind: pandoc and [markdown-it-texmath](https://github.com/goessner/markdown-it-texmath) do not read it as math, [mdit-py-plugins' dollarmath](https://mdit-py-plugins.readthedocs.io/en/latest/) does by default, and the math tests of olmOCR-bench take whatever is between two dollars. Reading a span as math changes only how its `<` and link brackets are made safe, never whether they are.

The same spans are math when an element's text is normalised: no rule that removes a recogniser's markup alters one. A `**…**` pair in prose between two dollars that read as a span is therefore kept.

## ONNX Runtime's telemetry

ONNX Runtime's official builds send telemetry to Microsoft by default, and only `ORT_DISABLE_TELEMETRY=1`, set before ONNX Runtime starts, stops it. The layout adapter sets it before it imports ONNX Runtime, which covers the command. A process that imported ONNX Runtime first can only be warned. So every image of a **target** sets `ORT_DISABLE_TELEMETRY=1` in its environment, as the API's and the worker's do; the Modal target's (milestone 6) is not built yet. A program that uses the library beside other users of ONNX Runtime should set it too. See [ADR 0007](adr/0007-layout-detection-on-onnx-runtime.md).

In the repository, the layout adapter is the only module that imports ONNX Runtime, and the test session sets the variable; [a test](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/core/tests/test_onnx_runtime_imports.py) fails on an import elsewhere in the project's Python files, code kept in a string included, and imports what each command that runs the pipeline imports, in a fresh process. The scan cannot see a module run with `-m`, a command in a shell string, or what the `justfile` and the workflows run, which are not Python files. No test sees a one-off command: before one such as `python -c "import onnxruntime"`, set the variable. To read the installed version, `importlib.metadata.version("onnxruntime")` imports nothing.

## What the simulator can and cannot show

The [simulator](simulator.md) answers with what it was sent: each element's text is the data URL of its region's image and the prompt, not the words on the page.

**It shows** that a document goes through every step to a schema-valid result, that each region's image reaches the engine and the answer reaches its own element, and that failures, limits and retries are handled. The end-to-end tests are [`test_parse_simulator.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/core/tests/test_parse_simulator.py).

**It cannot show** recognition quality, speed or cost, or that an engine could read what it was sent: it does not decode images. Its echo is as long as the image sent, so at a profile's token limit the echo of a large image, such as a whole page in a single-stage pipeline, is cut off and its element fails. Pass a high `--max-tokens`, as the example above does. That says nothing about how often a real recogniser is cut off.
