# NDS Research Studio

**Human-in-the-loop evaluation platform for the Narrative Divergence Score (NDS)**

NDS Research Studio is a web-based research platform for evaluating how news articles covering the same event differ in their narratives. It brings together bilingual annotator training, structured human evaluation, quality control, adjudication, and machine–human score comparison in a single reproducible workflow.

[**Live application**](https://nds-validation96-production.up.railway.app) · [**Core NDS research repository**](https://github.com/talukdertonmoy/NDS-Project) · [**Validation protocol**](#detailed-validation-protocol)

**Release:** Validation96 (v1.3)  |  **Domain:** Natural Language Processing · Computational Journalism · Human Evaluation

> The live application is hosted on Railway over HTTPS and requires authentication. Access is restricted to authorized study participants and coordinators.

## Overview

Automated measures of narrative divergence need credible human references. This platform supports that evaluation by collecting independent holistic judgments and dimension-level annotations, preserving original submissions, and producing auditable research exports for comparison with the automated NDS pipeline.

## Key features

| Capability | Description |
| --- | --- |
| Bilingual training | English and Bangla instructions, worked examples, practice cases, knowledge assessment, and practical qualification. |
| Independent annotation | Locked holistic ratings, dimension-level scores, evidence selection, and explicit availability decisions. |
| Quality control | Qualification and pilot gates, prior-exposure tracking, independent submissions, and review. |
| Adjudication | Coordinator review and separately locked human references that preserve original judgments. |
| Research analytics | CSV exports for machine–human agreement, reliability analysis, coverage-aware comparison, and audit history. |
| Deployment | Authenticated Railway hosting with persistent storage, plus local Windows and Docker configurations. |

## System architecture

```mermaid
flowchart LR
    A[Annotators] --> UI[Bilingual web interface]
    C[Research coordinator] --> UI
    UI <--> API[FastAPI / Uvicorn]
    API <--> DB[(SQLite)]
    M[Existing NDS machine outputs] --> API
    API --> E[Restricted research exports]
```

The platform separates annotator-facing evaluation from coordinator-only machine outputs, study management, adjudication, and research exports.

## Annotation workflow

```mermaid
flowchart TD
    T[Training and worked examples] --> P[Practice]
    P --> Q[Knowledge assessment and practical qualification]
    Q --> G[Coordinator approval]
    G --> I[Common pilot and agreement review]
    I --> R[Production release]
    R --> H[Independent holistic rating]
    H --> D[Dimension-level scoring and evidence]
    D --> S[Independent submission]
    S --> J[Review and adjudication]
    J --> X[Human reference and validation exports]
```

### Narrative dimensions

| Dimension | Evaluation focus |
| --- | --- |
| D1 | Main topics and relevant secondary topic differences |
| D2 | Shared actors and differences in narrator-authored portrayals |
| D3 | Responsibility claims, causality, actions, outcomes, and prominence |
| D4 | Source voices, attribution, and functional contribution |

The independent holistic score uses a 0–100 scale and is locked before dimension-level scoring. Missing or non-comparable dimensions are recorded explicitly rather than treated as zero.

## Study design

| Selected article pairs | Annotators | Pairs per annotator | Planned independent judgments |
| ---: | ---: | ---: | ---: |
| 96 | 4 | 48 | 192 |

| Machine coverage category | Selected pairs |
| --- | ---: |
| Full (4D) | 40 |
| Partial (3D) | 30 |
| Partial (2D) | 26 |
| **Total** | **96** |

Two annotators independently evaluate each selected pair. Assignments are balanced across two groups. The sample is drawn from a 200-pair source run, with teaching, practice, and pilot cases kept separate from production. Prior exposure is flagged and handled in the independent analysis.

## Technology stack

| Layer | Technologies |
| --- | --- |
| Application | Python 3.11/3.12, FastAPI, Uvicorn |
| Interface | Browser-based bilingual web interface |
| Persistence | SQLite |
| Data processing and exports | NumPy, CSV, JSON |
| Hosting and runtime | Docker, Railway |
| Verification | API tests, Playwright/Chromium smoke test |

## Getting started

### Hosted application

Open [NDS Research Studio](https://nds-validation96-production.up.railway.app) and sign in with your assigned account. Contact the research coordinator if access is required.

### Local installation (Windows)

Prerequisites: Python 3.11 or 3.12 and the Python launcher. Start from a fresh project directory rather than replacing an earlier study instance.

```bash
git clone https://github.com/talukdertonmoy/NDS-Research-Studio.git
cd NDS-Research-Studio
```

Run [`start_windows.bat`](start_windows.bat). The launcher creates a virtual environment, installs dependencies if needed, and initializes the local database. Open `http://127.0.0.1:8000` in your browser. Follow the detailed protocol below for account setup, expert approval, and study release.

### Deployment and data protection

The repository includes a [`Dockerfile`](Dockerfile) and Railway startup configuration. The production database requires persistent storage. Keep credentials, study records, backups, and coordinator exports private; do not expose the local development server to the public internet.

## Research outputs and evaluation

- Coverage-aware machine–human score comparison using matching available dimensions.
- Independent holistic references and dimension-level adjudicated references.
- Inter-annotator reliability measures and original pre-adjudication records.
- Selection manifests, scope and exposure flags, revisions, and audit history.

## Scope and limitations

Validation96 is a **validation-only research platform**. It retains fixed equal weights and does not perform threshold calibration, weight optimization, or external LLM scoring. Its source run (`nds_v1_11_run(1).zip`) was previously inspected by the research team and is not an independent external test set. The enriched sample does not estimate natural-population coverage. The platform supports a planned validation study; it is not evidence of completed empirical validation or a security audit.

## Detailed validation protocol

<details>
<summary>Expand the full study protocol, methodological safeguards, setup, and operational guidance</summary>

### Start here (Windows)

1. Extract the full ZIP into a **new folder**. Do not replace your old v1.2 installation or copy its `instance` database. Retain old records and make a backup.
2. Install Python 3.11 or 3.12 if necessary, with the Python launcher enabled. Double-click `start_windows.bat`. The first start creates a virtual environment, installs dependencies if needed, and creates a new SQLite database (`instance/nds_validation96.sqlite3`). Keep the terminal open.
3. In your browser, open `http://127.0.0.1:8000`. If an older instance is running, stop it before starting this release.
4. Find your unique initial passwords in `instance/initial_credentials.json`. Sign in as `admin`, change the initial password, and give each annotator only their own credentials (A1, A2, B1, B2). Keep the credentials file private and remove it after distribution.
5. Open Protocol & training. Review the revised instructions, worked teaching judgments, English/Bangla translations and answer keys. Record actual expert approval before allowing qualification. Do not approve merely to bypass training.
6. Each annotator completes eight lessons and both worked cases, then two real-news practice pairs, the 40-question knowledge exam, three separate qualification practical exercises, and the five common real-news pilot pairs. Approve individual qualification after reviewing practical work; release pilot only after all four qualify; release production only after reviewing all four pilot records and agreement.
7. Annotators independently complete their 48 production pairs. Review & adjudication preserves original submissions and locks a separate reference after both assigned annotators submit. Research exports include the selection and validation comparison, adjudicated labels, scores, independent records, revisions and audit history.

### Production assignment

Source archive has 200 pairs: 40 FULL_4D, 71 PARTIAL_3D, 63 PARTIAL_2D, 12 detection-only, 14 unavailable. Production includes all 40 full pairs plus 30 partial 3D and 26 partial 2D pairs (96 total). Detection-only/unavailable cases are excluded from the production sample. The selection does not redefine them as invalid news pairs.

| Group | Annotators | Full 4D | Partial 3D | Partial 2D | Unique pairs | Words (machine count) |
|---|---|---:|---:|---:|---:|---:|
| A | A1, A2 | 20 | 16 | 12 | 48 | 44,164 |
| B | B1, B2 | 20 | 14 | 14 | 48 | 44,161 |
| Total | 4 | 40 | 30 | 26 | 96 | 88,325 |

192 planned independent production judgments. Within each group both annotators see the same pairs, not each other's answers. Partial cases were sampled with fixed seed 20261209, stratified across the six observed partial coverage patterns and source-corpus topic categories. Assignment was balanced by coverage pattern and article word load. `data/selection_manifest.json` records the input archive SHA-256, every source pair's disposition, machine outputs and sampling quotas. `data/production_selection.csv` lists the selected pairs. The exact normalized production headlines and bodies are taken from the uploaded run's article JSONs. Neither file nor the machine score labels is served to annotators; keep the project directory and coordinator downloads private. The coordinator's selection export contains machine scores; do not circulate it among annotators. This enriched sample is suitable for examining score agreement and partial coverage, not for estimating natural-population full coverage. Report the source run coverage separately.

### Separate learning and pilot cases

Two existing real-news worked examples: TONMOY_E0046 and TONMOY_E0065. Their draft teaching scores and evidence remain unchanged; expert review is required. Two real practice cases: TONMOY_E0081 (new REAL-P01) and RUPAK_077 (REAL-P02). Five common real-news pilot cases: TONMOY_E0075, TONMOY_E0084, TONMOY_E0071, TONMOY_E0030, TONMOY_E0083. All nine are outside production; practical qualification remains three fictional cases. Five pilot pairs are a brief diagnostic, not a precise reliability estimate. If pilot agreement is weak, retrain before release.

**Prior-exposure caveat:** TONMOY_E0031 was practice in v1.2 and is full 4D in the uploaded run. It is now included in production to honor the all-full-pairs requirement. If someone used v1.2 practice, record this exposure; the independent holistic screen asks about prior annotation or seeing scores for every pair. Do not describe an exposed case as independent. Self-reported exposed holistic judgments are preserved in raw records but excluded from eligible holistic-reference means. Flag this pair in any blinded evaluation analysis; exclude affected records from the primary independent analysis. The dataset was already inspected by the research team, so this is not fresh external testing.

### Validation-only annotation

Switch between English and Bangla guidance; news text and response choices remain in English/original language. Human-written reasons must be in English; the server blocks Bangla script in human-written answers (it is not a comprehensive English-language classifier). Select exact text by highlighting or the sentence picker. Required final rationale per dimension; individual evidence notes optional.

- Read both articles; lock independent 0–100 holistic rating and English reason before dimension scoring. Flag scope problems instead if appropriate. Record prior exposure truthfully.
- D1: main topics and relevant secondary differences, score/status/reason.
- D2: identify actors, match shared identities and collect distinct narrator-authored portrayals. Median polarity per actor/article, then twice the mean absolute difference over comparable shared actors. No exhaustive duplicate-pair checks.
- D3: responsibility claims, cause/action/outcome and prominence; compare same outcomes and explain the score. No NLI or contextual-link calibration table.
- D4: identify voices, attribution evidence and their functional contribution; compare roles and prominence in the final reason. Unresolved attribution prevents valid D4. No separate role-match calibration table.
- Review and submit. Existing detailed issue/claim/role/duplicate/context comparison records are not accepted in this study. No parameter search endpoints are registered. Holistic scores remain available for later weight work but the web app does not optimize them now. The old operational configuration is provisional, not newly calibrated.

### Missing dimensions and exports

Human scores and availability decisions are independent of the machine classification used for sample selection. Zero means verified no divergence, not unavailable. Genuine D2 N/A requires no shared actors after reviewing both articles; shared actors without comparable portrayals are insufficient. D3 can be non-comparable. All four valid dimensions produce full NDS; if D2 is genuinely N/A, all other three produce FULL_D2_NA. Otherwise two or three available dimensions produce partial NDS; one produces detection-only; none unavailable. Full and partial scores and bounds are separate. The holistic rating is independent and can remain valid when dimension evidence is missing.

`validation_comparison.csv` (admin export) joins the uploaded automated scores to the locked human reference. It reports machine and human coverage separately, and a human score on exactly the machine's scored dimension subset only when all those human dimensions are available. No imputation. Report scope and exposure flags, the number of comparable pairs, and reference coverage; do not pool full and partial as identical measurements. `reference_scores.csv` includes holistic reference and exposure status. Reliability uses original pre-adjudication records, group-specific kappa/ICC/status agreement, and pairwise pilot reliability. Holistic agreement uses two eligible locked pre-dimension ratings. Original references and revisions are preserved. No human scores are pre-filled.

### Deployment and security

The hosted application is available through the [Railway production deployment](https://nds-validation96-production.up.railway.app). The Railway launcher requires a persistent volume, uses secure cookies, and initializes a database only if it does not already exist. Do not publish participant credentials, restricted study records or coordinator exports. The online service is intended for authorized study use.

Local launcher binds to localhost by default. For simultaneous access from four separate computers, use a controlled shared host, not four isolated SQLite instances. A trusted LAN deployment can bind `python app.py serve --host 0.0.0.0 --port 8000`; configure your firewall and share the host's LAN IP with annotators. Do not expose the development HTTP server to the public internet. For remote access, use a qualified administrator, HTTPS, secure cookies, private network and access controls. Docker configuration uses a separate named volume and new database filename; initialize before serving. See `backup_db.py` for a consistent SQLite backup. The prior implementation and unused calibration modules are retained as source, but not active in this application. No external model calls or multi-LLM scoring are performed by this version.

### Verification and limitations

API tests in `tests/test_platform.py` use temporary synthetic QA records only (no study records). Browser smoke test `tests/browser_v13.py` uses local API bridging and Playwright/Chromium, verifies the English/Bangla switch, training/practice gate and independent holistic lock. The package is not a completed empirical validation or security audit, and it has not been tested on your own Windows machine. Real teaching judgments must be supervisor-approved. No calibration or optimized weights are produced. The application supports both local installation and an authenticated Railway-hosted deployment. A successful deployment does not replace scientific validation, supervisor review, or a security audit.

</details>

## Related project

[NDS Project](https://github.com/talukdertonmoy/NDS-Project) — core Narrative Divergence Score research code.

Maintained by [Tonmoy Talukder](https://github.com/talukdertonmoy).
