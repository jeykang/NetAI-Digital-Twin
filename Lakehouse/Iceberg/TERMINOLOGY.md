# TERMINOLOGY — the words this project uses, and the ones it does not

Adopted 2026-09-21 after the professor twice flagged that "harness" and "agent" read as
LLM harnesses and LLM agents (calls of 2026-08-21 and 2026-09-16). Inside the project
"agent" was also doing two jobs at once: the driving policy under test *and* the other
road users. The replacements below borrow the vocabulary of the scenario-based
validation standards (ISO 34502, ASAM OpenSCENARIO, SOTIF), which resolves the
ambiguity and gives the papers the formal framing he asked for in the same move.

**Rule.** Prose, docs, figures, slides, papers and new code use the *use* column.
Existing code identifiers keep their names until the module is next touched (see
"identifiers still carrying old names"); a doc that must mention such an identifier
writes it in backticks and does not use the word in prose. When a term is introduced
in a paper, expand it once in a terminology box, not a footnote.

## The convention

| concept | use | do not use | precedent |
|---|---|---|---|
| the whole validation system built on the lakehouse | **proving ground** (in Korean, 검증장); "a data-driven / virtual proving ground" | harness, testbed (acceptable in systems venues, second choice), rig | "virtual proving ground" is an established automotive term; 검증장 is the professor's own word |
| the component that runs a policy over episodes and scores it (`evaluation/evaluator.py`, formerly `harness.py`) | **evaluator** — open-loop evaluator, closed-loop evaluator | harness | says what it does |
| the metric code (`evaluation/metrics.py`) | **scorer** | — | NAVSIM's PDM scorer |
| our AlpaSim plugin (`driver=harness`, package `alpasim_harness`) | **policy bridge** | harness plugin, harness driver | it bridges our policy contract into AlpaSim |
| the thing being evaluated | **driving policy**; on first use "the driving policy — the system under test (SUT)" | agent, model (alone), planner (alone) | SUT is the standards' term; the code already says `Policy` |
| the interface a driving policy implements | **policy contract** | agent interface | `evaluation/README.md` already calls it "the whole contract" |
| other road users (tracked cuboids, `obstacle.offline`) | **actors** in code and tables, **traffic participants** in prose on first use | agents | ISO/ASAM; CARLA and OpenSCENARIO use "actors"; NAVSIM's "reactive agents" is exactly the collision to avoid |
| the curation axis built from actor proximity | **traffic conflict** | agent-conflict | the traffic-engineering "conflict technique" (near-crash interaction) is what the axis measures |
| the 121-frame window Cosmos augments | **interaction window** | agent window | |
| deciding which clips earn a closed-loop rollout (`evaluation/skip.py`) | **rollout triage**; the predictor inside it is the **screen**; the budget is the **dial** | skip policy (collides with driving policy) | triage = deciding who gets the expensive resource |
| the six cheap policies scored on every clip | **reference ladder** / **baseline ladder** | — | |
| condition × augmentation × serving mode | **scenario class** (≈ ISO "logical scenario") | scenario (unqualified) | |
| one scored time window of one clip | **episode** (≈ ISO "concrete scenario" / test case) | — | Iceberg `nvidia_gold.episode` |
| the format a validator consumes, into which Gold is materialised | **serving mode** — NVIDIA mode (NuRec/NCore), open-loop mode, … ; the act is **serving** (진열) | compatibility mode, validator mode | 호환 모드로 진열 (professor, 2026-09-16) |
| the curation tiers | **Bronze / Silver / Gold**, "medallion" (금은동) | — | unchanged |
| Gold as one scoring run left it, kept under a name (`nvidia_ingestion/release_gold.py`) | **Gold release** | snapshot (Iceberg's word; every write makes one) | datasets and software are released, too |
| what a dataset adapter and a driving policy have to pass before anything is scored (`evaluation/check_inputs.py`) | **input check** (in Korean, 입력 적합성 검사) | conformance test, validation | says what is looked at; "conformance" suggests a standard, and "validation" is what the proving ground does to driving policies |
| the images of a dataset, turned into what the cameras of a driving policy would show (`evaluation/cameras.py`) | **converted images**; the act is **re-projection** (in Korean, 재투영), a vehicle's cameras with their lenses and places are a **camera set** (카메라 구성), and the part of a view that is not black is the **covered share** (시야 커버리지) | synthetic or augmented images; rig | nothing in them is made up; "rig" is NVIDIA's word for the vehicle's sensors |
| what a verdict or a run says about each class of clips, with the scenes behind it (`evaluation/classes.py`, `evaluation/scorecard.py`) | **scorecard** (in Korean, 스코어카드); its lines are **classes** of clips: by light, which is what differs between the scenario classes of one suite, by situation, and by the two curation axes | leaderboard, report | a leaderboard ranks many policies by one number, a scorecard takes one comparison apart |
| the suite against which another one is tested for difficulty (`evaluation/compare_suites.py`) | **control** (in Korean, 대조군) | baseline (the policy that a gate measures the candidate against), reference | as in a controlled experiment, the two suites match in everything except their clips |
| the clips that a policy may be trained on, as a fixed list (`evaluation/manifests.py`) | **training manifest** (in Korean, 학습용 클립 목록); the drives that every such list leaves out for later suites are **kept back** | training split, training set; manifest (alone) | a split divides a dataset once and for all, and this is one list of several; "manifest" alone is also Iceberg's word, and that of the Cosmos batches |
| a clip in which a driving policy has failed, as a signal of Gold (`evaluation/failures.py`) | **failure** (in Korean, 실패 사례); a Gold release has **places** for them | hard clip, edge case | the scores of Gold say that a clip is hard, whoever drives; a failure belongs to one policy |
| a suite that failures are looked for in (`suites.py build --discovery`) | **discovery suite** (in Korean, 실패 사례 탐색용 클립 목록); the others are **suites for verdicts**, or suites that judge policies | test set, validation suite | what is found in it is there to be trained on, so no verdict may come from it |
| the reconstructed scene | **twin** — "neural twin (NuRec)", "OpenUSD twin" | — | |
| storage tiers | **accumulation** (축적) vs **serving** (진열) | — | professor, 2026-09-16 |
| evaluation regimes | **open-loop** / **closed-loop**, expanded on first use | — | standard |

Acronyms to expand on first use, every document: MF-PDMS (map-free predictive driver
model score) and EPDMS (extended PDMS, NAVSIM) with their sub-terms NC (no collision),
TTC (time to collision), EP (ego progress), HC/EC (history/absolute comfort); NuRec
(NVIDIA neural reconstruction), USDZ/OpenUSD, NCore v4, SUT, VLA (vision-language-action),
OOD (out of distribution), AUC.

Do-not-use list, with the reason: **harness** (LLM harnesses), **agent** (LLM agents;
and ego-vs-others ambiguity), **rig** (NVIDIA's sensor rig, `T_sensor_rig`),
**test bench** (hardware-in-the-loop connotation), **skip policy** (policy is taken).

## Identifiers still carrying old names (rename when the module is next touched)

Renamed on 2026-10-06: `harness.py` → `evaluator.py` (`harness.py` stays as a re-export shim), the `validator_mode` column → `serving_mode`, `n_agents` → `n_actors` (`episodes.py`, `nvidia_gold.episode`).

| identifier | where | target name |
|---|---|---|
| `alpasim_harness` package, `driver=harness`, `HARNESS_POLICY`, `HARNESS_DIR`, image `alpasim-harness-base` | `evaluation/alpasim/plugin`, `run_scene.sh` | `alpasim_bridge`, `driver=bridge` — only together with the next image rebuild |
| `Scenario.agents`, `agent_history`, `agent_span_us`, `AgentBox`, `n_tracks` | `evaluation/scenario.py`, `adapters.py`, `evaluator.py` | `actors`, `actor_history`, `actor_span_us`, `ActorBox` |
| `window_agents` | `cosmos_augmentation/batch_manifest.json` | `window_actors` |
| `.conflict/`, `conflict_score`, `conflict_runner.py` | `planning/`, NFS shards | keep `conflict`; the prose name is "traffic conflict" |
| `camera_gated.parquet`, "agent-gated" in docstrings | `planning/write_camera_gated.py` | docstring: "actor-gated" |
| `skip.py` | `evaluation/` | keep the file name; the tool is "rollout triage" |

## Korean ↔ English

검증장 proving ground · 진열 serving (tier / mode) · 축적 accumulation (tier) · 금은동
medallion tiers · 호환 모드 serving mode · 에피소드 episode · 시나리오 scenario class ·
주행 정책 driving policy · 교통 참여자 traffic participants / actors · Gold 릴리스 Gold release ·
입력 적합성 검사 input check · 재투영 re-projection · 카메라 구성 camera set · 시야 커버리지 covered share ·
스코어카드 scorecard · 대조군 control (suite) · 학습용 클립 목록 training manifest ·
실패 사례 failure (of a driving policy) · 실패 사례 탐색용 클립 목록 discovery suite.
