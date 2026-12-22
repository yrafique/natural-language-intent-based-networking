<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
  <img src="docs/assets/hero-light.svg" width="100%" alt="Natural-Language Intent-Based Networking. Say what the network should do, review the config it writes. A plain-English request leads to the same service config for two routers, PE1 and PE2.">
</picture>

Write a network change in plain English and get Nokia SR OS config back, one block
per router, ready to read before anyone applies it. A language model reads the
request and picks out the values. It never writes the config: ordinary Python does
that, so the same values always give the same lines.

This is an experiment for a small lab, and it never commits anything.

## See it

This needs no model and no router. It uses a saved model reply:

```console
$ python ibn.py --replay 18
Saved reply from mlx-community/Qwen3.5-9B-4bit, 2026-12-23

Request   Create a VPLS broadcast domain BDOM-1 with service-id 800 on PE1 and PE2.
Read as   vpls "BDOM-1"  service_id=800  customer=1
Note      PE1: not in the request, so check: customer 1
Note      PE2: not in the request, so check: customer 1

PE1  (unvalidated)
/configure service vpls "BDOM-1" admin-state enable
/configure service vpls "BDOM-1" customer 1
/configure service vpls "BDOM-1" service-id 800
  # PE1: router unreachable (lab not running, or ROUTER_PASS not set)
```

PE2 gets the same three lines. The output ends with the `show` commands to run after
you apply the change. *Unvalidated* means no router has checked the config.

A request it cannot meet in full gets no config at all:

```console
$ python ibn.py "Permit 10.0.0.0/8 except 10.1.0.0/16 on PE1, filter 112"
Request   Permit 10.0.0.0/8 except 10.1.0.0/16 on PE1, filter 112
Refused   'except' is not supported

No config was produced.
```

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/how-it-works-dark.svg">
  <img src="docs/assets/how-it-works-light.svg" width="100%" alt="Eight steps: your request, language model, value check, mapper, config text, request check, an optional lab router, and you. Only the language model step uses a model.">
</picture>

The request check is there because models drop things. Every number and address in your
request must appear in the config, and so must options such as `passive` or `tcp`. If
one is missing, there is no config. Values you did not give, such as a
default customer number, are listed for you to check.

With the lab running, each router receives the config in a private session, runs
`validate`, and then discards it.

## Quick start

You need Python 3.9 or newer.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python ibn.py --replay 18
```

For your own requests, start any server with an OpenAI-style chat endpoint, then:

```bash
cp .env.example .env      # set LLM_API_BASE and LLM_MODEL
python ibn.py "Create a VPLS BDOM-7 with service-id 807 on PE1 and PE2"
```

I tested with `mlx_lm.server` and Qwen3.5-9B-4bit on an Apple silicon Mac, with
thinking turned off. Other models and servers are untested.

| Setting | Default | Use |
|---|---|---|
| `LLM_API_BASE` | `http://localhost:11434` | Model server |
| `LLM_MODEL` | `llama3.1:8b` | Model name |
| `OPENAI_API_KEY` | none | Only if your server needs a key |
| `IBN_MAX_RETRIES` | `3` | Retries after a bad reply |
| `ROUTER_PASS` | none | Lab router password. Unset skips the router check |

### Optional: check on a lab router

The [containerlab](https://containerlab.dev) file starts two routers and two clients.
You supply the SR OS simulator image and its licence. Neither is included here.

```bash
export SRSIM_IMAGE=<your image> SRSIM_LICENSE=<path to your licence>
sudo -E containerlab deploy -t containerlab/topo-2node.clab.yml
```

I have not re-run this step for this release, because it needs that licence.

## What it gets right, and what it does not

I ran 26 requests on 23 December 2026, with no router. The model picked the right
service in all 26. The tool wrote config for 19 and refused 7. Each of
the 19 matched a separate list of what it should contain. The requests, replies and results are in
[`examples/replies.json`](examples/replies.json).

Two more checks on the same set:

- **Damaged replies.** I removed or changed one value at a time in the model's replies,
  91 times. None led to a config that was missing something the request asked for.
- **Nokia's public 25.10 model.** Every setting in the 19 configs exists there, with the
  right kind of value. No real router has checked them.

The 7 refusals show the limits:

- **One router for some requests.** BGP peers, tunnel endpoints, next hops, interface
  addresses and host names differ on each router, so name one router at a time.
- **One service per request.** "MPLS and LDP" is refused.
- **No SR-TE bandwidth, latency or controller settings.**

Other limits:

- **The check has a fixed list of option words.** Filters refuse any word they do not
  know. For other services, an unusual word without a number can still be missed, so read
  the config.
- **It checks that values are there, not that the design is right.** If a request gives
  two AS numbers, make sure each is in the right place.
- **Filters have one entry,** and all other traffic is dropped unless you say otherwise.
  "Allow this and drop everything else" is often refused, because this model misreads it.
- **Only Nokia SR OS works,** and only adding config, not removing it.

## Layout

```text
ibn.py              command line
src/core/           prompt, mappers, request check, optional router check
src/yang_facets/    short digest of the config paths for six services
examples/           26 saved requests, replies and configs
containerlab/       two-router lab
tests/
```

## Tests

```bash
python -m pytest -q
```

These need no model or router. They include a test for each way a value used to get lost.
One extra test runs only if Ollama is available. To repeat the 26 requests with your own model, run `python tests/intent_matrix.py out.json`.

## Licence

[MIT](LICENSE). This is an independent personal project. It is not a Nokia product, and
it is not affiliated with or endorsed by Nokia. Nokia and SR OS are trademarks of Nokia.
