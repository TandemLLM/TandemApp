<p align="center">
  <img src="docs/media/banner.png" width="100%" alt="TandemLLM: your private AI environment">
</p>
<h1 align="center">TandemApp</h1>
<p align="center">
  <a href="https://tandemllm.0xbakeer.com"><img src="https://img.shields.io/badge/website-tandemllm.0xbakeer.com-3987e5" alt="website"></a>
  <a href="https://tandemapp.0xbakeer.com"><img src="https://img.shields.io/badge/docs-tandemapp.0xbakeer.com-3987e5" alt="docs"></a>
  <a href="https://github.com/TandemLLM/TandemApp/releases/latest"><img src="https://img.shields.io/github/v/release/TandemLLM/TandemApp?color=3987e5" alt="release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue" alt="license"></a>
  <a href="https://github.com/TandemLLM/TandemEngine"><img src="https://img.shields.io/badge/engine-TandemEngine-76b900" alt="TandemEngine"></a>
  <img src="https://img.shields.io/github/stars/TandemLLM/TandemApp?style=social" alt="stars">
</p>

<p align="center">
  <a href="https://ko-fi.com/0xbakeer"><img src="https://ko-fi.com/img/githubbutton_sm.svg" height="28" alt="Buy me a coffee on Ko-fi"></a>
  <a href="https://github.com/sponsors/0xBakeer"><img src="https://img.shields.io/badge/GitHub%20Sponsors-sponsor-ea4aaa?logo=githubsponsors&logoColor=white&style=for-the-badge" height="28" alt="Sponsor on GitHub"></a>
  <a href="https://x.com/TandemLLM"><img src="https://img.shields.io/badge/@TandemLLM-000000?logo=x&logoColor=white&style=for-the-badge" height="28" alt="TandemLLM on X"></a>
  <a href="https://x.com/0xBakeer"><img src="https://img.shields.io/badge/@0xBakeer-000000?logo=x&logoColor=white&style=for-the-badge" height="28" alt="0xBakeer on X"></a>
</p>

<table>
  <tr>
    <td width="33%" valign="top"><img src="docs/gallery/setup-models.webp" width="100%" alt="The Setup Guide's models step: one tile per model with its measured speed"><br><sub>Setup Guide: one tile per model, each with its measured speed.</sub></td>
    <td width="33%" valign="top"><img src="docs/gallery/setup-speed.webp" width="100%" alt="Nemotron 3.5 Bolt's speed table in the Setup Guide: tok/s and KL for each size"><br><sub>Each size's tok/s and KL, here Nemotron 3.5 Bolt.</sub></td>
    <td width="33%" valign="top"><img src="docs/gallery/setup-community.webp" width="100%" alt="Community weights in the Setup Guide: turboderp's Qwen3.8-Flash-Next EXL3 packs"><br><sub>Community weights with their maker: turboderp's Flash-Next packs.</sub></td>
  </tr>
  <tr>
    <td width="33%" valign="top"><img src="docs/gallery/performance.webp" width="100%" alt="Performance: live decode speed and each running request"><br><sub>Performance: live decode speed and every running request.</sub></td>
    <td width="33%" valign="top"><img src="docs/gallery/performance-history.webp" width="100%" alt="Performance history: decode speed, time to first token, tokens per block and draft acceptance"><br><sub>History: decode speed, first-token time, tokens per block, draft acceptance.</sub></td>
    <td width="33%" valign="top"><img src="docs/gallery/usage.webp" width="100%" alt="Usage: tokens per day over a year"><br><sub>Usage: tokens per day for a year.</sub></td>
  </tr>
</table>

<p align="center">
  More pictures, the Chat tab (beta) among them: <a href="docs/gallery/README.md">docs/gallery</a>
</p>

TandemApp is a dashboard, gateway and usage ledger in front of OpenAI-compatible servers and
cloud APIs. Clients send their requests to one address; TandemApp routes each one by its model id
to the backend that serves it and records tokens, timings and cost. It also manages a fleet of
machines through TandemNode, its agent on each machine, and carries Chat (chatd) and the
conductor.

TandemApp runs no model itself. The engine is a separate project,
[TandemEngine](https://github.com/TandemLLM/TandemEngine); TandemApp talks to it, and to any other
OpenAI-compatible server, over HTTP. The engine API it expects is
[contracts/engine-api-v1](contracts/engine-api-v1/README.md).

## MiniCPM-o 5.5 Full Omni, full-duplex live calls, and 3D companions (v0.22.0 + TandemEngine v0.27.0)

![MiniCPM-o 5.5 Full Omni in TandemEngine v0.27.0 and TandemApp v0.22.0](docs/media/release-v0.27.0-hero.png)

`v0.22.0` pairs with [TandemEngine v0.27.0](https://github.com/TandemLLM/TandemEngine/releases/tag/v0.27.0) to ship full-duplex live voice and video calls (`/v1/realtime` bridge, browser software NLMS acoustic echo cancellation, `24 kHz` streaming PCM speech with WAV fallback, four rigged 3D GLB animated companions with AnalyserNode lip-sync, Omni & Voice settings at `#/omni` with custom voice upload/delete, Talk While It Works async background delegation and spoken conversation memory), generalized multi-GPU fleet management with on-demand standby / Wake-on-LAN, separated `TandemNode` vs `TandemEngine` fleet versions and DGX serial pairing (`#14`), NemoChonk KV cache format estimation (`#15`), Hy4.1-flash V2 H8 cards (`hy41-3.65`, `hy41-4.18`), and Setup Guide cards for OpenBMB's MiniCPM-o 5.5 Full Omni (`minicpm-o-5.5-exl3-3.60` and `minicpm-o-5.5-exl3-2.65`). Direct BF16 fidelity (6-domain held-out assistant KL / top-1 across 74,285 tokens) and NVIDIA DGX Spark GB10 runtime measurements (4 concurrent paged-KV 65k slots, 18 of 18 stress checks passing):

| profile | Hugging Face pack | disk / GPU alloc | 6-domain KL / BF16 top-1 (peaked) | decode C1 code / C2 / C4 (tok/s) | prefill 2.7k / 11k / 45k | TTS WAV RTF / stream TTFA |
|-|-|-|-|-|-|-|
| `minicpm-o-5.5-exl3-3.60` (recommended, 3.60 bpw) | [`0xBakeer/TandemLLM-MiniCPM-o-5_5-EXL3-3.60`](https://huggingface.co/0xBakeer/TandemLLM-MiniCPM-o-5_5-EXL3-3.60) | 22.07 GB / 21.0 GiB | `0.0092` / `96.33 %` (`98.84 %`) | `73.3` / `90.0` / `137.0` | `3,454` / `3,468` / `3,011` | `0.24x` / `249 ms` |
| `minicpm-o-5.5-exl3-2.65` (compact, 2.65 bpw) | [`0xBakeer/TandemLLM-MiniCPM-o-5_5-EXL3-2.65`](https://huggingface.co/0xBakeer/TandemLLM-MiniCPM-o-5_5-EXL3-2.65) | 18.04 GB / 17.0 GiB | `0.0295` / `93.68 %` (`97.92 %`) | `73.2` / `95.3` / `149.5` | `3,568` / `3,496` / `3,105` | `0.24x` / `221 ms` |

## Hy4.1-flash setup card and standalone EXL3 packs (`hy41-3.65`, `hy41-4.18`, `hy41-3.56`)

![Hy4.1-flash in TandemEngine v0.26.0 and TandemApp v0.21.0](docs/media/release-v0.26.0-hero.png)

TandemApp adds Setup Guide cards and placement planning for Tencent's Hy4.1-flash (~220B total / ~11B active MoE with four SSD Engram tables, 27-layer SigLIP2 vision, two-mode reasoning, and an embedded 5-layer DFly2.1 block-8 drafter requiring no separate drafter download) across three standalone public EXL3 packs (`hy41-3.65`, `hy41-4.18`, and `hy41-3.56`). `v0.21.0` paired with [TandemEngine v0.26.0](https://github.com/TandemLLM/TandemEngine/releases/tag/v0.26.0) also ships measured group decode totals in the Parallel view (`SRV-1020`), one-click TandemApp and per-Spark TandemEngine updaters, and local Spark control and recovery flows. Direct BF16 fidelity (5-domain held-out assistant KL / top-1 across 110,320 tokens) and NVIDIA DGX Spark GB10 runtime measurements (48 of 48 bit-exact `self_check`, 100 % NIAH up to 127k, 72 stress requests with 0 errors on `hy41-3.56`):

| profile | Hugging Face pack | disk / GPU weights | 5-domain KL / BF16 top-1 (peaked) | decode B=1 code / B=4 / B=8 (tok/s) | prefill 16k / 66k / 127k |
|-|-|-|-|-|-|
| `hy41-3.65` (recommended, 3.65 bpw H8) | [`0xBakeer/TandemLLM-Hy4.1-flash-EXL3-3.65`](https://huggingface.co/0xBakeer/TandemLLM-Hy4.1-flash-EXL3-3.65) | 114.67 GB / ~70.5 GiB | `0.0163` / `96.40 %` (`98.62 %`) | pending live DGX Spark run | pending |
| `hy41-4.18` (closest to BF16, 4.18 bpw H8) | [`0xBakeer/TandemLLM-Hy4.1-flash-EXL3-4.18`](https://huggingface.co/0xBakeer/TandemLLM-Hy4.1-flash-EXL3-4.18) | 124.78 GB / ~79.9 GiB | `0.0097` / `97.17 %` (`98.86 %`) | pending live DGX Spark run | pending |
| `hy41-3.56` (compact, 3.56 bpw H5) | [`0xBakeer/TandemLLM-Hy4.1-flash-EXL3-3.5`](https://huggingface.co/0xBakeer/TandemLLM-Hy4.1-flash-EXL3-3.5) | 112.40 GB / 68.4 GiB | `0.0223` / `95.68 %` (`98.23 %`) | `51.5` (`24.8` plain) / `65.0` / `93.7` E2E (`102.3` steady) | `1,342` / `1,330` / `1,307` (`100 %` NIAH) |

![Hy4.1-flash served decode and DFly2.1 scaling on DGX Spark GB10](docs/media/hy41-v0260-speed-benchmarks.png)

## Nemotron-Labs-Cascade-3-30B-A3B setup cards, `xml_exact` tools, and conductor hardening (v0.20.0 + TandemEngine v0.25.0)

![Nemotron-Labs-Cascade-3-30B-A3B in TandemEngine v0.25.0 and TandemApp v0.20.0](docs/media/release-v0.25.0-hero.png)

`v0.20.0` pairs with [TandemEngine v0.25.0](https://github.com/TandemLLM/TandemEngine/releases/tag/v0.25.0) to add Setup Guide cards, 8-lane 1M-token (`1,048,576`) placement planning (`6,144 B/tok`), and lossless `xml_exact` tool-call parsing for NVIDIA's Nemotron-Labs-Cascade-3-30B-A3B across two standalone EXL3-SC packs in [one Hugging Face collection](https://huggingface.co/collections/0xBakeer/nemotron-labs-cascade-3-30b-a3b-exl3-sc-for-tandemllm-6b2830f1814d3f2c25b68f64). It also adds strict `chatd` tool argument validation and hardens conductor classifier framing and plan-to-execution transitions across warm and cold restarts. Measured on one NVIDIA DGX Spark GB10 (67 of 67 bit-exact `self_check`, 6 of 6 NIAH):

| profile | Hugging Face pack | disk / 1M memory | quality vs BF16 | decode C=1 (2k) / C=4 / C=8 (tok/s) | prefill 8k / 32k / 128k / 512k |
|-|-|-|-|-|-|
| `cascade3-exl3-k6mix-h8` (recommended, 6.06 bpw H8) | [`0xBakeer/TandemLLM-Nemotron-Labs-Cascade-3-30B-A3B-EXL3-6.0`](https://huggingface.co/0xBakeer/TandemLLM-Nemotron-Labs-Cascade-3-30B-A3B-EXL3-6.0) | 25.31 GB / 30.30 GiB | Real-domain KL `0.0117`, Top-1 `96.96 %` (`95.18 %` 4-domain) | 68.4 (`25.0` @ 900k) / 186.6 / 247.0 (`237.7` v+c) | 6,930 / 6,408 / 4,424 / 2,168 |
| `cascade3-exl3` (compact, 4.04 bpw H6) | [`0xBakeer/TandemLLM-Nemotron-Labs-Cascade-3-30B-A3B-EXL3-4.0`](https://huggingface.co/0xBakeer/TandemLLM-Nemotron-Labs-Cascade-3-30B-A3B-EXL3-4.0) | 17.15 GB / 22.72 GiB | 4-domain PPL `7.1921`, KL `0.0570`, Top-1 `93.08 %` | 99.0 (`39.9` @ 512k) / 231.7 / 343.5 (`318.5` v+c) | 7,152 / 6,638 / 4,781 / 2,184 |

![Nemotron-Labs-Cascade-3-30B-A3B speed benchmarks on DGX Spark GB10](docs/media/cascade3-v0250-speed-benchmarks.png)

## Muse-Glimmer-1.5-30B setup cards and composer update (v0.19.0 + TandemEngine v0.24.0)

![Muse-Glimmer-1.5-30B in TandemEngine v0.24.0 and TandemApp v0.19.0](docs/media/release-v0.24.0-hero.png)

`v0.19.0` adds Setup Guide cards, 1M-token (`1,048,576`) default window planning, and `atem_xml` tool-call parsing for Meta's Muse-Glimmer-1.5-30B across Meta's official NVFP4 checkpoint and two standalone EXL3-SC packs in [one Hugging Face collection](https://huggingface.co/collections/0xBakeer/muse-glimmer-15-30b-exl3-sc-for-tandemllm-6b267bceebf8f90a44b796b8), all pairing with Meta's 1.87 GB DFlash-2 assistant (`meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant`). It also fixes chat composer height reset when clearing or sending long prompts and updates the composer into a two-zone writing canvas and single-row control dock. Measured on one NVIDIA DGX Spark GB10 (50-layer ViT-G/14 vision on, 67 of 67 bit-exact `self_check`):

| profile | Hugging Face pack | disk / decode weights | quality vs BF16 | decode C=1 / C=4 / C=8 (tok/s) | prefill 8k / 32k / 128k |
|-|-|-|-|-|-|
| `muse-glimmer-1.5-30b-nvfp4` (recommended) | [`meta-models/Muse-Glimmer-1.5-30B-NVFP4`](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-NVFP4) | 17.43 / 14.91 GB | `91/100` `tool-eval-bench` (69/69) | 52.4 to 54.3 (83.9 math) / 158.5 (170.3 live) / 244.0 (285.1 live) | 3,322 / 2,954 / 2,102 |
| `muse-glimmer-1.5-30b-exl3-3.25-h5` (fastest) | [`0xBakeer/TandemLLM-Muse-Glimmer-1.5-30B-EXL3-3.25-H5`](https://huggingface.co/0xBakeer/TandemLLM-Muse-Glimmer-1.5-30B-EXL3-3.25-H5) | 17.61 / 11.08 GB (`-25.7 %`) | PPL `6.7228`, KL `0.0444`, Top-1 `92.23 %` | 73.0 (126.7 math) / 163.7 (202.2 live) / 281.3 (323.3 live) | 2,176 / 2,021 / 1,528 |
| `muse-glimmer-1.5-30b-exl3-4.00-h6` (closest to BF16) | [`0xBakeer/TandemLLM-Muse-Glimmer-1.5-30B-EXL3-4.00-H6`](https://huggingface.co/0xBakeer/TandemLLM-Muse-Glimmer-1.5-30B-EXL3-4.00-H6) | 20.14 / 13.61 GB (`-8.7 %`) | PPL `6.5944`, KL `0.0212`, Top-1 `94.82 %` | 54.6 (83.7 math) / 160.1 / 249.6 | 2,094 / 1,949 / 1,490 |

![Muse-Glimmer-1.5-30B three quant tiers overview](docs/media/muse-glimmer-v0240-benchmarks.png)

## NemoChonk-Nano-95B-A7B setup cards (v0.18.0 + TandemEngine v0.23.0)

`v0.18.0` adds Setup Guide cards, placement planning, and `bracket_args` tool-call parsing for
Mistral's NemoChonk-Nano-95B-A7B across three public EXL3 packs in
[one Hugging Face collection](https://huggingface.co/collections/0xBakeer/nemochonk-nano-95b-a7b-exl3-for-tandemllm-6b255072b7c63ab4a5b0a106),
measured on one NVIDIA DGX Spark (131,072 window, 8 lanes, vision on, thinking on, `T=1.0`):

| profile | Hugging Face pack | GPU load / 64k peak | decode x1 / x4 / x8 (tok/s) | prefill 8k / 32k / 64k | mean KL |
|-|-|-|-|-|-|
| `nemochonk-exl3-hybrid-3.14` (default) | [`0xBakeer/TandemLLM-NemoChonk-Nano-95B-A7B-EXL3-Hybrid-3.14`](https://huggingface.co/0xBakeer/TandemLLM-NemoChonk-Nano-95B-A7B-EXL3-Hybrid-3.14) | 42.7 / 47.9 GB | 72.3 (80.2 code) / 151.5 (160.5 greedy) / 208.4 (247.9 steady) | 2,950 / 2,995 / 2,926 | 0.0437 |
| `nemochonk-exl3-3.0` (max speed) | [`0xBakeer/TandemLLM-NemoChonk-Nano-95B-A7B-EXL3-3.0`](https://huggingface.co/0xBakeer/TandemLLM-NemoChonk-Nano-95B-A7B-EXL3-3.0) | 41.1 / 46.3 GB | 74.9 (81.4 greedy) / 159.3 (163.2 greedy) / 214.1 | 2,982 / 3,028 / 2,971 | 0.0489 |
| `nemochonk-exl3-h2-mxfp4` (quality) | [`0xBakeer/TandemLLM-NemoChonk-Nano-95B-A7B-EXL3-H2-MXFP4`](https://huggingface.co/0xBakeer/TandemLLM-NemoChonk-Nano-95B-A7B-EXL3-H2-MXFP4) | ~54.0 GB | 70.8 (78.9 code) / 142.2 (147.7 greedy) / 180.6 (226.1 steady) | 3,431 / 3,447 / 3,376 | 0.0182 |

![NemoChonk-Nano-95B-A7B 3 EXL3 quant tiers overview](docs/media/nemochonk-v0230-benchmarks.png)

## Install

From a release: the archive carries the built page, so the host needs Python alone.

    curl -fsSLO https://github.com/TandemLLM/TandemApp/releases/download/v0.22.0/tandemapp-0.22.0.tar.gz
    tar -xzf tandemapp-0.22.0.tar.gz && bash tandemapp-0.22.0/packaging/install.sh

A release also has the wheel the engine loads as its extension for the chat mode
(`tandemapp-0.22.0-py3-none-any.whl`, for the engine's `install.sh --with-chat --app-wheel FILE`), the
page alone (`tandemapp-dashboard-0.22.0.tar.gz`) and the Helm chart (`tandemapp-0.22.0.tgz`).

From a checkout:

Python 3.11 or newer. The web page is a build output and not in git: build it with Node 20.19 or
newer, or fetch a released bundle (`tools/dashboard_bundle.py fetch`).

    python3 tools/dashboard_bundle.py build
    python3 -m pip install '.[app]'       # '.[host]' adds NVML for GPU hosts

Other ways: `brew install ./packaging/homebrew/tandemapp.rb`, or the image
`docker build -f packaging/Dockerfile.app -t tandemllm-app .`

## Run

    tandem-app                            # 127.0.0.1:8080, state in ~/.tandemllm
    open http://127.0.0.1:8080/dashboard/

`tandem-app service install --open` runs it in the background (launchd on macOS, a systemd user
unit on Linux). `tandem-app check` prints what would run without starting anything.

## Layout

| path | what it is |
|-|-|
| `proxy/` | the controller: gateway, ledger, fleet, `tandem-app` and `tandem-node` |
| `tandemapp/` | the conductor and the dashboard API |
| `chatd/` | Chat's service |
| `dashboard/` | the web page (TypeScript, Vite) |
| `contracts/` | the API contracts with the engine and between the parts |
| `packages/` | the texts the conductor ships with |
| `packaging/` | the build backend, Dockerfile and Homebrew formula |
| `tests/`, `tools/` | the test suite and the tools |
| `docs/` | the documentation (`docs/README.md`); `docs/reference/` is generated from the code by `tools/gen_reference.py` |

## Tests

    python3 tests/script_suite.py --all
    (cd dashboard && npm ci && npx vitest run)

## Documentation

[docs/README.md](docs/README.md) lists the pages: [docs/proxy.md](docs/proxy.md) covers configuration, the fleet, TandemNode and the data plane, and the others the dashboard, the Chat tab, the conductor and its chat mode inside the engine. [CHANGELOG.md](CHANGELOG.md) lists the changes.

## Support

TandemLLM is free and open source. If it saves you time or money, you can help keep it going:

- [Buy me a coffee on Ko-fi](https://ko-fi.com/0xbakeer)
- [Sponsor on GitHub](https://github.com/sponsors/0xBakeer)
- Follow [@TandemLLM](https://x.com/TandemLLM) for releases and [@0xBakeer](https://x.com/0xBakeer) for the work behind them
- Enterprise solutions and the commercial license: [mail@0xbakeer.com](mailto:mail@0xbakeer.com)


## License

AGPL-3.0-only ([LICENSE](LICENSE)), or a commercial license
([COMMERCIAL-LICENSE.md](COMMERCIAL-LICENSE.md)). Third-party notices: [NOTICE](NOTICE). The
documentation in `docs/` is CC BY 4.0 ([docs/LICENSE](docs/LICENSE)).
