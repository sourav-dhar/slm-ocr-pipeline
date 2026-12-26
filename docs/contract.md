# Running the contract suite

The **contract suite** holds a running **target** to the [contract](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/contracts/README.md) over HTTP alone: it takes a base URL and, if the target's perimeter asks for them, headers. It runs from a checkout of this repository, with [`uv` and `just`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/CONTRIBUTING.md#running-the-checks-locally) installed, because it reads the files in [`contracts/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/contracts/).

```console
$ just contract <base-url> [options]
```

The base URL is where the target serves `/v1/jobs`, without that path. It may hold a path prefix, such as `https://example.test/ocr`.

To try it against the **in-memory implementation**, run `just serve-memory` in one terminal and `just contract http://127.0.0.1:18010` in another. To run it against the Rust API, see [The API and the worker](#the-api-and-the-worker).

## Headers

The contract has no authentication, which is the job of each target's perimeter. Give each header the perimeter asks for as `--header NAME:VALUE`, repeated as needed; it is sent with every request. `just` joins the arguments into one shell line, so a value with a space needs its own quotes inside the argument:

```console
$ just contract https://example.test "--header 'Authorization: Bearer <token>'" --header Key:<key>
```

A header that holds a token is better given in the variable `SLM_OCR_CONTRACT_HEADERS`, so that the token is on no command line and in no shell history. It is written as `SLM_OCR_ENGINE_HEADERS` is, one `Name: value` a line, blank lines left out, and is read by `just contract`, [`just schemathesis`](#schemathesis) and `just modal-target-cold-start` ([cold starts](modal.md#recording-a-cold-start)). For the suite and Schemathesis, a `--header` of the same name, in whatever case, wins over the variable's.

Set it in the shell that the commands run from, for example from a file of your own outside the checkout, and delete or keep that file as you keep a password:

```console
$ export SLM_OCR_CONTRACT_HEADERS="$(cat ~/proxy-headers)"
$ just contract https://example.test
```

The suite prints no header's value: where headers are given, it shows short tracebacks, without the arguments of the calls, and `<hidden>` where a message would quote a value of four characters or more, or the part of one that a shortened message keeps. Schemathesis hides the values in the requests it prints, but prints a response as the target sent it, so a response that repeats a value is printed with it: check such output before you share it. `just modal-target-cold-start` takes headers from the variable only, and prints none. The base URL is not hidden: leave it out of anything you publish where it says whose target it is.

## Options

| Option | Default | What it does |
| --- | --- | --- |
| `--header NAME:VALUE` | none | A header to send with every request. Repeatable. |
| `--document PATH` | [`two-page-text.pdf`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/contracts/examples/documents/two-page-text.pdf) | The document whose job is watched. A relative path starts at the root of the checkout, and one with a space needs its own quotes, as a header does. |
| `--expect-outcome {succeeded,partial,failed}` | `succeeded` | How the target ends the watched job. It selects the test of that outcome; the tests of the other two are deselected. |
| `--poll-interval SECONDS` | `1` | How long to wait between two reads of the watched job. |
| `--poll-timeout SECONDS` | `300` | How long the watched job may take to finish. Past it, the tests of that job fail. |
| `--page-limit N` | none | The most pages the target accepts in a PDF, which the contract leaves to each target. With it, the suite checks that a PDF of N pages is accepted and that one of N + 1 pages is 422 `too_many_pages`. Without it, those two tests are skipped. A limit above about 82,000 pages makes the suite's PDF exceed 10 MiB, so the page tests would fail on 413 `document_too_large`. |
| `--require-unfinished` | off | Fail, rather than skip, if the watched job is finished before it can be asked for its result. |

## What it does to a target

The suite submits documents, so a target works on every one that it accepts: twenty-one jobs in a run at present, two of them for a document of 10 MiB and one for an image of 89,478,485 pixels, the most the contract allows. `--page-limit N` adds a twenty-second, for a PDF of N blank pages. On a target that is paid by use, a run costs what those jobs cost. The image and the PDFs for the limits are made as the suite runs, so no file in the repository is that large.

The tests of reading a job watch one job. The suite asks for its result and reads its status until it has finished, then a few times more.

The document of that job is [`contracts/examples/documents/two-page-text.pdf`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/contracts/examples/documents/two-page-text.pdf): two pages, each with several separate blocks of text, all of it pictures with no text layer. A target therefore has to recognise it, and has more than one piece of recognition to do, one for each page or one for each block it finds, so that it can fail some of them or all of them. `--document` watches another document instead. For the `partial` and `failed` outcomes it needs the same two properties: a page with a text layer may be read without any recognition, and a single small piece of work cannot partly fail.

## What each run needs from a target

A run checks one outcome. The target is set up beforehand so that the watched job ends that way:

| `--expect-outcome` | The target has to | What is checked of the job |
| --- | --- | --- |
| `succeeded` | work normally | it ends `succeeded`, with a result in which no element failed |
| `partial` | fail part of the work, such as some of the recognition requests of its **engine** | it ends `partial`, with a result in which at least one element failed |
| `failed` | fail all of the work, such as when its engine answers only errors | it ends `failed`, its status read carries the error `processing_failed`, and its result is 409 `job_failed` |

In every run the job also moves only through the allowed transitions, stays as it is once finished, and has no result while unfinished; its result validates against the result schema and passes the semantic check; a status read carries no result; and an unknown job is 404 `job_not_found`.

The suite retries nothing. A single 503, on a read of the watched job as on any other request, fails the run, although the contract says such a request can be repeated. For a target behind a perimeter that answers so now and then, run the suite again, or put something that retries in front of it.

Two things depend on time:

- The job has to finish within `--poll-timeout`. Raise it for a target that starts cold.
- That an unfinished job answers 409 `job_not_finished` can be seen only if the job is still unfinished when it is first asked for. A target fast enough to finish before that skips this test, with the reason. `--require-unfinished` turns the skip into a failure, for a target that is set up to take long enough, as the in-memory implementation is in CI.

## The in-memory implementation

No document is worked on: every job ends with the outcome given at startup, after the delays given there, and a result is one of the [example results](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/contracts/examples/valid/). A document is still checked: an image over the pixel limit is refused from its header, before it is decoded, and a PDF with more pages than the page limit is refused.

Its multipart parser, `python-multipart`, refuses a part with more than 8 headers, or with a header line of more than 4,224 bytes, and the request is 400 `missing_document`, as the contract permits.

It also differs from the API in two corners that no ordinary client reaches. It undoes only `\"` and `\\` in a quoted parameter, where the API decodes every quoted pair as HTTP requires (RFC 9110, section 5.6.4), so `name="docu\ment"` names the document to the API only. And it refuses the whole request, as 400 `missing_document`, when another part has no `name` (or no `Content-Disposition`), which RFC 7578 requires; the API ignores such a part. Neither is a case of the suite.

| Option of `just serve-memory` | Default |
| --- | --- |
| `--outcome {succeeded,partial,failed}` | `succeeded` |
| `--delay-before-running SECONDS`, how long a job is `queued` | `0` |
| `--delay-before-end SECONDS`, how long it is then `running` | `0` |
| `--page-limit PAGES`, the most pages a PDF may have | `500` |
| `--host`, `--port` | `127.0.0.1`, `18010` |

## The API and the worker

The [API](api.md) accepts documents and answers reads, and the [worker](worker.md) takes its jobs and parses them. To run the suite against the two, with the [simulator](simulator.md) as the worker's engine, run `just fetch-models` once for the layout model's weights, and then, with Docker, each of these in a terminal of its own:

```console
$ just valkey
$ just sim
$ just serve-api
$ SLM_OCR_MAX_PAGES=10 just worker
$ just contract http://127.0.0.1:8080 --require-unfinished --page-limit 500 --poll-interval 0.2
```

`SLM_OCR_MAX_PAGES` keeps the worker from spending minutes of layout detection on the PDF of 500 blank pages that `--page-limit 500` submits: the API accepts it, as the suite requires, and the worker ends its job `failed` at once. A parse process takes about a second to start, which keeps the watched job unfinished long enough for a poll of 0.2 s to see it so.

For the `partial` and `failed` outcomes, stop the worker, start it again with the variable below, and give the suite the same value as `--expect-outcome`:

| Outcome | The worker is started with | Why the job ends so |
| --- | --- | --- |
| `partial` | `SLM_OCR_MAX_TOKENS=2500` | The simulator echoes each crop, so an answer is as long as its crop, and this limit cuts off the longest ones of `two-page-text.pdf` and not the others, which a test [pins](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/services/worker/tests/test_contract_api_job.py) |
| `failed` | `SLM_OCR_ENGINE_HEADERS='X-Return-Error: 500'` | Every recognition request is answered 500, which the pipeline does not retry |

The suite returns while the worker is still working through the jobs it submitted, so let the worker's log go quiet before stopping it; a job left waiting is taken by the next worker, with its settings, and the next suite run's watched job queues behind it.

A [Schemathesis](#schemathesis) run submits about 85 documents, more than the 32 unfinished jobs that `just serve-api` allows, so it needs a limit above them, and a server with memory to [hold their results](job-store.md#unfinished-jobs-are-limited): start the two as `SLM_OCR_VALKEY_MAXMEMORY=2gb just valkey` and `API_MAX_UNFINISHED=100 just serve-api`, or give Schemathesis `--max-examples 10`. A run passes even with no worker, so check what the worker's log says of its jobs.

CI's `contract-api` job runs the suite and Schemathesis this way, with a release build of the API, and an API and a worker for each outcome, each pair on a logical database of its own, all on one simulator, whose first token it delays by 500 ms while the suite runs. After each Schemathesis run it submits `two-page-text.pdf` to the same pair, and requires that the job ends with the pair's outcome, and then that the job stream is empty and nothing is pending.

## The API and the stand-in worker

The **stand-in worker** runs the API's jobs through their life without the layout model's weights or an engine: it does the part of a worker's work in the [job store](job-store.md) that a job's life needs, with the same two Lua scripts, and parses nothing. It takes a job, marks it `running`, ends it with the outcome it was started with, writes one of the [example results](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/contracts/examples/valid/), deletes the document, and drops the stream entry. It takes back no job from a worker that died, retries nothing and dead-letters nothing. It is for tests and local work only.

With Docker, and in a terminal each:

```console
$ just valkey
$ just serve-api
$ just standin-worker --delay-before-running 1 --delay-before-end 1
$ just contract http://127.0.0.1:8080 --require-unfinished --page-limit 500 --poll-interval 0.2
```

`just serve-api` [refuses a submission](job-store.md#unfinished-jobs-are-limited) once 32 jobs are unfinished, so keep the stand-in worker running: without it the suite, with its twenty or so jobs, fits an empty job store only once, and a Schemathesis run, with about 85, does not fit at all. With the delays, let the worker empty the stream before the next run, and run Schemathesis against a stand-in worker started without them: with one second before running and one before the end, the worker ends about one job every two seconds, and a single Schemathesis run then reaches the limit and fails on the refusals.

For the `partial` and `failed` outcomes, start the stand-in worker with `--outcome` and give the suite the same value as `--expect-outcome`. Run one stand-in worker at a time: two on one job store share its jobs, and each ends those it takes in its own way.

| Option of `just standin-worker` | Default |
| --- | --- |
| `--redis-url URL`, the job store's server | `redis://127.0.0.1:16379` |
| `--outcome {succeeded,partial,failed}` | `succeeded` |
| `--delay-before-running SECONDS`, how long a job it has taken stays `queued` | `0` |
| `--delay-before-end SECONDS`, how long it is then `running` | `0` |
| `--key-prefix PREFIX`, as the API's `API_KEY_PREFIX` | `slm-ocr` |
| `--job-ttl SECONDS`, how long a finished job is kept, as the API's `API_JOB_TTL` | `86400` |

It works one job at a time, so with delays a job also waits behind those submitted before it. A job that it is working when it is stopped stays as it is until it expires, as nothing takes it back yet, and its stream entry, which stays after that, keeps counting towards the API's limit.

## Through the gateway

On the [kind cluster](kubernetes.md), the suite runs against the Kubernetes target through [its gateway](kubernetes.md#the-gateway), over TLS and with an [API key](kubernetes.md#api-keys). Forward a port to the proxies in one terminal:

```console
$ kubectl port-forward --namespace envoy-gateway-system "$(kubectl get service --namespace envoy-gateway-system --selector=gateway.envoyproxy.io/owning-gateway-name=slm-ocr --output name)" 8443:443
```

and run the suite in another, trusting the authority of `just kind-secrets` through `SSL_CERT_FILE` and sending the `contract` client's key in `SLM_OCR_CONTRACT_HEADERS`, so that it is on no command line:

```console
$ SLM_OCR_CONTRACT_HEADERS="Authorization: Bearer $(cat deploy/kubernetes/overlays/kind/secrets/contract.api-key)" SSL_CERT_FILE="$PWD/deploy/kubernetes/overlays/kind/secrets/gateway-ca.crt" just contract https://localhost:8443 --page-limit 500
```

The kind overlay's workers accept at most 10 pages, so the suite's PDF of 500 blank pages ends at once. The gateway answers 401 to a call with no valid key, before the API sees it, which is outside the contract. CI's `kubernetes-gateway` job runs the suite this way.

## The Modal target's application, locally

The Modal **target** serves the contract from a Starlette application in [`targets/modal/`](https://github.com/daharalabs/slm-ocr-pipeline/tree/main/targets/modal/src/slm_ocr_modal/target/), built in [milestone 6](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/plans/milestone-06-modal-target.md). It runs here without Modal: `just serve-modal-local` keeps its jobs in this process's memory, and delivers each to a **local delivery**, which runs the body of the target's `parse` function in this process, two jobs at a time. A job is parsed as on Modal, in the worker's [parse process](worker.md) and under its bounds, with the [simulator](simulator.md) as the engine. A document is first checked, by the [checker](api.md#document-checks) that the API runs, in a process of its own and with the same caps, at most two at once; like the API, the application [first checks a PDF built into it](api.md#the-check-at-startup) and does not start if that is not accepted.

Run `just fetch-models` once for the layout model's weights, and then, with Docker, each of these in a terminal of its own:

```console
$ just sim
$ SLM_OCR_TARGET_PAGE_LIMIT=10 just serve-modal-local
$ just contract http://127.0.0.1:18040 --require-unfinished --page-limit 10 --poll-interval 0.2
```

The target has one page limit: the application refuses a PDF with more pages, and the parse gets the same as `SLM_OCR_MAX_PAGES`. A low one keeps the suite's PDF of as many blank pages as the limit from taking minutes of layout detection. A parse process takes about a second to start, which keeps the watched job unfinished long enough for a poll of 0.2 s to see it so.

For the `partial` and `failed` outcomes, stop the server, start it again with the variable below, and give the suite the same value as `--expect-outcome`:

| Outcome | The server is started with | Why the job ends so |
| --- | --- | --- |
| `partial` | `SLM_OCR_MAX_TOKENS=2500` | As for [the worker](#the-api-and-the-worker): the limit cuts off some of the answers for `two-page-text.pdf` and not the others |
| `failed` | `SLM_OCR_TARGET_EXTRA_ENGINE_HEADERS='X-Return-Error: 500'` | Every recognition request is answered 500, which the pipeline does not retry |

The jobs are lost with the server. Stopping it, with Ctrl-C, SIGTERM or SIGHUP, ends the parse processes still running.

| Option of `just serve-modal-local` | Default |
| --- | --- |
| `--host`, `--port` | `127.0.0.1`, `18040` |

The engine is the simulator of `just sim`. `SLM_OCR_ENGINE_URL` has to name this machine, as `127.0.0.1`, `::1` or `localhost`, and the server does not start with any other, so a shell that still names a real engine sends it no document or header. The pipeline's [settings](pipeline.md#configuration) are read from the environment; these three have other defaults here:

| Variable | Default here |
| --- | --- |
| `SLM_OCR_ENGINE_URL` | `http://127.0.0.1:18000` |
| `SLM_OCR_MODEL` | `test/recogniser` |
| `SLM_OCR_PROFILE` | `glm-ocr` |

The target's own settings are read from the environment, here as on Modal, and one that is empty counts as not set:

| Variable | Default | What it sets |
| --- | --- | --- |
| `SLM_OCR_TARGET_PAGE_LIMIT` | 500 | The most pages a PDF may have |
| `SLM_OCR_TARGET_MAX_UNFINISHED` | 100 | The jobs waiting or running at which a new document is refused with 503 |
| `SLM_OCR_TARGET_STOP_AT` | none | An RFC 3339 time with its zone, after which every submission is refused with 503, and every job not finished ends `failed` |
| `SLM_OCR_TARGET_EXTRA_ENGINE_HEADERS` | none | Headers added to the engine's, for tests only: refused unless the engine is the simulator |

CI's `contract-modal-local` job runs the suite for each outcome against it, with a page limit of 10, and then [Schemathesis](#schemathesis) against a server started afresh.

### Where the Modal target differs from the API

The contract permits what each of the two does, so the suite passes against both. These hold on Modal as here, as the application and the body of `parse` are the same.

| | [The API](api.md#submitting-a-document) | The Modal target |
| --- | --- | --- |
| Headers of one part | at most 32 | at most 8; with more, 400 `missing_document` |
| Length of one part header, a long file name's among them | no limit of its own | at most 4,224 bytes; over it, 400 `missing_document` |
| Another part with no `name`, or no `Content-Disposition` | ignored | 400 `missing_document` |
| Time for a body to arrive | `API_BODY_TIMEOUT`, and `API_BODY_IDLE_TIMEOUT` without any of it | no limit |
| Submissions in progress at once | `API_MAX_SUBMISSIONS`, with 503 for one that waits too long | no turns |
| A client that leaves while its document is checked | the checker is killed and nothing is written | the job is still written and spawned |
| What the checker writes to standard error | goes to the API's | logged as its size, and the frames and exception class of its first traceback, with none of its text |
| An engine that is not ready | the worker hands the job back and waits for the engine | the job ends `failed` after 20 minutes of waiting in one call, and at most two attempts that the engine may have spoilt are run again uncounted |
| PDF page limit | `API_PAGE_LIMIT`, and the worker's `SLM_OCR_MAX_PAGES` | one, `SLM_OCR_TARGET_PAGE_LIMIT` |

The two header limits are python-multipart 0.0.37's defaults, which Starlette does not let its caller change.

## Schemathesis

[Schemathesis](https://schemathesis.readthedocs.io/) generates requests from [`openapi.yaml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/contracts/openapi.yaml), valid and not, and checks that none gets a 5xx or an answer the document does not describe. CI runs it against the in-memory implementation, against the [API with the worker](#the-api-and-the-worker) and against the [Modal target's application](#the-modal-targets-application-locally), once for each outcome, with no delays added.

```console
$ just schemathesis <base-url>
```

`--header` is given as for `just contract`, with the same inner quotes for a value with a space:

```console
$ just schemathesis https://example.test "--header 'Authorization: Bearer <token>'" --header Key:<key>
```

The headers of `SLM_OCR_CONTRACT_HEADERS` are sent as those of `--header` are, which win over them.

The recipe does not print the command it runs, but Schemathesis prints each failing request as a `curl` command. Of its own, it hides a header's value only if it takes the name for a secret one. The [hooks](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/contract-suite/schemathesis_hooks.py) add the name of every header given, in the variable or with `--header`, to those it hides.

**Cost.** One run creates about 85 jobs on the target, against the suite's twenty-one or twenty-two, so on a target that is paid by use it is the larger bill. `--max-examples N`, the number of cases for each operation, bounds it: `just schemathesis <base-url> --max-examples 10` created 12 jobs, and still read jobs and results, with fewer cases tried. (Counted as accepted submissions against the in-memory implementation, with Schemathesis 4.36.5.) On a paid target, run the suite, and Schemathesis where its cost can be borne.

It learns which job to read after a submission from the links that `openapi.yaml` declares on the 202 response, from `job_id` in the body to the two reads. Without them it would go by `Location`, which it follows only as a path from the root, so no accepted job of a target that answers with a relative reference, as the API does, would be read.

Its settings are in [`contract-suite/schemathesis.toml`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/contract-suite/schemathesis.toml). No check that is on by default is switched off, and no status is excused from the checks of the answers. What is changed:

- **Submissions carry documents.** The schema of the `document` part has no type, so Schemathesis would send a plain field, which is always refused, and it cannot make a PDF, PNG or JPEG: no job would be created, and no job read. [`contract-suite/schemathesis_hooks.py`](https://github.com/daharalabs/slm-ocr-pipeline/blob/main/contract-suite/schemathesis_hooks.py) marks the part as a file in the copy of the document that Schemathesis loads, and fills it with fixture documents, some accepted and some refused, or with random bytes. `openapi.yaml` itself is unchanged.
- **Field names that a header can hold.** Schemathesis makes up extra fields with any name, and a name goes into its part's header, where HTTP allows no control character but the tab. The contract lets a target answer 400 `missing_document` to a part header that HTTP does not allow, as the API does to one holding such a character, and that would fail the check on valid submissions below, so the hook puts `_` for each before a request is sent.
- **No undocumented methods.** Schemathesis would also send each path the methods it does not document and expect 405. The contract says such a request is outside it, and so is its answer, so none is generated. Every request is for a documented operation.
- **A valid submission may be refused.** The schema cannot say that `document` has to be a file part, of at most 10 MiB, holding a PDF, PNG or JPEG that opens. For that operation alone, the check that valid requests are accepted (`positive_data_acceptance`) expects a 2xx, 415 or 422. A 400 or a 413 fails the run: the document is always sent as a small file.
- **A run that gets no job fails.** If most generated submissions are refused, there is little or nothing to read. Schemathesis calls that a validation mismatch, a warning by default, which here fails the run. Its warning about missing test data stays a warning.
- **Repeatable.** The seed is fixed, and nothing is kept between runs.

Against a failed job's instance, Schemathesis warns of missing test data, because reading a result repeatedly answered 404: a failed job has no result to reach, so those reads are answered 409, or 404 where the job is unknown.
