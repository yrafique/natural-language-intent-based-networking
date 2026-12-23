<p>
<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/assets/hero-phone-dark.svg">
  <source media="(max-width: 600px)" srcset="docs/assets/hero-phone-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
  <img src="docs/assets/hero-light.svg" width="100%" alt="Natural-Language Intent-Based Networking. English in, router config out, or a refusal that says why. Create a VPLS broadcast domain BDOM-1 with service-id 800 becomes three config lines for PE1 and PE2. Permit 10.0.0.0/8 except 10.1.0.0/16 is refused, because except is not supported.">
</picture>
</p>

Write a network change in plain English. Get Nokia SR OS config for each router, or a refusal that says why.

[See it](#see-it) · [Architecture](#architecture) · [Under the hood](#under-the-hood) · [Quick start](#quick-start)

![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-4F4CCB) ![Pydantic 2](https://img.shields.io/badge/Pydantic-2-4F4CCB) ![YANG with pyang](https://img.shields.io/badge/YANG-pyang-4F4CCB) [![MIT licence](https://img.shields.io/badge/licence-MIT-4F4CCB)](LICENSE)

A language model reads the request and picks out the values. It never writes the config: ordinary Python does that, so the same values always give the same lines. Then a check compares the config with your sentence. If anything you asked for is missing, you get no config.

This is an experiment for a two-router lab, and it never commits anything.

## See it

<p>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/shot-intent-dark.webp">
  <img src="docs/assets/shot-intent-light.webp" width="100%" alt="The app turning an Epipe request into config for PE1 and PE2, with six checks passed and the lab router check not run.">
</picture>
</p>

*What you asked for is marked in the config. Customer 1 was not in the request, so it is flagged for you to check.*

<p>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/shot-refused-dark.webp">
  <img src="docs/assets/shot-refused-light.webp" width="100%" alt="The app refusing a tunnel request. Bandwidth, min-bandwidth, 1 and Gbps are underlined, with the reasons listed below.">
</picture>
</p>

*A request it cannot meet in full. The words that stopped it are underlined, and there is no config.*

<p>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/shot-pipeline-dark.webp">
  <img src="docs/assets/shot-pipeline-light.webp" width="100%" alt="The pipeline page in four columns: Ground, Read, Build and Check.">
</picture>
</p>

*The first request again, one step at a time: the facts Python adds, the model's JSON, the config paths and each check.*

These are screenshots of the app replaying recorded model replies. No router was involved. Full size: [config](docs/assets/screen-intent-light.png), [refusal](docs/assets/screen-refused-light.png), [pipeline](docs/assets/screen-pipeline-light.png), [lab](docs/assets/screen-topology-light.png).

<details>
<summary><b>More screens: the lab, and the app on a phone</b></summary>
<br>

<p>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/shot-topology-dark.webp">
  <img src="docs/assets/shot-topology-light.webp" width="100%" alt="Two clients and two routers, PE1 and PE2, joined by a backbone link, with a table of interfaces and the text the model is given.">
</picture>
</p>

*The lab, drawn from its containerlab file and startup configs. It is not live status.*

<p>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/shot-phone-dark.webp">
  <img src="docs/assets/shot-phone-light.webp" width="100%" alt="The same Epipe result at phone width, with the navigation as a bar at the bottom.">
</picture>
</p>

</details>

## Architecture

<p>
<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/assets/architecture-phone-dark.svg">
  <source media="(max-width: 600px)" srcset="docs/assets/architecture-phone-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
  <img src="docs/assets/architecture-light.svg" width="100%" alt="Architecture. ibn.py or web.py passes the request to the prompt builder, which adds a YANG digest and interface names. The model server returns JSON, Pydantic validates it, yang_map builds paths, seven structure checks and the request check follow, then notes and an optional lab router check. Failed structure checks go back to the model up to three times.">
</picture>
</p>

Only one box uses a model. The dashed boxes depend on something you run: a model server, and lab routers if you have them.

## What happens to a request

<p>
<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/assets/flow-phone-dark.svg">
  <source media="(max-width: 600px)" srcset="docs/assets/flow-phone-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/flow-dark.svg">
  <img src="docs/assets/flow-light.svg" width="100%" alt="Flow chart of a request through seven gates. Not naming a router or getting no usable reply is an error. Bad replies, missing values and failed structure checks go back to the model up to three times. Losing part of the request is refused at once. With a lab router the config is validated and discarded, without one it is marked unvalidated.">
</picture>
</p>

There are two kinds of failure, treated differently. A malformed reply goes back to the model with the reason. A config that has lost part of the request is refused at once, because a model pushed to fit a value in may put it in the wrong place.

## 26 requests, and what came back

<p>
<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/assets/results-phone-dark.svg">
  <source media="(max-width: 600px)" srcset="docs/assets/results-phone-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/results-dark.svg">
  <img src="docs/assets/results-light.svg" width="100%" alt="The 26 example requests as tiles. 19 show their config lines. 7 are refused: values lost, two routers, two services, two routers, no PCE, no bandwidth and no latency.">
</picture>
</p>

I ran 26 requests on 23 December 2026 with Qwen3.5-9B-4bit and no router. The model picked the right service in all 26. The tool wrote config for 19 and refused 7. Each bar above is one line of config for one router, drawn to length. The requests, replies and results are in [`examples/replies.json`](examples/replies.json).

Three more checks on the same set:

- **Expected text.** Each of the 19 configs matched a separate list of what it should contain.
- **Damaged replies.** I removed or changed one value at a time in the model's replies, 91 times. None led to a config that was missing something the request asked for.
- **Nokia's public 25.10 model.** Every setting in the 19 configs exists there, with the right kind of value. No real router has checked them.

## Under the hood

| Piece | What it does here | Why |
|---|---|---|
| **Pydantic 2** | Defines the model's reply and every config operation | A malformed reply fails at the door, with an error the model can act on |
| **YANG digests** | Give the model the paths and types of one service | The full SR OS model is 21.7 MB, far too large for a prompt |
| **pyang** | Walks the real YANG schema and writes a new digest | Paths come from the vendor's model, not from memory |
| **ncclient, NETCONF** | Fetches YANG from a router with `get-schema` | The digest can match the release you run |
| **gNMI paths** | Are the internal form of each change | One typed path and value is easier to check than text |
| **SR OS MD-CLI** | Is what you read and paste | Operators review CLI, not JSON |
| **containerlab** | Describes the lab in one file | Interface names in the prompt come from that file |
| **Flask** | Serves the app on `127.0.0.1` only, with plain templates and no build step | The pages run the same pipeline code as the command line |

There is no agent framework and no tool calling. One HTTP request asks for JSON, and the standard library sends it.

### 1. A narrow contract for the model

The model fills in one small object. It does not choose paths, loop over routers or write syntax. From [`src/models/base.py`](src/models/base.py):

```python
class IntentExtraction(BaseModel):
    service_type: ServiceType = Field(
        ...,
        description=(
            "One of: system, bgp, ospf, isis, vprn, epipe, static_route."
        ),
    )
    service_name: str = Field(
        "default",
        description="A short service identifier (e.g. 'ACME', 'iBGP', 'core-pe').",
    )
    params: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Service-specific params. SAME dict used for every target "
            "device — yang_map will substitute device-keyed values "
            "(router-id, etc.) automatically."
        ),
    )
    notes: list[str] = Field(default_factory=list)
```

`ServiceType` is an enum, so an invented service fails validation. The error text goes into the next prompt, up to three times. In the 26 requests, one needed a retry.

### 2. YANG digests, so the prompt stays small

Each digest lists the root, required values, allowed settings and common mistakes for one service. From [`src/yang_facets/nokia/epipe.yaml`](src/yang_facets/nokia/epipe.yaml):

```yaml
root: "/configure/service/epipe"
key: service-name
required_params:
  - service_name: string
  - service_id: uint32
leaves:
  - { path: "/configure/service/epipe[service-name=NAME]/service-id", type: uint32, mandatory: true }
  - { path: "/configure/service/epipe[service-name=NAME]/customer", type: leafref, mandatory: true }
```

The whole prompt was 1,202 to 2,101 tokens across the 26 requests, counted with the model's own tokenizer. It holds the instructions, the digest for one service if there is one, the real interface names and your sentence.

The six digests here were written by hand. [`yang_distill.py`](src/tools/yang_distill.py) builds others with pyang. Run on Nokia's public 25.10 model, eight levels deep, it found 1,379 settings for VPLS and 4,546 for VPRN. The prompt takes at most 25 from any digest: required ones first, then the shallowest.

<details>
<summary><b>Where the YANG comes from</b></summary>
<br>

[`yang_fetch.py`](src/core/yang_fetch.py) has two sources:

- **Your router.** NETCONF `get-schema` on port 830, through `ncclient`, or through a lab container when the port is not reachable from your computer.
- **Nokia's public repository**, [nokia/7x50_YangModels](https://github.com/nokia/7x50_YangModels), when there is no router.

Fetching is a separate step you run yourself. It is never part of a request. The commands are in the [digest notes](src/yang_facets/README.md).

</details>

### 3. Plain Python writes the config

[`yang_map()`](src/core/yang_tools.py) has 14 mappers, one per service. Every router gets the same function and the same values, so two routers cannot drift apart. The result is a list of `GnmiSetOp`: a gNMI path and a JSON value. The tool turns those into MD-CLI for you to read. It does not send gNMI to a router.

Interface names and router IDs are the exceptions. `to_pe2` on PE1 becomes `to_pe1` on PE2, because [`topology_map.py`](src/core/topology_map.py) reads who connects to whom.

### 4. The checks, and which of them can say no

| Check | Looks for | If it fails |
|---|---|---|
| [`agent_validators.py`](src/core/agent_validators.py) | Seven structure rules: known routers, `/configure` paths, value ranges, the same shape on each router | Back to the model |
| [`request_check.py`](src/core/request_check.py) | Every number, address and known option from your sentence, under its own label | **No config** |
| [`cli_lint.py`](src/core/cli_lint.py) | Syntax from other router systems | A note |
| [`yangson_validator.py`](src/core/yangson_validator.py) | Types, allowed values and required settings, for what the digest lists | A note |
| [`router_ssh.py`](src/core/router_ssh.py) | What a lab router says to `validate` | Status `failed` |

The router check opens `configure private`, pastes the config, runs `validate` and then `discard`.

**About yangson.** The digest check is this project's own code. A hook that would check values against the full YANG model with [yangson](https://github.com/CZ-NIC/yangson) is written but switched off, and it needs more work before it can be trusted.

### One request, all the way through

Request 16 of the 26, as recorded:

> Build an Epipe pseudowire PLINE-A with service-id 702 between PE1 and PE2, SAP 1/1/c1/1:702.

**The model's reply**, one call, 6.0 seconds including the checks:

```json
{
  "service_type": "epipe",
  "service_name": "PLINE-A",
  "params": { "service_id": 702, "customer": "1", "sap": ["1/1/c1/1:702"] },
  "notes": []
}
```

**What the mapper builds**, the first of two operations for PE1:

```python
GnmiSetOp(
    device="PE1",
    path="/configure/service/epipe[service-name=PLINE-A]",
    value={
        "nokia-conf:admin-state": "enable",
        "nokia-conf:customer": "1",
        "nokia-conf:service-id": 702,
    },
)
```

**The config**, the same four lines for PE1 and PE2:

```text
/configure service epipe "PLINE-A" admin-state enable
/configure service epipe "PLINE-A" customer 1
/configure service epipe "PLINE-A" service-id 702
/configure service epipe "PLINE-A" sap "1/1/c1/1:702" admin-state enable
```

| Check | Result |
|---|---|
| Reply format | Passed: `epipe` with 3 values |
| Structure | Passed: all 7 |
| Request check | Passed: `PLINE-A`, `702` and `1/1/c1/1:702` are all in the config |
| Not in the request | `customer 1`, listed for you to check |
| Foreign syntax | None found |
| Digest types | Agree |
| Lab router | Not run, so the status is `unvalidated` |

See it yourself with `python ibn.py --replay 16`.

## Quick start

You need Python 3.9 or newer. The app and the replays need no model and no router.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python web.py                  # http://127.0.0.1:8000
```

Or stay in the terminal:

```console
$ python ibn.py --replay 11
Saved reply from mlx-community/Qwen3.5-9B-4bit, 2026-12-23

Request   Enable MPLS and LDP on interfaces system and to_pe2 on PE1 and PE2.
Refused   it also asks for LDP: one service at a time

No config was produced.
```

### Your own requests

Start any server with an OpenAI-style chat endpoint, then:

```bash
cp .env.example .env      # set LLM_API_BASE and LLM_MODEL
python web.py --live
python ibn.py "Create a VPLS BDOM-7 with service-id 807 on PE1 and PE2"
```

I tested with `mlx_lm.server` and Qwen3.5-9B-4bit on an Apple silicon Mac, with thinking turned off. Other models and servers are untested.

| Setting | Default | Use |
|---|---|---|
| `LLM_API_BASE` | `http://localhost:11434` | Model server |
| `LLM_MODEL` | `llama3.1:8b` | Model name |
| `OPENAI_API_KEY` | none | Only if your server needs a key |
| `IBN_MAX_RETRIES` | `3` | Retries after a bad reply |
| `ROUTER_PASS` | none | Lab router password. Unset skips the router check |

### Optional: check on a lab router

The [containerlab](https://containerlab.dev) file starts two routers and two clients. You supply the SR OS simulator image and its licence. Neither is included here.

```bash
export SRSIM_IMAGE=<your image> SRSIM_LICENSE=<path to your licence>
sudo -E containerlab deploy -t containerlab/topo-2node.clab.yml
```

Then use `ibn.py`. The web page never contacts a router. I have not re-run this step for this release, because it needs that licence.

## Tests

```bash
python -m pytest -q
```

These need no model or router: 215 passed and 1 was skipped on 23 December 2026. The skipped one runs only if Ollama is available. They include a test for each way a value used to get lost. To repeat the 26 requests with your own model, run `python tests/intent_matrix.py out.json`.

## Design decisions and limits

- **Refuse rather than guess.** The tool has no partial output. Half a filter is worse than none.
- **One router for some requests.** BGP peers, tunnel endpoints, next hops, interface addresses and host names differ on each router, so name one router at a time.
- **One service per request.** "MPLS and LDP" is refused.
- **No SR-TE bandwidth, latency or controller settings.**
- **The check has a fixed list of option words.** Filters refuse any word they do not know. For other services, an unusual word without a number can still be missed, so read the config.
- **It checks that values are there, not that the design is right.** If a request gives two AS numbers, make sure each is in the right place.
- **Filters have one entry,** and all other traffic is dropped unless you say otherwise. "Allow this and drop everything else" is often refused, because this model misreads it.
- **Digests cover six of the 14 services.** For the others, the digest check is skipped and the output says so. That was 11 of the 19 configs.
- **Only Nokia SR OS works,** and only adding config, not removing it.
- **It stops at the config.** It prints `show` commands for you to run afterwards. It does not push, watch or roll back.

## Layout

```text
ibn.py              command line
web.py              the app: templates/ and static/
src/core/           prompt, mappers, checks, YANG fetch, optional router check
src/models/         Pydantic models
src/tools/          pyang digest builder
src/yang_facets/    digests for six services
examples/           26 saved requests, replies and configs
containerlab/       two-router lab
docs/assets/        pictures, and the scripts that make them
tests/
```

## Licence

[MIT](LICENSE). This is an independent personal project. It is not a Nokia product, and it is not affiliated with or endorsed by Nokia. Nokia and SR OS are trademarks of Nokia.
